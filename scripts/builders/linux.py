"""Linux mobile OS builder."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import time
import zipfile
from pathlib import Path

from builders.common import (
    announce_batch_start,
    announce_stage,
    banner,
    build_disk_banner_line,
    build_target_session,
    clean_sources,
    clone_local_manifest,
    invoke_helper,
    repo_init,
    run_command,
    shell_join,
    sync_sources,
    upload_artifacts,
)
from builders.locks import soong_build_lock
from shared.config import rebase_work_dir

LINUX_IMAGES = (
    "boot.img",
    "dtbo.img",
    "system.img",
    "vendor.img",
    "odm.img",
    "vbmeta.img",
)


def linux_lunch_targets(linux_cfg: dict, device: str, variant: str) -> list[str]:
    """Expand configured lunch targets for a Linux Mobile device and variant."""
    dev_cfg = linux_cfg.get("devices", {}).get(device, {})
    templates = list(dev_cfg.get("lunch") or linux_cfg["lunch_targets"])
    targets: list[str] = []
    for tpl in templates:
        expanded = str(tpl)
        if "{device}" in expanded or "{variant}" in expanded:
            expanded = expanded.format(device=device, variant=variant)
        elif not expanded.endswith(f"-{variant}"):
            expanded = f"{expanded}-{variant}"
        if expanded not in targets:
            targets.append(expanded)
    return targets


def dry_run_linux(linux_cfg: dict, linux_key: str, devices: list[str], variant: str) -> None:
    """Print validated configuration summary for a Linux OS target without building."""
    banner(f"=== [DRY-RUN] Linux OS Configuration Valid: {linux_cfg['name']} ===")
    print(f" OS Key   : {linux_key} ({linux_cfg.get('os_type', '')})")
    print(f" Variant  : {variant}")
    print(f" Work Dir : {linux_cfg['work_dir']}")
    print(f" Base     : {linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]")
    print(f" Manifest : {linux_cfg['device_manifest_url']} [{linux_cfg['device_manifest_branch']}]")
    print(f" Targets  : {' '.join(linux_cfg.get('build_targets', []))}")
    if linux_cfg.get("optional_targets"):
        print(f" Optional : {' '.join(linux_cfg['optional_targets'])}")
    for device in devices:
        lunches = ", ".join(linux_lunch_targets(linux_cfg, device, variant))
        print(f"  - {device}: lunch={lunches} | Upload -> {device.upper()}/{linux_cfg['upload_subdir']}")


def _apply_linux_patches(work_dir: Path, linux_cfg: dict) -> None:
    """Run configured Linux tree patches when provided by the manifest."""
    patch_script_path = linux_cfg.get("patch_script")
    if not patch_script_path:
        return
    patch_script = work_dir / patch_script_path
    if not patch_script.is_file():
        return
    script_text = patch_script.read_text(encoding="utf-8", errors="ignore")
    cmd = f"bash {shlex.quote(str(patch_script))} --mb" if "--mb" in script_text else f"bash {shlex.quote(str(patch_script))}"
    run_command(cmd, cwd=work_dir, label=">>> Applying configured Linux patches")


def _check_linux_kernel_config(work_dir: Path, linux_cfg: dict, device: str) -> None:
    """Run bundled kernel config verifier in non-fatal diagnostic mode if present."""
    dev_cfg = linux_cfg.get("devices", {}).get(device, {})
    defconfig_rel = dev_cfg.get("kernel_config")
    if not defconfig_rel:
        return
    defconfig = work_dir / linux_cfg["kernel_config_path"].format(
        vendor=linux_cfg["device_vendor"],
        shared_device=linux_cfg["shared_device"],
        config=defconfig_rel,
    )
    if not defconfig.is_file():
        return
    for verifier_rel in linux_cfg.get("kernel_config_verifiers", []):
        verifier = work_dir / verifier_rel
        if verifier.is_file():
            cmd = f"{shlex.quote(str(verifier))} {shlex.quote(str(defconfig))}"
            if verifier.suffix != ".sh" and not os.access(verifier, os.X_OK):
                cmd = f"bash {cmd}"
            run_command(cmd, cwd=work_dir, label=f">>> Preflight kernel defconfig check ({verifier_rel})", check=False)
            break


def _compile_linux(
    work_dir: Path,
    linux_cfg: dict,
    lunch_targets: list[str],
) -> None:
    """Compile Android HAL and boot images for the selected Linux OS target."""
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    targets = list(linux_cfg.get("build_targets") or [])
    target_args = " ".join(shlex.quote(t) for t in targets)

    env_cmds = [
        "set -o pipefail",
        "export ALLOW_MISSING_DEPENDENCIES=true",
        'export LC_ALL="C.UTF-8"',
        "export USE_CCACHE=1",
        'export CCACHE_DIR="$HOME/.ccache"',
        'export CCACHE_EXEC="$(which ccache)"',
        'export CCACHE_MAXSIZE="15G"',
        'readonly CCACHE_MAXSIZE="15G" 2>/dev/null || true',
        'ccache -M 15G >/dev/null 2>&1 || true',
        'ccache -o max_size=15G >/dev/null 2>&1 || true',
        "set +e; source build/envsetup.sh; set -e",
        f"{{ {lunch_chain}; }}",
    ]
    with soong_build_lock(f"{linux_cfg['name']} ({target_args})", work_dir):
        announce_stage("compile", f"Compile {linux_cfg['name']} ({target_args})")
        run_command(
            shell_join([*env_cmds, "echo '>>> [SOONG_FINAL_BUILD]'", f"m -j{nproc} {target_args}"]),
            cwd=work_dir,
            label=f">>> Compiling {linux_cfg['name']} ({target_args}) [{lunch_targets[0]}]",
            pty=True,
        )

        for opt in linux_cfg.get("optional_targets") or []:
            if opt in targets:
                continue
            optional_path = linux_cfg.get("optional_target_paths", {}).get(opt)
            if optional_path and not (work_dir / optional_path).is_dir():
                continue
            rc = run_command(
                shell_join([*env_cmds, f"m -j{nproc} {shlex.quote(opt)}"]),
                cwd=work_dir,
                label=f">>> Building optional Linux target: {opt}",
                check=False,
                pty=True,
            )
            if rc != 0:
                print(f">>> [WARN] Optional target '{opt}' did not build cleanly; continuing.", flush=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _package_linux_artifacts(work_dir: Path, linux_cfg: dict, device: str) -> Path:
    """Bundle built boot/dtbo/system/vendor/odm images and metadata into a flashable zip."""
    out_dir = work_dir / "out" / "target" / "product" / device
    if not out_dir.is_dir():
        raise RuntimeError(f"Output directory not found: {out_dir}")

    built_images = [
        out_dir / img_name
        for img_name in (linux_cfg["boot_image"], *LINUX_IMAGES)
        if (out_dir / img_name).is_file() and (out_dir / img_name).stat().st_size > 0
    ]
    if not any(p.name in (linux_cfg["boot_image"], "boot.img") for p in built_images):
        raise RuntimeError("no boot image was produced")

    prefix = linux_cfg["archive_prefix"]
    stamp = time.strftime("%Y%m%d-%H%M")
    bundle_path = out_dir / f"{prefix}-{device.upper()}-{stamp}.zip"

    print(f">>> Packaging {len(built_images)} Linux OS image(s) into {bundle_path.name}...", flush=True)
    sha_lines: list[str] = []
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as zf:
        for img in built_images:
            sha_lines.append(f"{_sha256_file(img)}  {img.name}")
            zf.write(img, arcname=img.name)

        dev_tree = work_dir / "device" / linux_cfg["device_vendor"] / device
        for meta_rel in linux_cfg.get("metadata_files", []):
            meta_path = dev_tree / meta_rel
            if meta_path.is_file():
                zf.write(meta_path, arcname=f"{meta_path.parent.name}/{meta_path.name}")

        zf.writestr("SHA256SUMS", "\n".join(sha_lines) + "\n")
    return bundle_path


def build_linux(
    linux_cfg: dict,
    linux_key: str,
    devices: list[str],
    variant: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    batch_offset: int = 0,
    batch_total: int = 1,
) -> tuple[list[str], list[str]]:
    """Sync, patch, compile, package, and upload a Linux mobile OS build."""
    work_dir = rebase_work_dir(linux_cfg["work_dir"], linux_cfg["disk_mount"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    linux_name = linux_cfg["name"]
    banner(
        f"Building {linux_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f"{build_disk_banner_line()}"
        f" Base Repo : {linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]\n"
        f" Manifest  : {linux_cfg['device_manifest_url']} [{linux_cfg['device_manifest_branch']}]\n"
        f" Variant   : {variant}",
        show_options=True,
    )

    successes: list[str] = []
    failures: list[str] = []
    for dev_idx, device in enumerate(devices):
        preset = None if dev_idx == 0 else {"init": "shared", "sync": "shared", "patch": "shared"}
        target_desc = f"--linux {linux_key} --dev {device}"
        try:
            with build_target_session(
                target_desc,
                display_label=f"{linux_name} - {device}",
                variant=variant,
                work_dir=work_dir,
                batch_index=batch_offset + dev_idx + 1,
                batch_total=batch_total,
                preset_stages=preset,
            ):
                if dev_idx == 0:
                    device_root = work_dir / "device" / linux_cfg["device_vendor"]
                    for rel in (
                        ".repo/local_manifests",
                        f"device/{linux_cfg['device_vendor']}/{linux_cfg['shared_device']}",
                        f"device/{linux_cfg['device_vendor']}/{linux_cfg['shared_common_device']}",
                    ):
                        shutil.rmtree(work_dir / rel, ignore_errors=True)
                    for configured_device in linux_cfg["devices"]:
                        shutil.rmtree(device_root / configured_device, ignore_errors=True)

                    repo_init(work_dir, linux_cfg["base_manifest_url"], linux_cfg["base_manifest_branch"], git_lfs=True)
                    clone_local_manifest(work_dir, linux_cfg["device_manifest_url"], linux_cfg["device_manifest_branch"])
                    clean_sources(work_dir)
                    sync_sources(work_dir)
                    _apply_linux_patches(work_dir, linux_cfg)
                    invoke_helper("patch.py", ["--target", "linux", "--flavor", linux_key, "--dev", "all"], work_dir)

                _check_linux_kernel_config(work_dir, linux_cfg, device)
                out_dir = work_dir / "out" / "target" / "product" / device
                if out_dir.is_dir():
                    for stale_img in LINUX_IMAGES:
                        candidate = out_dir / stale_img
                        if candidate.is_file():
                            candidate.unlink()
                    prefix = linux_cfg.get("archive_prefix") or ""
                    if prefix:
                        for stale_zip in out_dir.glob(f"{prefix}-{device.upper()}-*.zip*"):
                            if stale_zip.is_file():
                                stale_zip.unlink()

                lunch_targets = linux_lunch_targets(linux_cfg, device, variant)
                _compile_linux(work_dir, linux_cfg, lunch_targets)
                announce_stage("package", f"Package Linux Archive ({device})")
                bundle = _package_linux_artifacts(work_dir, linux_cfg, device)

                remote_subdir = f"{device.upper()}/{linux_cfg['upload_subdir']}"
                if not upload_artifacts(
                    work_dir, remote_subdir, device, "linux",
                    sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=bundle,
                ):
                    raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [SUCCESS] {linux_name} build succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {linux_name} for {device}: {exc}", flush=True)
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run a Linux OS build from parsed CLI arguments."""
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    linux_data = load_config("linux")
    target_arg = getattr(args, "linux", None) or getattr(args, "port", None) or ""
    if target_arg.lower() == "all":
        linux_keys = list(linux_data.keys())
    else:
        linux_keys = [
            resolve_entry(linux_data, item.strip(), "Linux OS")
            for item in target_arg.split(",") if item.strip()
        ]

    plan = []
    for l_key in linux_keys:
        cfg = linux_data[l_key]
        devices = select_devices(cfg.get("devices", {}), args.dev)
        variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg["default_variant"]
        plan.append((l_key, cfg, devices, variant))

    if args.dry_run:
        for l_key, cfg, devices, variant in plan:
            dry_run_linux(cfg, l_key, devices, variant)
        return successes, failures, True

    batch_items = [f"{cfg['name']} • {d}" for _, cfg, devs, _ in plan for d in devs]
    batch_total = len(batch_items)
    if batch_total > 1:
        first_key, first_cfg, first_devs, first_var = plan[0]
        os_sel = "all" if target_arg.lower() == "all" else ",".join(k for k, _, _, _ in plan)
        all_devs = list(dict.fromkeys(d for _, _, devs, _ in plan for d in devs))
        announce_batch_start(
            batch_items,
            f"--linux {os_sel} --dev {','.join(all_devs)}",
            variant=first_var,
            work_dir=first_cfg["work_dir"],
        )

    offset = 0
    for l_key, cfg, devices, variant in plan:
        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_linux(
            cfg, l_key, devices, variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
            batch_offset=offset, batch_total=batch_total,
        )
        offset += len(devices)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
        if failures:
            break
    return successes, failures, False

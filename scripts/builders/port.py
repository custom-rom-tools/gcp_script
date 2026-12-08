"""Linux Mobile OS port builder (Ubuntu Touch / Halium 11.0 & Sailfish OS / Hybris 18.1)."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import time
import zipfile
from pathlib import Path

from builders.common import (
    UploadQueue,
    banner,
    clean_sources,
    clone_local_manifest,
    invoke_helper,
    repo_init,
    run_command,
    shell_join,
    sync_sources,
    upload_artifacts,
)

PORT_IMAGES = (
    "halium-boot.img",
    "hybris-boot.img",
    "boot.img",
    "dtbo.img",
    "system.img",
    "vendor.img",
    "odm.img",
    "vbmeta.img",
)


def port_lunch_targets(port_cfg: dict, device: str, variant: str) -> list[str]:
    """Expand configured lunch targets for a Linux Mobile device and variant."""
    dev_cfg = port_cfg.get("devices", {}).get(device, {})
    templates = list(dev_cfg.get("lunch") or port_cfg.get("lunch_targets") or ["lineage_{device}-{variant}"])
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


def dry_run_port(port_cfg: dict, port_key: str, devices: list[str], variant: str) -> None:
    """Print validated configuration summary for a Linux port target without building."""
    banner(f"=== [DRY-RUN] Linux Port Configuration Valid: {port_cfg['name']} ===")
    print(f" Port Key : {port_key} ({port_cfg.get('os_type', '')})")
    print(f" Variant  : {variant}")
    print(f" Work Dir : {port_cfg['work_dir']}")
    print(f" Base     : {port_cfg['base_manifest_url']} [{port_cfg['base_manifest_branch']}]")
    print(f" Manifest : {port_cfg['device_manifest_url']} [{port_cfg['device_manifest_branch']}]")
    print(f" Targets  : {' '.join(port_cfg.get('build_targets', []))}")
    if port_cfg.get("optional_targets"):
        print(f" Optional : {' '.join(port_cfg['optional_targets'])}")
    for device in devices:
        lunches = ", ".join(port_lunch_targets(port_cfg, device, variant))
        print(f"  - {device}: lunch={lunches} | Upload -> {device.upper()}/{port_cfg['upload_subdir']}")


def _apply_hybris_patches(work_dir: Path, port_cfg: dict) -> None:
    """Run Halium/Hybris tree patches idempotently when provided by the manifest."""
    if not port_cfg.get("hybris_patches_apply", True):
        return
    patch_script = work_dir / "hybris-patches" / "apply-patches.sh"
    if not patch_script.is_file():
        return
    script_text = patch_script.read_text(encoding="utf-8", errors="ignore")
    cmd = f"bash {shlex.quote(str(patch_script))} --mb" if "--mb" in script_text else f"bash {shlex.quote(str(patch_script))}"
    run_command(cmd, cwd=work_dir, label=">>> Applying hybris-patches")


def _check_port_kernel_config(work_dir: Path, port_cfg: dict, device: str) -> None:
    """Run bundled kernel config verifier in non-fatal diagnostic mode if present."""
    if not port_cfg.get("check_kernel_config", True):
        return
    dev_cfg = port_cfg.get("devices", {}).get(device, {})
    defconfig_rel = dev_cfg.get("kernel_config", "atoll_defconfig")
    defconfig = work_dir / defconfig_rel if "/" in defconfig_rel else (
        work_dir / "kernel" / "realme" / "sm7125" / "arch" / "arm64" / "configs" / defconfig_rel
    )
    if not defconfig.is_file():
        return
    for verifier_rel in (
        "halium/halium-boot/check-kernel-config",
        "hybris-boot/check-kernel-config",
        "mer-kernel-check/mer_verify_kernel_config",
    ):
        verifier = work_dir / verifier_rel
        if verifier.is_file():
            cmd = f"{shlex.quote(str(verifier))} {shlex.quote(str(defconfig))}"
            if verifier.suffix != ".sh" and not os.access(verifier, os.X_OK):
                cmd = f"bash {cmd}"
            run_command(cmd, cwd=work_dir, label=f">>> Preflight kernel defconfig check ({verifier_rel})", check=False)
            break


def _compile_port(
    work_dir: Path,
    port_cfg: dict,
    lunch_targets: list[str],
) -> None:
    """Compile Android HAL and boot images for the selected Halium/Hybris target."""
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    targets = list(port_cfg.get("build_targets") or [])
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
    run_command(
        shell_join([*env_cmds, f"m -j{nproc} {target_args}"]),
        cwd=work_dir,
        label=f">>> Compiling {port_cfg['name']} ({target_args}) [{lunch_targets[0]}]",
        pty=True,
    )

    for opt in port_cfg.get("optional_targets") or []:
        if opt in targets:
            continue
        if opt == "droidmedia" and not (work_dir / "external" / "droidmedia").is_dir():
            continue
        if opt == "libui_compat_layer" and not (work_dir / "external" / "libui_compat_layer").is_dir():
            continue
        rc = run_command(
            shell_join([*env_cmds, f"m -j{nproc} {shlex.quote(opt)}"]),
            cwd=work_dir,
            label=f">>> Building optional port target: {opt}",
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


def _package_port_artifacts(work_dir: Path, port_cfg: dict, device: str) -> Path:
    """Bundle built boot/dtbo/system/vendor/odm images and metadata into a flashable zip."""
    out_dir = work_dir / "out" / "target" / "product" / device
    if not out_dir.is_dir():
        raise RuntimeError(f"Output directory not found: {out_dir}")

    built_images = [
        out_dir / img_name
        for img_name in PORT_IMAGES
        if (out_dir / img_name).is_file() and (out_dir / img_name).stat().st_size > 0
    ]
    if not any(p.name in ("halium-boot.img", "hybris-boot.img", "boot.img") for p in built_images):
        raise RuntimeError("no boot image (halium-boot.img / hybris-boot.img / boot.img) was produced")

    prefix = port_cfg.get("archive_prefix") or port_cfg.get("os_type", "port").upper()
    stamp = time.strftime("%Y%m%d-%H%M")
    bundle_path = out_dir / f"{prefix}-{device.upper()}-{stamp}.zip"

    print(f">>> Packaging {len(built_images)} port image(s) into {bundle_path.name}...", flush=True)
    sha_lines: list[str] = []
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as zf:
        for img in built_images:
            sha_lines.append(f"{_sha256_file(img)}  {img.name}")
            zf.write(img, arcname=img.name)

        dev_tree = work_dir / "device" / "realme" / device
        for meta_rel in ("halium/deviceinfo", "hybris/hadk.env"):
            meta_path = dev_tree / meta_rel
            if meta_path.is_file():
                zf.write(meta_path, arcname=f"{meta_path.parent.name}/{meta_path.name}")

        zf.writestr("SHA256SUMS", "\n".join(sha_lines) + "\n")
    return bundle_path


def build_port(
    port_cfg: dict,
    port_key: str,
    devices: list[str],
    variant: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
) -> tuple[list[str], list[str]]:
    """Sync, patch, compile, package, and upload a Halium or Hybris Linux port."""
    work_dir = Path(port_cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    port_name = port_cfg["name"]
    banner(
        f"Building {port_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f" Base Repo : {port_cfg['base_manifest_url']} [{port_cfg['base_manifest_branch']}]\n"
        f" Manifest  : {port_cfg['device_manifest_url']} [{port_cfg['device_manifest_branch']}]\n"
        f" Variant   : {variant}"
    )

    for rel in (".repo/local_manifests", "device/realme/sm7125", "device/realme/sm7125-common"):
        shutil.rmtree(work_dir / rel, ignore_errors=True)
    for path in work_dir.glob("device/realme/RMX*"):
        shutil.rmtree(path, ignore_errors=True)

    repo_init(work_dir, port_cfg["base_manifest_url"], port_cfg["base_manifest_branch"], git_lfs=True)
    clone_local_manifest(work_dir, port_cfg["device_manifest_url"], port_cfg["device_manifest_branch"])
    clean_sources(work_dir)
    sync_sources(work_dir)
    _apply_hybris_patches(work_dir, port_cfg)
    invoke_helper("patch.py", ["--target", "port", "--flavor", port_key, "--dev", "all"], work_dir)

    successes: list[str] = []
    failures: list[str] = []
    uploads = UploadQueue() if len(devices) > 1 else None
    for device in devices:
        try:
            _check_port_kernel_config(work_dir, port_cfg, device)
            out_dir = work_dir / "out" / "target" / "product" / device
            if out_dir.is_dir():
                for stale_img in PORT_IMAGES:
                    candidate = out_dir / stale_img
                    if candidate.is_file():
                        candidate.unlink()
                prefix = port_cfg.get("archive_prefix") or ""
                if prefix:
                    for stale_zip in out_dir.glob(f"{prefix}-{device.upper()}-*.zip*"):
                        if stale_zip.is_file():
                            stale_zip.unlink()

            lunch_targets = port_lunch_targets(port_cfg, device, variant)
            _compile_port(work_dir, port_cfg, lunch_targets)
            bundle = _package_port_artifacts(work_dir, port_cfg, device)

            remote_subdir = f"{device.upper()}/{port_cfg['upload_subdir']}"
            if uploads is not None:
                uploads.submit(
                    device, work_dir, remote_subdir, device, "port",
                    sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=bundle,
                )
            elif not upload_artifacts(
                work_dir, remote_subdir, device, "port",
                sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=bundle,
            ):
                raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [SUCCESS] {port_name} build succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {port_name} for {device}: {exc}", flush=True)
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    if uploads is not None:
        failures.extend(uploads.finish())
        uploads.close()

    return successes, failures

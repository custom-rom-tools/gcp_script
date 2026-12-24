"""Android ROM and ROM-source kernel build pipeline."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from pathlib import Path

from builders.common import (
    UploadQueue,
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
from shared.config import active_disk_mount, rebase_work_dir


def rom_lunch_targets(ver_cfg: dict, device: str, variant: str) -> list[str]:
    prefix = ver_cfg["lunch_prefix"]
    suffix = ver_cfg.get("lunch_suffix", "")
    primary = f"{prefix}_{device}-{suffix}-{variant}" if suffix else f"{prefix}_{device}-{variant}"
    targets = [primary]
    if suffix and ver_cfg.get("fallback_lunch_without_suffix", False):
        fallback = f"{prefix}_{device}-{variant}"
        if fallback not in targets:
            targets.append(fallback)
    return targets


def _has_installed_outputs(work_dir: Path, device: str) -> bool:
    product_out = work_dir / "out" / "target" / "product" / device
    if any((product_out / name).exists() for name in ("system", "system_ext", "product", "vendor", "odm", "root", "recovery")):
        return True
    return any(product_out.glob("*.img")) or any(product_out.glob("*.zip"))


def _build_identity_path(work_dir: Path, device: str) -> Path:
    return work_dir / "out" / ".build-identities" / f"{device}.json"


def _read_build_identity(work_dir: Path, device: str) -> dict | None:
    try:
        identity = json.loads(_build_identity_path(work_dir, device).read_text(encoding="utf-8"))
        return identity if isinstance(identity, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_build_identity(work_dir: Path, device: str, identity: dict) -> None:
    identity_file = _build_identity_path(work_dir, device)
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text(json.dumps(identity, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def compile_rom(
    work_dir: Path,
    lunch_targets: list[str],
    build_target: str,
    *,
    installclean: bool = False,
) -> None:
    nproc = os.cpu_count() or 16
    if len(lunch_targets) == 1:
        lunch_step = f"lunch {shlex.quote(lunch_targets[0])}"
    else:
        checks = [f"lunch {shlex.quote(t)}" for t in lunch_targets]
        lunch_step = " || ".join(checks[:-1]) + f" || {{ echo '>>> [LUNCH FALLBACK] Retrying with {lunch_targets[-1]}'; {checks[-1]}; }}"
    commands = [
        "set -o pipefail",
        "source build/envsetup.sh",
        "export USE_CCACHE=1",
        'export CCACHE_DIR="$HOME/.ccache"',
        'export CCACHE_EXEC="$(which ccache)"',
        'export CCACHE_MAXSIZE="15G"',
        'readonly CCACHE_MAXSIZE="15G" 2>/dev/null || true',
        'ccache -M 15G >/dev/null 2>&1 || true',
        'ccache -o max_size=15G >/dev/null 2>&1 || true',
        "export SOONG_INCREMENTAL_ANALYSIS=true",
        f"{{ {lunch_step}; }}",
    ]
    if installclean:
        commands.append("echo '>>> [STAGE:config] Configure Soong (Installclean)'")
        commands.append("m installclean")
    targets = " ".join(shlex.quote(t) for t in build_target.split())
    commands.append("echo '>>> [SOONG_FINAL_BUILD]'")
    commands.append(f"m -j{nproc} {targets}")
    with soong_build_lock(f"{build_target} ({lunch_targets[0]})", work_dir):
        announce_stage("compile", f"Compile {build_target} ({lunch_targets[0]})")
        run_command(shell_join(commands), cwd=work_dir, label=f">>> Compiling {build_target} ({lunch_targets[0]})", pty=True)


def dry_run_rom(
    rom_cfg: dict,
    ver_cfg: dict,
    devices: list[str],
    variant: str,
    *,
    build_target_override: str | None = None,
) -> None:
    print(f"=== [DRY-RUN] ROM Configuration Valid: {rom_cfg['name']} ===")
    print(f" Target devices: {devices}")
    print(f" Variant       : {variant}")
    print(f" Work Dir      : {rebase_work_dir(rom_cfg['work_dir'], rom_cfg['disk_mount'])}")
    print(f" Source        : {ver_cfg['base_manifest_url']} [{ver_cfg['base_manifest_branch']}]")
    print(f" Build Target  : {build_target_override or ver_cfg['build_target']}")
    for device in devices:
        print(f"  - {device}: {', '.join(rom_lunch_targets(ver_cfg, device, variant))}")


def build_rom_device(
    work_dir: Path,
    ver_cfg: dict,
    device: str,
    dev_info: dict,
    variant: str,
    *,
    build_target: str | None = None,
    upload_type: str = "rom",
    upload_subdir: str | None = None,
    sf_upload: bool,
    gofile_upload: bool,
    batch: bool = False,
    label_prefix: str = "ROM",
    initialize_repo: bool = True,
    upload_queue: UploadQueue | None = None,
    device_vendor: str = "",
) -> None:
    """Build one ROM or ROM-source kernel target."""
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    target = build_target or ver_cfg["build_target"]
    remote_subdir = upload_subdir or f"{device}/{ver_cfg['upload_subdir']}"

    banner(
        f"Building {label_prefix} for {device} ({variant})\n"
        f" Workspace : {work_dir}\n"
        f"{build_disk_banner_line()}"
        f" Manifest  : {ver_cfg['base_manifest_url']} [{ver_cfg['base_manifest_branch']}]\n"
        f" Device    : {dev_info['device_manifest_url']} [{dev_info['device_manifest_branch']}]\n"
        f" Target    : {target}",
        show_options=True,
    )

    if batch:
        vendor = device_vendor or dev_info.get("device_vendor")
        if not vendor:
            raise ValueError(f"No device vendor configured for {label_prefix}")
        for configured_device in ver_cfg["devices"]:
            for tree_type in ("device", "vendor"):
                path = work_dir / tree_type / vendor / configured_device
                if path.exists():
                    shutil.rmtree(path, ignore_errors=True)

    if initialize_repo:
        repo_init(work_dir, ver_cfg["base_manifest_url"], ver_cfg["base_manifest_branch"], git_lfs=True)
    clone_local_manifest(work_dir, dev_info["device_manifest_url"], dev_info["device_manifest_branch"])

    clean_sources(work_dir)
    sync_sources(work_dir)

    patch_target = str(ver_cfg.get("patch_target") or "")
    if not patch_target:
        subdir = ver_cfg.get("upload_subdir", "")
        match = re.search(r"(?:/|^)(\d{2})$", subdir)
        patch_target = match.group(1) if match else ""
    invoke_helper("patch.py", ["--target", patch_target, "--rom", label_prefix, "--dev", device], work_dir)

    lunch_targets = rom_lunch_targets(ver_cfg, device, variant)
    build_identity = {
        "rom_manifest_url": ver_cfg["base_manifest_url"],
        "rom_manifest_branch": ver_cfg["base_manifest_branch"],
        "device_manifest_url": dev_info["device_manifest_url"],
        "device_manifest_branch": dev_info["device_manifest_branch"],
        "lunch_targets": lunch_targets,
        "variant": variant,
        "build_target": target,
    }
    previous_identity = _read_build_identity(work_dir, device)
    run_installclean = (
        batch
        and previous_identity is not None
        and previous_identity != build_identity
        and _has_installed_outputs(work_dir, device)
    )
    if batch:
        if run_installclean:
            print(f">>> Build configuration changed for {device}; running m installclean on stale installed outputs.", flush=True)
        elif previous_identity == build_identity:
            print(f">>> Build configuration matches the previous {device} build; skipping m installclean.", flush=True)
        else:
            print(f">>> No known stale installed outputs for {device}; skipping m installclean.", flush=True)

    compile_rom(work_dir, lunch_targets, target, installclean=run_installclean)
    _save_build_identity(work_dir, device, build_identity)

    # Kernel-only ROM builds must upload exactly boot.img/dtbo.img. Without this,
    # stale full-ROM zips in the shared out/ directory can be picked up by the
    # generic artifact discovery and re-uploaded by mistake.
    explicit_paths: list[Path] | None = None
    if upload_type == "kernel":
        product_out = work_dir / "out" / "target" / "product" / device
        explicit_paths = [
            p for p in (product_out / "boot.img", product_out / "dtbo.img")
            if p.is_file() and p.stat().st_size > 0
        ]
        if not explicit_paths:
            raise RuntimeError(
                "Kernel-only build produced no boot.img/dtbo.img; refusing to fall back "
                "to generic artifact discovery (it could upload a stale ROM zip)."
            )
        print(
            ">>> [UPLOAD] Kernel-only build: uploading explicitly built "
            + ", ".join(p.name for p in explicit_paths),
            flush=True,
        )

    if upload_queue is not None:
        upload_queue.submit(
            device, work_dir, remote_subdir, device, upload_type,
            sf_upload=sf_upload, gofile_upload=gofile_upload,
            artifact_paths=explicit_paths,
        )
    elif not upload_artifacts(
        work_dir, remote_subdir, device, upload_type,
        sf_upload=sf_upload, gofile_upload=gofile_upload,
        artifact_paths=explicit_paths,
    ):
        raise RuntimeError(f"Upload failed for {device}")



def build_rom_batch(
    work_dir: Path,
    rom_cfg: dict,
    ver_cfg: dict,
    devices: list[str],
    variant: str,
    *,
    rom_key: str = "",
    version: str = "",
    sf_upload: bool,
    gofile_upload: bool,
    build_target: str | None = None,
    upload_type: str = "rom",
    upload_subdir_override: str = "",
    batch_offset: int = 0,
    batch_total: int | None = None,
) -> tuple[list[str], list[str]]:
    """Build several devices in one workspace sequentially with per-device notifications."""
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    banner(
        f"Starting {rom_cfg['name']} Batch Build ({variant})\n"
        f" Devices   : {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f"{build_disk_banner_line()}"
        f" Manifest  : {ver_cfg['base_manifest_url']} [{ver_cfg['base_manifest_branch']}]",
        show_options=True,
    )

    successes: list[str] = []
    failures: list[str] = []
    total = len(devices)
    effective_total = batch_total if batch_total is not None else total
    r_key = rom_key or rom_cfg["name"]

    for index, device in enumerate(devices, start=1):
        dev_info = ver_cfg["devices"][device]
        subdir = upload_subdir_override or ver_cfg["upload_subdir"]
        preset = None if index == 1 else {"init": "reused"}
        target_desc = f"--rom {r_key}" + (f" --ver {version}" if version else "") + f" --dev {device}" + (" --kernel-only" if upload_type == "kernel" else "")
        label = f"{rom_cfg['name']} {version} - {device}" + (" (Kernel)" if upload_type == "kernel" else "")
        try:
            with build_target_session(
                target_desc,
                display_label=label,
                variant=variant,
                work_dir=work_dir,
                batch_index=batch_offset + index,
                batch_total=effective_total,
                preset_stages=preset,
            ):
                if index == 1:
                    repo_init(work_dir, ver_cfg["base_manifest_url"], ver_cfg["base_manifest_branch"], git_lfs=True)
                build_rom_device(
                    work_dir,
                    ver_cfg,
                    device,
                    dev_info,
                    variant,
                    build_target=build_target,
                    upload_type=upload_type,
                    upload_subdir=f"{device}/{subdir}",
                    sf_upload=sf_upload,
                    gofile_upload=gofile_upload,
                    batch=True,
                    label_prefix=rom_cfg["name"],
                    initialize_repo=False,
                    upload_queue=None,
                    device_vendor=rom_cfg["device_vendor"],
                )
            successes.append(device)
            print(f"\n>>> [SUCCESS] {device} build succeeded!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {device}: {exc}", flush=True)
        print(f"\n>>> Device {index}/{total} finished.", flush=True)
        if failures:
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run a single or multi-ROM Android build from parsed CLI arguments."""
    from builders.common import archive_failure_log, wipe_rom_workspace
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    rom_data = load_config("rom")

    if args.rom.lower() == "all" or "," in args.rom:
        version = str(args.ver) if args.ver else next(
            (ver for cfg in rom_data.values() for ver in cfg.get("versions", {})), ""
        )
        if args.rom.lower() == "all":
            candidate_roms = [(k, cfg) for k, cfg in rom_data.items() if version in cfg.get("versions", {})]
        else:
            candidate_roms = []
            for item in (t.strip() for t in args.rom.split(",") if t.strip()):
                r_key = resolve_entry(rom_data, item, "ROM")
                r_cfg = rom_data[r_key]
                if version not in r_cfg.get("versions", {}):
                    raise KeyError(f"ROM '{r_cfg['name']}' has no configured version for Android {version}.")
                candidate_roms.append((r_key, r_cfg))
        if not candidate_roms:
            raise KeyError(f"No ROMs configured for Android version '{version}'.")

        plan = []
        for r_key, r_cfg in candidate_roms:
            ver_cfg = r_cfg["versions"][version]
            devices_cfg = ver_cfg.get("devices", {})
            devices = select_devices(devices_cfg, args.dev)
            variant = args.variant or os.environ.get("BUILD_VARIANT") or r_cfg["default_variant"]
            plan.append((r_key, r_cfg, ver_cfg, devices, variant))

        if args.dry_run:
            for _, r_cfg, ver_cfg, devices, variant in plan:
                dry_run_rom(r_cfg, ver_cfg, devices, variant)
            return successes, failures, True

        batch_items = [f"{r_cfg.get('name', r_key)} A{version} • {d}" for r_key, r_cfg, _, devs, _ in plan for d in devs]
        batch_total = len(batch_items)
        if batch_total > 1:
            first_key, first_cfg, first_ver, first_devs, first_var = plan[0]
            rom_sel = "all" if args.rom.lower() == "all" else ",".join(k for k, _, _, _, _ in plan)
            all_devs = list(dict.fromkeys(d for _, _, _, devs, _ in plan for d in devs))
            announce_batch_start(
                batch_items,
                f"--rom {rom_sel} --ver {version} --dev {','.join(all_devs)}",
                variant=first_var,
                work_dir=first_cfg["work_dir"],
            )

        total_roms = len(plan)
        offset = 0
        for rom_idx, (r_key, r_cfg, ver_cfg, devices, variant) in enumerate(plan, start=1):
            rom_name = r_cfg.get("name", r_key)
            devices_cfg = ver_cfg.get("devices", {})
            rom_mount = active_disk_mount(r_cfg["disk_mount"])
            work_dir = rebase_work_dir(r_cfg["work_dir"], r_cfg["disk_mount"], rom_mount)

            banner(
                f"[{rom_idx}/{total_roms}] BATCH PIPELINE: {rom_name} (Android {version})\n"
                f" Devices   : {', '.join(devices)}\n"
                f" Workspace : {work_dir}\n"
                f"{build_disk_banner_line()}"
                f" Target    : {ver_cfg['build_target']}",
                show_options=True,
            )
            rom_successes: list[str] = []
            rom_failures: list[str] = []
            try:
                if len(devices) == 1:
                    device = devices[0]
                    target_desc = f"--rom {r_key} --ver {version} --dev {device}"
                    label = f"{rom_name} {version} - {device}"
                    try:
                        with build_target_session(
                            target_desc,
                            display_label=label,
                            variant=variant,
                            work_dir=work_dir,
                            batch_index=offset + 1,
                            batch_total=batch_total,
                        ):
                            build_rom_device(
                                work_dir, ver_cfg, device, devices_cfg[device], variant,
                                sf_upload=sf_upload, gofile_upload=gofile_upload, label_prefix=rom_name,
                                device_vendor=r_cfg["device_vendor"],
                            )
                        rom_successes.append(label)
                    except Exception as exc:
                        rom_failures.append(f"{label} ({exc})")
                        print(f"\n>>> [ERROR] Failed to build {rom_name} for {device}: {exc}", flush=True)
                else:
                    ok, failed = build_rom_batch(
                        work_dir, r_cfg, ver_cfg, devices, variant,
                        rom_key=r_key, version=version, sf_upload=sf_upload, gofile_upload=gofile_upload,
                        batch_offset=offset, batch_total=batch_total,
                    )
                    rom_successes.extend(f"{rom_name} {version} - {d}" for d in ok)
                    rom_failures.extend(f"{rom_name} {version} - {d}" for d in failed)
            except Exception as exc:
                rom_failures.append(f"{rom_name} {version} ({exc})")
                print(f"\n>>> [ERROR] Batch build aborted for {rom_name}: {exc}", flush=True)

            offset += len(devices)
            successes.extend(rom_successes)
            failures.extend(rom_failures)
            if rom_failures:
                archive_failure_log(disk_mount=rom_mount, rom_key=r_key, version=version, work_dir=work_dir)
                print(">>> Multi-ROM batch stopped after failure; preserving the source and output tree.", flush=True)
                break
            wipe_rom_workspace(disk_mount=rom_mount, work_dir=work_dir)

        return successes, failures, False

    rom_key = resolve_entry(rom_data, args.rom, "ROM")
    rom_cfg = rom_data[rom_key]
    versions = rom_cfg.get("versions", {})
    if not versions:
        raise KeyError(f"{rom_cfg['name']} has no configured versions.")
    version = str(args.ver) if args.ver else next(iter(versions))
    if version not in versions:
        raise KeyError(f"Version '{version}' not configured for {rom_cfg['name']}. Available: {', '.join(versions)}")

    ver_cfg = versions[version]
    devices_cfg = ver_cfg.get("devices", {})
    devices = select_devices(devices_cfg, args.dev)
    variant = args.variant or os.environ.get("BUILD_VARIANT") or rom_cfg["default_variant"]

    rom_konly = bool(args.kernel_only)
    build_target = "bootimage dtboimage" if rom_konly else ver_cfg["build_target"]
    rom_upload_type = "kernel" if rom_konly else "rom"
    subdir_override = f"{ver_cfg['upload_subdir']}/Kernel" if rom_konly else ""

    if args.dry_run:
        dry_run_rom(rom_cfg, ver_cfg, devices, variant, build_target_override=build_target)
        return successes, failures, True

    work_dir = rebase_work_dir(rom_cfg["work_dir"], rom_cfg["disk_mount"])
    if len(devices) == 1:
        device = devices[0]
        target_desc = f"--rom {rom_key} --ver {version} --dev {device}" + (" --kernel-only" if rom_konly else "")
        label = f"{rom_cfg['name']} {version} - {device}" + (" (Kernel)" if rom_konly else "")
        try:
            with build_target_session(
                target_desc,
                display_label=label,
                variant=variant,
                work_dir=work_dir,
                batch_index=1,
                batch_total=1,
            ):
                build_rom_device(
                    work_dir, ver_cfg, device, devices_cfg[device], variant,
                    build_target=build_target, upload_type=rom_upload_type,
                    upload_subdir=(f"{device}/{subdir_override}" if subdir_override else None),
                    sf_upload=sf_upload, gofile_upload=gofile_upload, label_prefix=rom_cfg["name"],
                    device_vendor=rom_cfg["device_vendor"],
                )
            successes.append(label)
        except Exception as exc:
            failures.append(f"{label} ({exc})")
            print(f"\n>>> [ERROR] Failed to build {rom_cfg['name']} for {device}: {exc}", flush=True)
    else:
        batch_items = [f"{rom_cfg['name']} A{version} • {d}" + (" (Kernel)" if rom_konly else "") for d in devices]
        announce_batch_start(
            batch_items,
            f"--rom {rom_key} --ver {version} --dev {','.join(devices)}" + (" --kernel-only" if rom_konly else ""),
            variant=variant,
            work_dir=work_dir,
        )
        ok, failed = build_rom_batch(
            work_dir, rom_cfg, ver_cfg, devices, variant,
            rom_key=rom_key, version=version, sf_upload=sf_upload, gofile_upload=gofile_upload,
            build_target=build_target, upload_type=rom_upload_type, upload_subdir_override=subdir_override,
            batch_offset=0, batch_total=len(devices),
        )
        successes.extend(f"{rom_cfg['name']} {version} - {d}" for d in ok)
        failures.extend(f"{rom_cfg['name']} {version} - {d}" for d in failed)
    return successes, failures, False

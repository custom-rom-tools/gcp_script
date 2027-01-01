"""Linux mobile OS builder — syncs sources and delegates all build/packaging stages to each OS repo's build.sh."""

from __future__ import annotations

import os
import shlex
import shutil
from pathlib import Path

from builders.common import (
    announce_batch_start,
    announce_stage,
    banner,
    build_disk_banner_line,
    build_target_session,
    clean_sources,
    clone_local_manifest,
    repo_init,
    run_command,
    shell_join,
    sync_sources,
    upload_artifacts,
)
from builders.locks import soong_build_lock
from shared.config import ccache_shell_commands, rebase_work_dir

_POST_HAL_STAGES: dict[str, tuple[tuple[str, str], ...]] = {
    "ubuntu": (
        ("rootfs", "--boot-only"),
        ("rootfs", "--rootfs-only"),
        ("package", "--package-only"),
    ),
    "sailfish": (
        ("rootfs", "--sdk-only"),
        ("package", "--package-only"),
    ),
    "droidian": (
        ("rootfs", "--boot-only"),
        ("rootfs", "--rootfs-only"),
        ("package", "--package-only"),
    ),
}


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


def _device_manifest_url(linux_cfg: dict, device: str) -> str:
    """Resolve per-device manifest URL template (e.g. {device}-manifest.git)."""
    return str(linux_cfg["device_manifest_url"]).format(device=device)


def _adaptation_repo_dir(work_dir: Path, linux_cfg: dict) -> Path:
    """Resolve the OS-specific adaptation repository directory inside work_dir."""
    vendor = linux_cfg.get("device_vendor", "")
    common = linux_cfg.get("shared_common_device", "")
    shared_device = linux_cfg.get("shared_device", "")
    tpl = str(linux_cfg.get("adaptation_repo") or "").strip()
    if tpl:
        return work_dir / tpl.format(vendor=vendor, common=common, shared_device=shared_device)
    return work_dir / f"ubuntu-touch-{vendor}-{common}"


def _hal_done_marker(work_dir: Path, linux_cfg: dict, device: str) -> Path:
    os_type = str(linux_cfg.get("os_type") or "").lower()
    return work_dir / "out" / f".hal_done_{os_type}_{device}"


def dry_run_linux(linux_cfg: dict, linux_key: str, devices: list[str], variant: str) -> None:
    """Print validated configuration summary for a Linux OS target without building."""
    banner(f"[DRY-RUN] {linux_cfg['name']} valid")
    print(f" OS Key   : {linux_key} ({linux_cfg.get('os_type', '')})")
    print(f" Variant  : {variant}")
    print(f" Work Dir : {linux_cfg['work_dir']}")
    print(f" Base     : {linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]")
    print(f" Manifest : {linux_cfg['device_manifest_url']} [{linux_cfg['device_manifest_branch']}]")
    adapt_name = _adaptation_repo_dir(Path(linux_cfg["work_dir"]), linux_cfg).name
    print(f" Builder  : {adapt_name}/build.sh")
    for device in devices:
        lunches = ", ".join(linux_lunch_targets(linux_cfg, device, variant))
        print(f"  - {device}: lunch={lunches} | Upload -> {device.upper()}/{linux_cfg['upload_subdir']}")


def _has_prebuilt_android_artifacts(
    work_dir: Path,
    linux_cfg: dict,
    device: str,
    variant: str = "",
) -> tuple[bool, list[str]]:
    """Return (ready, missing_items) for resuming a Linux OS build straight from boot/SDK/rootfs."""
    os_type = str(linux_cfg.get("os_type") or "").lower()
    prod_out = work_dir / "out" / "target" / "product" / device
    missing: list[str] = []

    marker = _hal_done_marker(work_dir, linux_cfg, device)
    if not marker.is_file():
        missing.append(f"{marker} (Android HAL build has not completed cleanly)")
    elif variant and f"variant={variant}" not in marker.read_text(encoding="utf-8", errors="ignore").splitlines():
        missing.append(f"{marker} (variant mismatch; requested {variant})")

    if os_type == "sailfish":
        ds_dir = work_dir / "out" / "droid-system-imgs" / device
        for part in ("system", "vendor", "odm", "product", "system_ext"):
            p = ds_dir / f"{part}.img"
            if not (p.is_file() and p.stat().st_size > 0):
                missing.append(str(p))
        for img in ("hybris-boot.img", "dtbo.img"):
            p = prod_out / img
            if not (p.is_file() and p.stat().st_size > 0):
                missing.append(str(p))
        return (not missing, missing)

    if os_type == "ubuntu":
        stage = work_dir / "out" / f"ubuntu-touch-{device}"
        for img in ("vendor.img", "odm.img", "android-system.img"):
            p = stage / img
            if not (p.is_file() and p.stat().st_size > 0):
                missing.append(str(p))
        for img in ("dtb.img", "dtbo.img"):
            p = prod_out / img
            if not (p.is_file() and p.stat().st_size > 0):
                missing.append(str(p))
        kernel = prod_out / "obj" / "KERNEL_OBJ" / "arch" / "arm64" / "boot" / "Image.gz"
        if not ((kernel.is_file() and kernel.stat().st_size > 0) or ((prod_out / "kernel").is_file() and (prod_out / "kernel").stat().st_size > 0)):
            missing.append(str(kernel))
        return (not missing, missing)

    if os_type == "droidian":
        for img in ("system.img", "vendor.img", "odm.img", "dtbo.img", "dtb.img"):
            p = prod_out / img
            if not (p.is_file() and p.stat().st_size > 0):
                missing.append(str(p))
        kernel = prod_out / "obj" / "KERNEL_OBJ" / "arch" / "arm64" / "boot" / "Image.gz"
        if not ((kernel.is_file() and kernel.stat().st_size > 0) or ((prod_out / "kernel").is_file() and (prod_out / "kernel").stat().st_size > 0)):
            missing.append(str(kernel))
        return (not missing, missing)

    return (False, [f"unsupported os_type '{os_type}'"])


def _refresh_adaptation_repo(work_dir: Path, linux_cfg: dict) -> None:
    """Fast-sync only the active OS adaptation repo without resetting Android repos or hybris-patches."""
    adapt_dir = _adaptation_repo_dir(work_dir, linux_cfg)
    if not (adapt_dir / ".git").exists():
        return
    cmd = (
        f"remote=$(git -C {shlex.quote(str(adapt_dir))} remote | head -n1); "
        f"branch=$(git -C {shlex.quote(str(adapt_dir))} rev-parse --abbrev-ref HEAD); "
        f"if [ \"$branch\" = \"HEAD\" ] || [ -z \"$branch\" ]; then branch=main; fi; "
        f"if [ -n \"$remote\" ] && git -C {shlex.quote(str(adapt_dir))} fetch --depth=1 \"$remote\" \"$branch\"; then "
        f"git -C {shlex.quote(str(adapt_dir))} reset --hard FETCH_HEAD && "
        f"git -C {shlex.quote(str(adapt_dir))} clean -fd; "
        f"else echo '>>> [WARN] Refresh failed for {adapt_dir.name}; keeping checkout.'; fi"
    )
    run_command(
        cmd,
        cwd=work_dir,
        label=f"Refreshing {adapt_dir.name}",
        check=False,
    )


def _run_adapt_build(
    work_dir: Path,
    build_sh: Path,
    device: str,
    variant: str,
    mode_flag: str,
    *,
    with_ccache: bool = False,
) -> None:
    cmds = ["set -o pipefail"]
    if with_ccache:
        cmds.extend(ccache_shell_commands())
    cmds.append(
        f"BUILD_VARIANT={shlex.quote(variant)} bash {shlex.quote(str(build_sh))} "
        f"-d {shlex.quote(device)} --variant {shlex.quote(variant)} {mode_flag}"
    )
    run_command(
        shell_join(cmds),
        cwd=work_dir,
        label=f"{build_sh.parent.name}/build.sh -d {device} --variant {variant} {mode_flag}",
        pty=True,
    )


def _collect_bundles(work_dir: Path, linux_cfg: dict, device: str) -> list[Path]:
    os_type = str(linux_cfg.get("os_type") or "").lower()
    if os_type == "sailfish":
        out_dir = work_dir / "out" / "target" / "product" / device
        rec_zips = sorted(
            out_dir.glob(f"SailfishOS-*-Hybris*-{device.upper()}-*-recovery.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not rec_zips:
            raise RuntimeError(f"Sailfish OS recovery zip not found in {out_dir}")
        return [rec_zips[0]]

    stage_name = f"ubuntu-touch-{device}" if os_type == "ubuntu" else f"{os_type}-{device}"
    repo_stage = work_dir / "out" / stage_name
    rec_zips = sorted(repo_stage.glob("*-recovery.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    fb_zips = sorted(repo_stage.glob("*-fastboot.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not rec_zips or not fb_zips:
        raise RuntimeError(f"Expected recovery & fastboot zips not found in {repo_stage}")
    return [rec_zips[0], fb_zips[0]]


def _run_post_hal_and_package(work_dir: Path, linux_cfg: dict, build_sh: Path, device: str, variant: str) -> list[Path]:
    os_type = str(linux_cfg.get("os_type") or "").lower()
    stages = _POST_HAL_STAGES.get(os_type)
    if not stages:
        raise RuntimeError(f"Unsupported Linux os_type '{os_type}'")
    last_stage = ""
    for stage_key, mode_flag in stages:
        if stage_key != last_stage:
            label = (
                f"Build {linux_cfg['name']} Boot/Rootfs ({device})"
                if stage_key == "rootfs"
                else f"Package {linux_cfg['name']} Archives ({device})"
            )
            announce_stage(stage_key, label)
            last_stage = stage_key
        _run_adapt_build(work_dir, build_sh, device, variant, mode_flag)
    return _collect_bundles(work_dir, linux_cfg, device)


def build_linux(
    linux_cfg: dict,
    linux_key: str,
    devices: list[str],
    variant: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    skip_hal: bool = False,
    batch_offset: int = 0,
    batch_total: int = 1,
) -> tuple[list[str], list[str]]:
    """Sync, delegate build/packaging to each OS repo's build.sh, and upload artifacts."""
    work_dir = rebase_work_dir(linux_cfg["work_dir"], linux_cfg["disk_mount"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    linux_name = linux_cfg["name"]
    mode_label = (
        "Skip Android rebuild (boot/SDK/rootfs)"
        if skip_hal
        else "Full (sync + Android + rootfs)"
    )
    base_repo_label = f"{linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]"
    manifest_display = (
        _device_manifest_url(linux_cfg, devices[0])
        if len(devices) == 1
        else str(linux_cfg["device_manifest_url"])
    )
    manifest_label = f"{manifest_display} [{linux_cfg['device_manifest_branch']}]"
    banner(
        f"Building {linux_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f"{build_disk_banner_line()}"
        f" Base Repo : {base_repo_label}\n"
        f" Manifest  : {manifest_label}\n"
        f" Variant   : {variant}\n"
        f" Mode      : {mode_label}",
        show_options=True,
    )

    successes: list[str] = []
    failures: list[str] = []
    for dev_idx, device in enumerate(devices):
        if skip_hal:
            preset = {"init": "shared", "clean": "shared", "sync": "shared", "patch": "shared", "compile": "shared"}
        else:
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
                mode=mode_label,
                base_repo=base_repo_label,
                manifest=f"{_device_manifest_url(linux_cfg, device)} [{linux_cfg['device_manifest_branch']}]",
            ):
                adapt_dir = _adaptation_repo_dir(work_dir, linux_cfg)
                build_sh = adapt_dir / "build.sh"

                if skip_hal:
                    ready, missing = _has_prebuilt_android_artifacts(work_dir, linux_cfg, device, variant=variant)
                    if not ready:
                        raise RuntimeError(
                            "Cannot skip Android rebuild; missing prebuilt artifact(s): " + ", ".join(missing[:5])
                        )
                    _refresh_adaptation_repo(work_dir, linux_cfg)
                    print(f">>> Reusing Android images for {linux_name} ({device}); running rootfs/package.", flush=True)
                else:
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
                        clone_local_manifest(work_dir, _device_manifest_url(linux_cfg, device), linux_cfg["device_manifest_branch"])
                        clean_sources(work_dir)
                        sync_sources(work_dir)
                    elif "{device}" in str(linux_cfg.get("device_manifest_url", "")):
                        shutil.rmtree(work_dir / ".repo" / "local_manifests", ignore_errors=True)
                        clone_local_manifest(work_dir, _device_manifest_url(linux_cfg, device), linux_cfg["device_manifest_branch"])
                        clean_sources(work_dir)
                        sync_sources(work_dir)

                    if not build_sh.is_file():
                        raise RuntimeError(f"Standalone build.sh not found: {build_sh}")

                    hal_marker = _hal_done_marker(work_dir, linux_cfg, device)
                    hal_marker.unlink(missing_ok=True)
                    with soong_build_lock(f"{linux_name} ({device})", work_dir):
                        announce_stage("compile", f"Compile {linux_name} ({device})")
                        _run_adapt_build(work_dir, build_sh, device, variant, "--hal-only", with_ccache=True)
                    if not hal_marker.is_file():
                        hal_marker.parent.mkdir(parents=True, exist_ok=True)
                        hal_marker.write_text(
                            f"os_type={linux_cfg.get('os_type', '')}\ndevice={device}\nvariant={variant}\n",
                            encoding="utf-8",
                        )

                if not build_sh.is_file():
                    raise RuntimeError(f"Standalone build.sh not found: {build_sh}")

                bundles = _run_post_hal_and_package(work_dir, linux_cfg, build_sh, device, variant)

                remote_subdir = f"{device.upper()}/{linux_cfg['upload_subdir']}"
                if not upload_artifacts(
                    work_dir, remote_subdir, device, "linux",
                    sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_paths=bundles,
                ):
                    raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [OK] {linux_name} ({device})", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {linux_name} for {device}: {exc}", flush=True)
            print(">>> Stopping batch after failure.", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run a Linux OS build from parsed CLI arguments."""
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    linux_data = load_config("linux")
    target_arg = getattr(args, "linux", None) or getattr(args, "port", None) or ""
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
        _first_key, first_cfg, _first_devs, first_var = plan[0]
        os_sel = ",".join(k for k, _, _, _ in plan)
        all_devs = list(dict.fromkeys(d for _, _, devs, _ in plan for d in devs))
        announce_batch_start(
            batch_items,
            f"--linux {os_sel} --dev {','.join(all_devs)}",
            variant=first_var,
            work_dir=first_cfg["work_dir"],
        )

    skip_hal = bool(getattr(args, "skip_hal", False))
    offset = 0
    for l_key, cfg, devices, variant in plan:
        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_linux(
            cfg, l_key, devices, variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
            skip_hal=skip_hal, batch_offset=offset, batch_total=batch_total,
        )
        offset += len(devices)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
        if failures:
            break
    return successes, failures, False

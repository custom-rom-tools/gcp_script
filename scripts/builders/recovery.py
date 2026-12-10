"""OrangeFox / TWRP recovery build pipeline."""

from __future__ import annotations

import os
import shlex
import shutil
import time
from pathlib import Path

from builders.common import (
    announce_batch_start,
    announce_stage,
    banner,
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
from uploader.metadata import detect_twrp_version

QCOM_COMMON_REPO = "https://github.com/TeamWin/android_device_qcom_common.git"
QCOM_TWRP_COMMON_REPO = "https://github.com/TeamWin/android_device_qcom_twrp-common.git"
QCOM_BRANCH = "android-12.1"


def recovery_lunch_targets(rec_cfg: dict, flavor: str, device: str, variant: str) -> list[str]:
    release = rec_cfg.get("ofrp_release") or rec_cfg.get("lunch_release") or "bp2a"
    if flavor == "ofrp":
        return [
            f"twrp_{device}-{release}-{variant}",
            f"twrp_{device}-trunk_staging-{variant}",
            f"twrp_{device}-{variant}",
        ]
    pattern = rec_cfg.get("lunch_pattern", "twrp_{device}-{variant}")
    return [pattern.format(device=device, variant=variant, ofrp_release=release)]


def _ensure_qcom_dependencies(work_dir: Path) -> None:
    common = work_dir / "device" / "qcom" / "common"
    twrp_common = work_dir / "device" / "qcom" / "twrp-common"
    if not common.is_dir():
        common.parent.mkdir(parents=True, exist_ok=True)
        run_command(
            f"git clone --depth=1 {shlex.quote(QCOM_COMMON_REPO)} -b {shlex.quote(QCOM_BRANCH)} device/qcom/common",
            cwd=work_dir,
            label=">>> Cloning device/qcom/common",
        )
    if not twrp_common.is_dir():
        twrp_common.parent.mkdir(parents=True, exist_ok=True)
        run_command(
            f"git clone --depth=1 {shlex.quote(QCOM_TWRP_COMMON_REPO)} -b {shlex.quote(QCOM_BRANCH)} device/qcom/twrp-common",
            cwd=work_dir,
            label=">>> Cloning device/qcom/twrp-common",
        )


def _ensure_boardconfig_stub(work_dir: Path, device: str) -> None:
    if device.lower() == "sm7125":
        return
    shared = work_dir / "device" / "realme" / "sm7125" / "BoardConfig.mk"
    target = work_dir / "device" / "realme" / device / "BoardConfig.mk"
    if shared.is_file() and not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "DEVICE_PATH := device/realme/sm7125\ninclude device/realme/sm7125/BoardConfig.mk\n",
            encoding="utf-8",
        )
        print(f">>> Created BoardConfig stub for {device}", flush=True)


def _recovery_outputs(out_dir: Path, flavor: str) -> list[Path]:
    if not out_dir.is_dir():
        return []
    branded = "OrangeFox*" if flavor == "ofrp" else "TWRP*"
    found = [p for p in out_dir.glob(branded) if p.is_file() and p.stat().st_size > 0]
    plain = out_dir / "recovery.img"
    if plain.is_file() and plain.stat().st_size > 0:
        found.append(plain)
    return found


def _rename_recovery_artifacts(work_dir: Path, out_dir: Path, flavor: str, device: str) -> None:
    stamp = time.strftime("%Y%m%d")
    branded = "OrangeFox*" if flavor == "ofrp" else "TWRP*"
    existing = list(out_dir.glob(branded))

    if flavor == "ofrp":
        base_name = f"OrangeFox-R12.0-{stamp}-Unofficial-{device}"
    else:
        version = detect_twrp_version(work_dir, out_dir)
        base_name = f"TWRP-{version}_{stamp}-Unofficial-{device}"

    for suffix, plain_name in ((".img", "recovery.img"), (".zip", "recovery.zip")):
        plain = out_dir / plain_name
        if not plain.is_file() or plain.stat().st_size <= 0:
            continue
        if any(p.name.endswith(suffix) for p in existing):
            continue
        new_path = out_dir / f"{base_name}{suffix}"
        print(f">>> Renaming {plain.name} -> {new_path.name}", flush=True)
        try:
            if new_path.exists():
                new_path.unlink()
            plain.rename(new_path)
        except OSError as exc:
            print(f">>> [WARN] Could not rename {plain.name}: {exc}", flush=True)


def _compile_recovery(
    work_dir: Path,
    flavor: str,
    device: str,
    build_target: str,
    lunch_targets: list[str],
) -> None:
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    vendorsetup = next(
        (
            f"source {shlex.quote(c)}"
            for c in (f"device/realme/{device}/vendorsetup.sh", "device/realme/sm7125/vendorsetup.sh")
            if (work_dir / c).is_file()
        ),
        "",
    )

    commands = [
        "set -o pipefail",
        "export ALLOW_MISSING_DEPENDENCIES=true",
        'export LC_ALL="C.UTF-8"',
    ]
    if flavor == "ofrp":
        commands.append("export FOX_USE_TWRP_RECOVERY_IMAGE_BUILDER=1")
    commands.extend([
        "set +e; source build/envsetup.sh; set -e",
        "export USE_CCACHE=0",
        "export CCACHE_DISABLE=1",
        "unset CCACHE_EXEC CCACHE_DIR",
    ])
    if vendorsetup:
        commands.append(f"set +e; {vendorsetup}; set -e")
    commands.append(f"{{ {lunch_chain}; }}")
    targets = " ".join(shlex.quote(t) for t in build_target.split())
    commands.append("echo '>>> [SOONG_FINAL_BUILD]'")
    commands.append(f"m -j{nproc} {targets}")
    run_command(shell_join(commands), cwd=work_dir, label=f">>> Compiling {build_target} ({lunch_targets[0]})", pty=True)


def build_recovery_flavor(
    rec_cfg: dict,
    flavor: str,
    devices: list[str],
    *,
    sf_upload: bool,
    gofile_upload: bool,
    batch_offset: int = 0,
    batch_total: int = 1,
) -> tuple[list[str], list[str]]:
    work_dir = Path(rec_cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    rec_name = rec_cfg["name"]
    build_target = rec_cfg.get("build_target", "recoveryimage")
    variant = os.environ.get("BUILD_VARIANT", rec_cfg.get("default_variant", "eng"))

    banner(
        f"Building {rec_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f" Base Repo : {rec_cfg['base_manifest_url']} [{rec_cfg['base_manifest_branch']}]\n"
        f" Device    : {rec_cfg['device_manifest_url']} [{rec_cfg['device_manifest_branch']}]\n"
        f" Variant   : {variant}"
    )

    successes: list[str] = []
    failures: list[str] = []
    for dev_idx, device in enumerate(devices):
        preset = None if dev_idx == 0 else {"init": "shared", "sync": "shared", "patch": "shared"}
        target_desc = f"--recovery {flavor} --dev {device}"
        try:
            with build_target_session(
                target_desc,
                display_label=f"{rec_name} - {device}",
                variant=variant,
                work_dir=work_dir,
                batch_index=batch_offset + dev_idx + 1,
                batch_total=batch_total,
                preset_stages=preset,
            ):
                if dev_idx == 0:
                    for rel in (".repo/local_manifests", "device/realme/sm7125"):
                        shutil.rmtree(work_dir / rel, ignore_errors=True)
                    for path in work_dir.glob("device/realme/RMX*"):
                        shutil.rmtree(path, ignore_errors=True)

                    repo_init(work_dir, rec_cfg["base_manifest_url"], rec_cfg["base_manifest_branch"])
                    clone_local_manifest(work_dir, rec_cfg["device_manifest_url"], rec_cfg["device_manifest_branch"])
                    clean_sources(work_dir)
                    sync_sources(work_dir)
                    _ensure_qcom_dependencies(work_dir)
                    invoke_helper("patch.py", ["--target", "recovery", "--flavor", flavor, "--dev", "all"], work_dir)

                _ensure_boardconfig_stub(work_dir, device)
                out_dir = work_dir / "out" / "target" / "product" / device
                if out_dir.is_dir():
                    for pattern in ("recovery.img", "recovery.zip", "OrangeFox*", "TWRP*"):
                        for stale in out_dir.glob(pattern):
                            if stale.is_file():
                                stale.unlink()

                lunch_targets = recovery_lunch_targets(rec_cfg, flavor, device, variant)
                announce_stage("compile", f"Compile Recovery ({device})")
                _compile_recovery(work_dir, flavor, device, build_target, lunch_targets)

                if not _recovery_outputs(out_dir, flavor):
                    raise RuntimeError("no valid recovery image/zip was produced")

                _rename_recovery_artifacts(work_dir, out_dir, flavor, device)
                remote_subdir = f"{device.upper()}/{rec_cfg['upload_subdir']}"
                if not upload_artifacts(
                    work_dir, remote_subdir, device, "recovery",
                    sf_upload=sf_upload, gofile_upload=gofile_upload,
                ):
                    raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [SUCCESS] {rec_name} build succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {rec_name} for {device}: {exc}", flush=True)
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], int | None]:
    """Execute or dry-run a recovery build from parsed CLI arguments."""
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    rec_data = load_config("recovery")
    flavors = list(rec_data.keys()) if args.recovery.lower() == "all" else [resolve_entry(rec_data, args.recovery, "recovery flavor")]

    if not args.dev:
        print("Error: --dev is required for recovery builds.")
        return successes, failures, 2

    plan = []
    for flavor in flavors:
        cfg = rec_data[flavor]
        devices = select_devices(cfg.get("devices", {}), args.dev)
        variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg.get("default_variant", "eng")
        plan.append((flavor, cfg, devices, variant))

    if args.dry_run:
        for flavor, cfg, devices, variant in plan:
            banner(f"=== [DRY-RUN] Recovery Configuration Valid: {cfg['name']} ===")
            print(f" Devices : {devices}")
            print(f" Variant : {variant}")
            print(f" Work Dir: {cfg['work_dir']}")
            print(f" Base    : {cfg['base_manifest_url']} [{cfg['base_manifest_branch']}]")
            for device in devices:
                print(f"  - {device}: {', '.join(recovery_lunch_targets(cfg, flavor, device, variant))}")
        return successes, failures, True

    batch_items = [f"{cfg['name']} • {d}" for _, cfg, devs, _ in plan for d in devs]
    batch_total = len(batch_items)
    if batch_total > 1:
        first_flavor, first_cfg, first_devs, first_var = plan[0]
        flav_sel = "all" if args.recovery.lower() == "all" else ",".join(f for f, _, _, _ in plan)
        all_devs = list(dict.fromkeys(d for _, _, devs, _ in plan for d in devs))
        announce_batch_start(
            batch_items,
            f"--recovery {flav_sel} --dev {','.join(all_devs)}",
            variant=first_var,
            work_dir=first_cfg["work_dir"],
        )

    offset = 0
    for flavor, cfg, devices, variant in plan:
        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_recovery_flavor(
            cfg, flavor, devices, sf_upload=sf_upload, gofile_upload=gofile_upload,
            batch_offset=offset, batch_total=batch_total,
        )
        offset += len(devices)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
        if failures:
            break
    return successes, failures, None

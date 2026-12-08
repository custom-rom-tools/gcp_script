#!/usr/bin/env python3
"""
Unified Android ROM, Recovery & Kernel Build Engine (scripts/build.py)

Parameters and manifests are loaded from ``configs/*.json``:
  ROM      : repo init -> local manifest -> clean/sync -> lunch -> m <target>
  Recovery : OrangeFox/TWRP base repo -> local manifest -> clean/sync -> m recoveryimage
  Kernel   : Standalone kernel repo + prebuilt Clang/GCC + libufdt + AnyKernel3 -> .zip
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_FARM_ROOT = Path.home() / ".gcp_farm"
for _p in (
    str(_SCRIPT_DIR.parent),
    str(_SCRIPT_DIR),
    str(_FARM_ROOT),
    str(_FARM_ROOT / "scripts"),
    "/tmp",
    "/tmp/scripts",
):
    if _p not in sys.path:
        sys.path.append(_p)

from builders.common import (  # noqa: E402
    archive_failure_log,
    banner,
    env_truthy,
    get_new_upload_links,
    get_recorded_upload_links,
    load_env,
    wipe_rom_workspace,
)
from builders.kernel import build_standalone_kernel, resolve_kernel_flavors  # noqa: E402
from builders.oem_port import build_oem_port, dry_run_oem_port  # noqa: E402
from builders.port import build_port, dry_run_port  # noqa: E402
from builders.recovery import build_recovery_flavor, recovery_lunch_targets  # noqa: E402
from builders.rom import build_rom_batch, build_rom_device, dry_run_rom  # noqa: E402
from shared.config import load_config, ordered_devices, resolve_device, resolve_entry  # noqa: E402


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified Android ROM, Recovery, Kernel & Linux Port Build Runner")
    parser.add_argument("--rom", default=None, help="ROM name or comma-separated list / all")
    parser.add_argument("--ver", "--version", default=None, help="Android version")
    parser.add_argument("--kernel", default=None, help="Kernel name (atoll)")
    parser.add_argument("--recovery", "--flavor", default=None, help="Recovery flavor: ofrp, twrp, all")
    parser.add_argument("--port", "--os", default=None, help="Linux OS target: ubuntu, sailfish, all")
    parser.add_argument("--port-rom", "--oem-port", dest="port_rom", default=None, help="OEM Port ROM: oxygenos, coloros, realmeui, hyperos, oneui")
    parser.add_argument("--donor", default="auto", help="Donor A16 preset/URL/path (for --port-rom, default: auto)")
    parser.add_argument("--base", default="auto", help="RMX2170 A16 base ROM key/zip/dir (for --port-rom, default: auto)")
    parser.add_argument("--enforcing", action="store_true", help="Keep SELinux enforcing on port-rom boot.img (default patches permissive for bring-up)")
    parser.add_argument("--dev", "--device", default=None, help="Target device code or all")
    parser.add_argument("--variant", "--type", default=None, help="Build variant: userdebug, user, eng")
    parser.add_argument("--kernel-flavor", default=None, help="Kernel flavor: ksu, sukisu, stock, custom, all")
    parser.add_argument("--kernel-only", action="store_true", help="Compile bootimage dtboimage from ROM source")
    parser.add_argument("--sf", action="store_true", help="Upload release to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Skip SourceForge upload")
    parser.add_argument("--gofile", action="store_true", help="Upload release to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true", help="Skip Gofile.io upload")
    parser.add_argument("--no-shutdown", action="store_true", help="Never power off the VM at the end")
    parser.add_argument("--dry-run", "--validate", action="store_true", help="Validate build configs without compiling")
    return parser.parse_args(argv)


def upload_preferences(args: argparse.Namespace) -> tuple[bool, bool]:
    sf_upload = True if args.sf else (False if args.no_sf else env_truthy("SF_UPLOAD", False))
    if args.no_gofile:
        gofile_upload = False
    elif args.gofile:
        gofile_upload = True
    else:
        gofile_upload = not env_truthy("SKIP_GOFILE", False) and env_truthy("DEFAULT_GOFILE_UPLOAD", True)
    return sf_upload, gofile_upload


def report_summary(successes: list[str], failures: list[str], upload_links: list[str] | None = None) -> int:
    banner("BUILD SUMMARY REPORT")
    if successes:
        print(" Successful Builds:")
        for item in successes:
            print(f"  [OK] {item}")
    if failures:
        print(" Failed Builds:")
        for item in failures:
            print(f"  [FAIL] {item}")

    links_to_display = list(upload_links) if upload_links else []
    if not links_to_display and successes:
        all_links = get_recorded_upload_links()
        if all_links:
            links_to_display = all_links[-len(successes):]

    if links_to_display:
        print("\n Upload Links:")
        for raw_line in links_to_display:
            print(f"  • {re.sub(r'^\\[\\d{4}-\\d{2}-\\d{2}[^\\]]+\\]\\s*', '', raw_line)}")
    banner("")
    return 1 if failures else 0


def maybe_shutdown(failures: list[str], args: argparse.Namespace) -> None:
    if failures or args.no_shutdown or not env_truthy("AUTO_SHUTDOWN", True):
        return
    print("\nAuto-shutdown enabled: Powering down VM in 10 seconds to stop billing...", flush=True)
    time.sleep(10)
    subprocess.run(["sudo", "poweroff"], check=False)


def _select_devices(devices_cfg: dict, requested: str | None) -> list[str]:
    if not requested or requested.lower() == "all":
        return ordered_devices(devices_cfg)
    return [resolve_device(devices_cfg, requested)]


def _run_recovery(args: argparse.Namespace, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], int | None]:
    successes: list[str] = []
    failures: list[str] = []
    rec_data = load_config("recovery")
    flavors = list(rec_data.keys()) if args.recovery.lower() == "all" else [resolve_entry(rec_data, args.recovery, "recovery flavor")]

    if not args.dev:
        print("Error: --dev is required for recovery builds.")
        return successes, failures, 2

    for flavor in flavors:
        cfg = rec_data[flavor]
        devices = _select_devices(cfg.get("devices", {}), args.dev)
        variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg.get("default_variant", "eng")
        if args.dry_run:
            banner(f"=== [DRY-RUN] Recovery Configuration Valid: {cfg['name']} ===")
            print(f" Devices : {devices}")
            print(f" Variant : {variant}")
            print(f" Work Dir: {cfg['work_dir']}")
            print(f" Base    : {cfg['base_manifest_url']} [{cfg['base_manifest_branch']}]")
            for device in devices:
                print(f"  - {device}: {', '.join(recovery_lunch_targets(cfg, flavor, device, variant))}")
            continue

        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_recovery_flavor(cfg, flavor, devices, sf_upload=sf_upload, gofile_upload=gofile_upload)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
    return successes, failures, None


def _run_kernel(args: argparse.Namespace, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    successes: list[str] = []
    failures: list[str] = []
    kern_data = load_config("kernel")
    kern_cfg = kern_data[resolve_entry(kern_data, args.kernel, "kernel")]
    versions = kern_cfg.get("versions", {})
    if not versions:
        raise KeyError(f"{kern_cfg['name']} has no configured versions.")

    version = str(args.ver) if args.ver else next(iter(versions))
    if version not in versions:
        raise KeyError(f"Version '{version}' not configured for {kern_cfg['name']}. Available: {', '.join(versions)}")
    ver_cfg = versions[version]
    devices_cfg = ver_cfg.get("devices", {})
    if not args.dev or args.dev.lower() == "all":
        devices = ["sm7125"] if "sm7125" in devices_cfg else ordered_devices(devices_cfg)
    else:
        devices = [resolve_device(devices_cfg, args.dev)]

    flavors = resolve_kernel_flavors(ver_cfg, kern_cfg, args.kernel_flavor)
    if args.dry_run:
        print(f"=== [DRY-RUN] Kernel Configuration Valid: {kern_cfg['name']} ===")
        print(f" Mode      : {kern_cfg.get('build_mode', 'standalone_anykernel3')}")
        print(f" Version   : Android {version}")
        print(f" Kernel    : {kern_cfg['kernel_repo_url']}")
        print(f" Defconfig : {kern_cfg.get('defconfig', 'atoll_defconfig')}")
        print(f" Devices   : {devices} (AnyKernel3 supports RMX2061/RMX2170/RMX3081)")
        print(f" Work Dir  : {ver_cfg['work_dir']}")
        for f_key, f_cfg in flavors:
            print(f"  * Flavor [{f_key}]: {f_cfg['name']} | branch={f_cfg['kernel_branch']} | zip={f_cfg.get('zip_prefix', 'Atoll-Kernel')}-A{version}-*.zip")
        for device in devices:
            print(f"  - Upload {device} -> {device.upper()}/{ver_cfg['upload_subdir']}")
        return successes, failures, True

    for f_key, f_cfg in flavors:
        for device in devices:
            try:
                build_standalone_kernel(
                    Path(ver_cfg["work_dir"]), kern_cfg, ver_cfg, version, device,
                    flavor_key=f_key, flavor_cfg=f_cfg, sf_upload=sf_upload, gofile_upload=gofile_upload,
                )
                successes.append(f"{f_cfg['name']} A{version} - {device}")
            except Exception as exc:
                failures.append(f"{f_cfg['name']} A{version} - {device} ({exc})")
                print(f"\n>>> [ERROR] Failed to build {f_cfg['name']} for {device}: {exc}", flush=True)
                break
        if failures:
            break
    return successes, failures, False


def _run_port(args: argparse.Namespace, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    successes: list[str] = []
    failures: list[str] = []
    port_data = load_config("port")
    if args.port.lower() == "all":
        port_keys = list(port_data.keys())
    else:
        port_keys = [
            resolve_entry(port_data, item.strip(), "Linux port")
            for item in args.port.split(",") if item.strip()
        ]

    for p_key in port_keys:
        cfg = port_data[p_key]
        devices = _select_devices(cfg.get("devices", {}), args.dev)
        variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg.get("default_variant", "userdebug")
        if args.dry_run:
            dry_run_port(cfg, p_key, devices, variant)
            continue

        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_port(cfg, p_key, devices, variant, sf_upload=sf_upload, gofile_upload=gofile_upload)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
        if failures:
            break
    return successes, failures, bool(args.dry_run)


def _run_port_rom(args: argparse.Namespace, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    successes: list[str] = []
    failures: list[str] = []
    oem_data = load_config("oem_port")
    oem_key = resolve_entry(oem_data, args.port_rom, "OEM Port ROM")
    cfg = oem_data[oem_key]
    devices = _select_devices(cfg.get("devices", {}), args.dev)
    variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg.get("default_variant", "userdebug")
    if args.dry_run:
        dry_run_oem_port(cfg, oem_key, devices, variant, donor_input=args.donor, base_source=args.base, permissive=not args.enforcing)
        return successes, failures, True

    os.environ["BUILD_VARIANT"] = variant
    ok, failed = build_oem_port(
        cfg, oem_key, devices, variant,
        donor_input=args.donor, base_source=args.base,
        permissive=not args.enforcing,
        sf_upload=sf_upload, gofile_upload=gofile_upload,
    )
    successes.extend(f"{cfg['name']} - {d}" for d in ok)
    failures.extend(f"{cfg['name']} - {d}" for d in failed)
    return successes, failures, False


def _run_rom(args: argparse.Namespace, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    successes: list[str] = []
    failures: list[str] = []
    rom_data = load_config("rom")

    if args.rom.lower() == "all" or "," in args.rom:
        version = str(args.ver) if args.ver else "16"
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

        total_roms = len(candidate_roms)
        for rom_idx, (r_key, r_cfg) in enumerate(candidate_roms, start=1):
            rom_name = r_cfg.get("name", r_key)
            ver_cfg = r_cfg["versions"][version]
            devices_cfg = ver_cfg.get("devices", {})
            devices = _select_devices(devices_cfg, args.dev)
            variant = args.variant or os.environ.get("BUILD_VARIANT") or r_cfg.get("default_variant", "userdebug")

            if args.dry_run:
                dry_run_rom(r_cfg, ver_cfg, devices, variant)
                continue

            banner(
                f"[{rom_idx}/{total_roms}] BATCH PIPELINE: {rom_name} (Android {version})\n"
                f" Devices   : {', '.join(devices)}\n"
                f" Workspace : {ver_cfg['work_dir']}\n"
                f" Target    : {ver_cfg.get('build_target', 'bacon')}"
            )
            work_dir = Path(ver_cfg["work_dir"])
            rom_successes: list[str] = []
            rom_failures: list[str] = []
            try:
                if len(devices) == 1:
                    device = devices[0]
                    try:
                        build_rom_device(
                            work_dir, ver_cfg, device, devices_cfg[device], variant,
                            sf_upload=sf_upload, gofile_upload=gofile_upload, label_prefix=rom_name,
                        )
                        rom_successes.append(f"{rom_name} {version} - {device}")
                    except Exception as exc:
                        rom_failures.append(f"{rom_name} {version} - {device} ({exc})")
                        print(f"\n>>> [ERROR] Failed to build {rom_name} for {device}: {exc}", flush=True)
                else:
                    ok, failed = build_rom_batch(
                        work_dir, r_cfg, ver_cfg, devices, variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
                    )
                    rom_successes.extend(f"{rom_name} {version} - {d}" for d in ok)
                    rom_failures.extend(f"{rom_name} {version} - {d}" for d in failed)
            except Exception as exc:
                rom_failures.append(f"{rom_name} {version} ({exc})")
                print(f"\n>>> [ERROR] Batch build aborted for {rom_name}: {exc}", flush=True)

            successes.extend(rom_successes)
            failures.extend(rom_failures)
            if rom_failures:
                archive_failure_log(disk_mount=ver_cfg.get("disk_mount", "/mnt/rom"), rom_key=r_key, version=version, work_dir=work_dir)
                print(">>> Multi-ROM batch stopped after failure; preserving the source and output tree.", flush=True)
                break
            wipe_rom_workspace(disk_mount=ver_cfg.get("disk_mount", "/mnt/rom"), work_dir=work_dir)

        return successes, failures, bool(args.dry_run)

    rom_cfg = rom_data[resolve_entry(rom_data, args.rom, "ROM")]
    versions = rom_cfg.get("versions", {})
    if not versions:
        raise KeyError(f"{rom_cfg['name']} has no configured versions.")
    version = str(args.ver) if args.ver else next(iter(versions))
    if version not in versions:
        raise KeyError(f"Version '{version}' not configured for {rom_cfg['name']}. Available: {', '.join(versions)}")

    ver_cfg = versions[version]
    devices_cfg = ver_cfg.get("devices", {})
    devices = _select_devices(devices_cfg, args.dev)
    variant = args.variant or os.environ.get("BUILD_VARIANT") or rom_cfg.get("default_variant", "userdebug")

    rom_konly = bool(args.kernel_only)
    build_target = "bootimage dtboimage" if rom_konly else ver_cfg.get("build_target", "bacon")
    rom_upload_type = "kernel" if rom_konly else "rom"
    subdir_override = f"{ver_cfg['upload_subdir_suffix']}/Kernel" if rom_konly else ""

    if args.dry_run:
        dry_run_rom(rom_cfg, ver_cfg, devices, variant, build_target_override=build_target)
        return successes, failures, True

    if len(devices) == 1:
        device = devices[0]
        try:
            build_rom_device(
                Path(ver_cfg["work_dir"]), ver_cfg, device, devices_cfg[device], variant,
                build_target=build_target, upload_type=rom_upload_type,
                upload_subdir=(f"{device}/{subdir_override}" if subdir_override else None),
                sf_upload=sf_upload, gofile_upload=gofile_upload, label_prefix=rom_cfg["name"],
            )
            successes.append(f"{rom_cfg['name']} {version} - {device}" + (" (Kernel)" if rom_konly else ""))
        except Exception as exc:
            failures.append(f"{rom_cfg['name']} {version} - {device} ({exc})")
            print(f"\n>>> [ERROR] Failed to build {rom_cfg['name']} for {device}: {exc}", flush=True)
    else:
        ok, failed = build_rom_batch(
            Path(ver_cfg["work_dir"]), rom_cfg, ver_cfg, devices, variant,
            sf_upload=sf_upload, gofile_upload=gofile_upload,
            build_target=build_target, upload_type=rom_upload_type, upload_subdir_override=subdir_override,
        )
        successes.extend(f"{rom_cfg['name']} {version} - {d}" for d in ok)
        failures.extend(f"{rom_cfg['name']} {version} - {d}" for d in failed)
    return successes, failures, False


def main(argv: list[str] | None = None) -> int:
    load_env()
    args = parse_args(argv if argv is not None else sys.argv[1:])
    sf_upload, gofile_upload = upload_preferences(args)
    initial_links = get_recorded_upload_links()
    successes: list[str] = []
    failures: list[str] = []

    if sum([bool(args.rom), bool(args.recovery), bool(args.kernel), bool(args.port), bool(args.port_rom)]) != 1:
        print("Error: specify exactly one of --rom, --recovery, --kernel, --port, or --port-rom.")
        return 2

    try:
        if args.recovery:
            successes, failures, code = _run_recovery(args, sf_upload, gofile_upload)
            if code is not None:
                return code
        elif args.kernel:
            successes, failures, early_return = _run_kernel(args, sf_upload, gofile_upload)
            if early_return:
                return report_summary([], [])
        elif args.port:
            successes, failures, early_return = _run_port(args, sf_upload, gofile_upload)
            if early_return:
                return report_summary([], [])
        elif args.port_rom:
            successes, failures, early_return = _run_port_rom(args, sf_upload, gofile_upload)
            if early_return:
                return report_summary([], [])
        else:
            successes, failures, early_return = _run_rom(args, sf_upload, gofile_upload)
            if early_return:
                return report_summary([], [])
    except (KeyError, FileNotFoundError) as exc:
        print(f"Error: {exc}")
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"\n>>> [ERROR] Command failed with exit code {exc.returncode}: {exc.cmd}")
        failures.append(str(exc.cmd))
    except Exception as exc:
        print(f"\n>>> [ERROR] {exc}")
        failures.append(str(exc))

    rc = report_summary(successes, failures, upload_links=get_new_upload_links(initial_links))
    if not args.dry_run:
        maybe_shutdown(failures, args)
    return rc


if __name__ == "__main__":
    sys.exit(main())

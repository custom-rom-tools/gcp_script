"""Android 16 Port ROM Kitchen orchestrator."""

from __future__ import annotations

import os
from pathlib import Path

from builders.common import banner, upload_artifacts
from builders.port_rom.donor import fetch_or_resolve_donor as _fetch_or_resolve_donor
from builders.port_rom.donor import resolve_donor_preset
from builders.port_rom.package import package_oem_release as _package_oem_release
from builders.port_rom.stage import stage_and_patch as _stage_and_patch
from builders.port_rom.unpack import resolve_or_build_base as _resolve_or_build_base
from builders.port_rom.unpack import unpack_donor as _unpack_donor


def dry_run_port_rom(
    oem_cfg: dict,
    oem_key: str,
    devices: list[str],
    variant: str,
    *,
    donor_input: str = "",
    base_source: str = "auto",
    permissive: bool = True,
) -> None:
    """Validate and print resolved OEM A16 Port Kitchen settings without running builds."""
    banner(f"=== [DRY-RUN] OEM Port Kitchen Valid: {oem_cfg['name']} ===")
    print(f" Port Key : {oem_key} (family: {oem_cfg.get('oem_family', '')})")
    print(f" Work Dir : {oem_cfg['work_dir']}")
    try:
        spec, fallback, label = resolve_donor_preset(donor_input or "auto", oem_cfg)
        print(f" Donor    : {label} [{spec}]" + (f" (fallback: {fallback})" if fallback else ""))
    except Exception as exc:
        print(f" Donor    : {donor_input or f'<unavailable: {exc}>'}")
    print(f" Base ROM : {base_source or 'auto'} ({variant}) | SELinux={'permissive' if permissive else 'enforcing'}")
    print(f" Parts    : {', '.join(oem_cfg.get('donor_partitions', []))}")
    for device in devices:
        dcfg = oem_cfg.get("devices", {}).get(device, {})
        print(
            f"  - {device}: base={dcfg.get('default_base_rom', 'evolution')} A{dcfg.get('default_base_ver', '16')} "
            f"| super={dcfg.get('super_size', 8476688384)} -> Upload {device.upper()}/{oem_cfg['upload_subdir']}"
        )


def build_port_rom(
    oem_cfg: dict,
    oem_key: str,
    devices: list[str],
    variant: str,
    *,
    donor_input: str,
    base_source: str = "auto",
    permissive: bool = True,
    sf_upload: bool,
    gofile_upload: bool,
) -> tuple[list[str], list[str]]:
    """Run the full Port ROM Kitchen pipeline and upload the packaged recovery-flashable archive."""
    work_dir = Path(oem_cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    banner(
        f"Port ROM Kitchen: {oem_cfg['name']} ({', '.join(devices)})\n"
        f" Workspace : {work_dir}\n"
        f" Donor     : {donor_input or 'auto'}\n"
        f" Base ROM  : {base_source or 'auto'} ({variant}) | SELinux={'permissive' if permissive else 'enforcing'}"
    )

    donor_path = _fetch_or_resolve_donor(donor_input or "auto", Path("/mnt/port_rom/donors"), oem_cfg=oem_cfg)
    raw_donor_imgs = _unpack_donor(donor_path, work_dir / "donor_raw", oem_cfg, work_dir)

    successes: list[str] = []
    failures: list[str] = []
    for device in devices:
        dev_cfg = oem_cfg.get("devices", {}).get(device, {})
        base_dir = work_dir / f"base_{device}"
        try:
            base_imgs = _resolve_or_build_base(
                base_source, oem_cfg, device, dev_cfg, variant, base_dir, permissive=permissive,
            )
            patched_imgs = _stage_and_patch(raw_donor_imgs, oem_cfg, device, dev_cfg, work_dir)
            bundle = _package_oem_release(
                base_imgs, patched_imgs, oem_cfg, oem_key, device, dev_cfg,
                donor_input or "auto", work_dir, base_dir, permissive=permissive,
            )
            remote_subdir = f"{device.upper()}/{oem_cfg['upload_subdir']}"
            if not upload_artifacts(
                work_dir, remote_subdir, device, "port_rom",
                sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=bundle,
            ):
                raise RuntimeError("upload failed")
            successes.append(device)
            print(f"\n>>> [SUCCESS] {oem_cfg['name']} recovery-flashable port succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {oem_cfg['name']} for {device}: {exc}", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run an A16 Port ROM build from parsed CLI arguments."""
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    oem_data = load_config("port_rom")
    oem_key = resolve_entry(oem_data, args.port_rom, "Port ROM")
    cfg = oem_data[oem_key]
    devices = select_devices(cfg.get("devices", {}), args.dev)
    variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg.get("default_variant", "userdebug")
    if args.dry_run:
        dry_run_port_rom(cfg, oem_key, devices, variant, donor_input=args.donor, base_source=args.base, permissive=not args.enforcing)
        return successes, failures, True

    os.environ["BUILD_VARIANT"] = variant
    ok, failed = build_port_rom(
        cfg, oem_key, devices, variant,
        donor_input=args.donor, base_source=args.base,
        permissive=not args.enforcing,
        sf_upload=sf_upload, gofile_upload=gofile_upload,
    )
    successes.extend(f"{cfg['name']} - {d}" for d in ok)
    failures.extend(f"{cfg['name']} - {d}" for d in failed)
    return successes, failures, False

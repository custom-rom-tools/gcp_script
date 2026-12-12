"""Android Port ROM Kitchen target menus, donor prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import MOUNT_POINTS, resolve_build_disk
from cli.infra.runner import dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, DEVICE_ACTION_DOWNLOAD, DEVICE_ACTION_REUPLOAD, DIM, GREEN, NC, RED,
    clear_screen, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, prompt_simple_device, read_input,
)
from shared.config import get_display_name, load_config, resolve_entry


PORT_ROM_CONFIG = load_config("port_rom")
PORT_ROM_COMMANDS = tuple(
    dict.fromkeys(
        name
        for key, cfg in PORT_ROM_CONFIG.items()
        for name in (key, *(cfg.get("aliases") or []))
    )
)
CLI_COMMANDS = ("port-rom", "port_rom", *PORT_ROM_COMMANDS)
FORCED_COMMANDS = PORT_ROM_COMMANDS

def _port_rom_artifact_patterns() -> list[str]:
    prefixes = {
        str(cfg["archive_prefix"]).strip()
        for cfg in PORT_ROM_CONFIG.values()
        if cfg.get("archive_prefix")
    }
    return [*(f"{prefix}*.zip" for prefix in sorted(prefixes)), "*-Port-*.zip", "*.zip", "*sha256*", "*md5*"]


DOWNLOAD_SPECS = {
    "port_rom": {
        "label": "Port ROMs",
        "patterns": _port_rom_artifact_patterns(),
        "roots": f"{MOUNT_POINTS['port_rom']} {MOUNT_POINTS['rom']} /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*' -not -path '*/donor_raw/*' -not -path '*/stage/*' -not -path '*/base_*/*' -not -path '*/ota_stage/*'",
    }
}


def load_port_rom_devices(oem_key: str) -> dict:
    return PORT_ROM_CONFIG.get(oem_key, {}).get("devices", {})


def _port_android_version(oem_cfg: dict | None = None) -> str:
    """Return the configured Android version for a Port ROM (or the first one)."""
    if oem_cfg and oem_cfg.get("android_version"):
        return str(oem_cfg["android_version"])
    for cfg in PORT_ROM_CONFIG.values():
        if isinstance(cfg, dict) and cfg.get("android_version"):
            return str(cfg["android_version"])
    return ""


def _port_base_device(oem_cfg: dict | None = None) -> str:
    """Human label for the first configured Port ROM target device."""
    devices = (oem_cfg or {}).get("devices") or {}
    for code, info in devices.items():
        if isinstance(info, dict):
            return str(info.get("name") or info.get("codename") or code)
        return str(code)
    return "target device"


def prompt_port_rom_device(oem_label: str, oem_key: str, *, show_artifact_actions: bool = False) -> str:
    return prompt_simple_device(
        oem_label,
        load_port_rom_devices(oem_key),
        show_artifact_actions=show_artifact_actions,
    )


def prompt_port_rom_inputs(
    oem_label: str,
    oem_cfg: dict | None = None,
    default_base_rom: str = "",
) -> tuple[str, str, bool] | None:
    """Prompt for a verified donor OTA, the target base source, and SELinux boot mode."""
    presets = (oem_cfg or {}).get("donor_presets") or []
    android_ver = _port_android_version(oem_cfg)
    ver_tag = f" A{android_ver}" if android_ver else ""
    base_device = _port_base_device(oem_cfg)
    clear_screen()
    print_header(f"DONOR & BASE SETUP ({oem_label})")
    donor = ""
    if presets:
        print(f" {BOLD}Verified Snapdragon/ARM64{ver_tag} Donor Sources:{NC}")
        for idx, p in enumerate(presets, 1):
            rec = f" {GREEN}(Recommended){NC}" if idx == 1 else ""
            print(f"   {GREEN}{idx}){NC} {p['label']}{rec}")
        custom_num = len(presets) + 1
        print(f"   {GREEN}{custom_num}){NC} Custom OTA .zip URL or VM folder/file path")
        print(f"   {CYAN}0){NC} Back")
        d_choice = read_input(f" Select donor [0-{custom_num}, default: 1]: ").strip().lower() or "1"
        if d_choice == "0":
            return None
        if d_choice.isdigit() and 1 <= int(d_choice) <= len(presets):
            donor = f"preset:{int(d_choice)}"
        elif d_choice == str(custom_num):
            donor = read_input(f" Donor{ver_tag} OTA URL or VM path [q=quit, empty=cancel]: ").strip()
        else:
            print(f"{RED}Invalid donor selection.{NC}")
            return None
    else:
        print(f"   {DIM}Tip: Paste donor{ver_tag} OTA .zip URL or VM file path (e.g. {MOUNT_POINTS['port_rom']}/donors/donor.zip){NC}")
        donor = read_input(f" Donor{ver_tag} OTA URL or VM path [q=quit, empty=cancel]: ").strip()

    if not donor or donor.lower() in ("0", "b", "back"):
        return None

    while True:
        print(f"\n {BOLD}{base_device}{ver_tag} Base (kernel + dtbo + vendor + odm):{NC}")
        print(f"   {GREEN}1){NC} Auto-reuse or build from{ver_tag} tree ({default_base_rom})")
        print(f"   {GREEN}2){NC} Use custom{ver_tag} base .zip / folder path on VM")
        base_choice = read_input(" Select base option [1-2, default: 1]: ").strip().lower() or "1"
        if base_choice == "2":
            base_source = read_input(f" Enter {base_device}{ver_tag} base .zip or image folder path on VM: ").strip()
            if not base_source:
                return None
            break
        if base_choice == "1":
            base_source = default_base_rom
            break
        print(f"{RED}Invalid base selection.{NC}")

    selinux_ans = read_input(" Patch boot.img SELinux permissive for initial bring-up? [Y/n, default: Y]: ").strip().lower()
    permissive = selinux_ans not in ("n", "no")
    return donor, base_source, permissive


def _run_port_rom_build(vm: dict, oem_key: str, oem_cfg: dict, device: str) -> None:
    dev_cfg = oem_cfg.get("devices", {}).get(device, {})
    inputs = prompt_port_rom_inputs(oem_cfg["name"], oem_cfg, dev_cfg["default_base_rom"])
    if inputs is None:
        return
    donor_input, base_source, permissive = inputs
    variant = prompt_build_variant(default=oem_cfg["default_variant"])
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    print(f"\n>>> Starting {oem_cfg['name']} Port Kitchen for {device}...", flush=True)
    version = _port_android_version(oem_cfg)
    if not version:
        raise ValueError(f"No Android version configured for Port ROM '{oem_key}'.")
    dispatch_build(
        vm,
        target_type="port_rom",
        name=oem_key,
        version=version,
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        donor_input=donor_input,
        base_source=base_source,
        permissive=permissive,
    )
    pause()


def submenu_port_rom_builds(vm: dict) -> None:
    oem_data = PORT_ROM_CONFIG
    entries = list(oem_data.items())
    default_ver = _port_android_version(next(iter(oem_data.values()), {}))
    ver_tag = f"ANDROID {default_ver} " if default_ver else ""
    base_device = _port_base_device(next(iter(oem_data.values()), {}))
    while True:
        clear_screen()
        print_header(f"{ver_tag}PORT ROMS KITCHEN ({MOUNT_POINTS['port_rom']})")
        print(f" Choose Target OEM ROM to Port onto {base_device} Base:\n")
        for idx, (_key, cfg) in enumerate(entries, 1):
            print(f"   {GREEN}{idx}){NC} {cfg['name']}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select OEM ROM [0-{len(entries)}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(entries):
            o_key, o_cfg = entries[int(choice) - 1]
            while True:
                device = prompt_port_rom_device(o_cfg["name"], o_key, show_artifact_actions=True)
                if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
                    from cli.ui.ops_menu import run_existing_artifact_action

                    action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
                    run_existing_artifact_action(
                        vm,
                        "port_rom",
                        action,
                        "Port ROM",
                        lambda: prompt_port_rom_device(o_cfg["name"], o_key),
                    )
                    continue
                if not device:
                    break
                _run_port_rom_build(vm, o_key, o_cfg, device)
                break
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def runner_spec(
    vm: dict,
    *,
    name: str,
    device: str,
    variant: str,
    donor_input: str = "",
    base_source: str = "auto",
    permissive: bool = True,
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, "port_rom")
    port_cfg = PORT_ROM_CONFIG.get(name.strip(), {})
    android_ver = _port_android_version(port_cfg)
    ver_tag = f" A{android_ver}" if android_ver else ""
    oem_display = get_display_name("port_rom", name.strip(), default=name.strip().upper())
    args = [
        "--port-rom", name, "--dev", device, "--variant", variant,
        "--base", base_source or "auto", "--donor", donor_input or "auto",
    ]
    if not permissive:
        args.append("--enforcing")
    return {
        "resolved": resolved,
        "branch": "port_rom",
        "target_label": f"{oem_display} Port",
        "build_label": f"PORT ROM{ver_tag}",
        "win_label": f"port-rom-{name}-{device}".lower(),
        "detail_label": f"{name.upper()} • {device.strip().upper()}",
        "target_id": f"port_rom:{name.lower()}:{android_ver}",
        "args": args,
    }


def run_cli(vm: dict, add_upload_args, dispatch_options, forced_oem: str = "") -> None:
    oem_data = PORT_ROM_CONFIG
    default_oem = next(iter(oem_data), "")
    all_oems = ", ".join(oem_data)
    def_devs = list((oem_data.get(default_oem) or {}).get("devices", {}).keys())
    default_dev = def_devs[0] if def_devs else ""

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh port-rom")
    parser.add_argument("--rom", "--oem", default=forced_oem or default_oem, help=f"Port ROM ({all_oems})")
    parser.add_argument("--dev", "--device", default=default_dev, help="Target device")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--donor", default="auto", help="Donor OTA preset/URL/path (default: auto)")
    parser.add_argument("--base", default="auto", help="Target base ROM key/zip/dir (default: auto)")
    parser.add_argument("--enforcing", action="store_true", help="Keep SELinux enforcing on boot.img (default: permissive bring-up)")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    try:
        o_key = resolve_entry(oem_data, str(args.rom), "Port ROM")
    except KeyError:
        sys.exit(f"Unknown Port ROM '{args.rom}'. Choose from: {all_oems}")
    cfg = oem_data[o_key]
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg["default_variant"]
    dispatch_build(
        vm=vm, target_type="port_rom", name=o_key, version=_port_android_version(cfg),
        device=args.dev, variant=variant, donor_input=args.donor,
        base_source=args.base, permissive=not args.enforcing, **dispatch_options(args),
    )

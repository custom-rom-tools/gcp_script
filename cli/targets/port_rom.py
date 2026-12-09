"""Android 16 Port ROM Kitchen target menus, donor prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import resolve_build_disk
from cli.infra.runner import check_build_slot, dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, DIM, GREEN, NC, RED,
    clear_screen, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, prompt_simple_device, read_input,
)
from shared.config import DEVICE_ORDER, get_display_name, load_config, resolve_entry


CLI_COMMANDS = ("port-rom", "port_rom", "oxygenos", "coloros", "realmeui", "hyperos", "oneui", "nothingos", "originos", "pixel", "helloui", "magicos")
FORCED_COMMANDS = CLI_COMMANDS[2:]

DOWNLOAD_SPECS = {
    "port_rom": {
        "label": "Port ROMs",
        "patterns": [
            "OxygenOS*.zip", "ColorOS*.zip", "RealmeUI*.zip", "HyperOS*.zip", "OneUI*.zip",
            "NothingOS*.zip", "OriginOS*.zip", "PixelUI*.zip", "HelloUI*.zip", "MagicOS*.zip",
            "*-Port-*.zip", "*.zip", "*sha256*", "*md5*",
        ],
        "roots": "/mnt/port_rom /mnt/rom /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*' -not -path '*/donor_raw/*' -not -path '*/stage/*' -not -path '*/base_*/*' -not -path '*/ota_stage/*'",
    }
}


def load_port_rom_devices(oem_key: str) -> dict:
    return load_config("port_rom").get(oem_key, {}).get("devices", {})


def prompt_port_rom_device(oem_label: str, oem_key: str) -> str:
    return prompt_simple_device(oem_label, load_port_rom_devices(oem_key))


def prompt_port_rom_inputs(
    oem_label: str,
    oem_cfg: dict | None = None,
    default_base_rom: str = "evolution",
) -> tuple[str, str, bool] | None:
    """Prompt for verified donor A16 preset/URL, RMX2170 A16 base source, and SELinux boot mode."""
    presets = (oem_cfg or {}).get("donor_presets") or []
    clear_screen()
    print_header(f"DONOR & BASE SETUP ({oem_label})")
    donor = ""
    if presets:
        print(f" {BOLD}Verified Snapdragon/ARM64 A16 Donor Sources:{NC}")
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
            donor = read_input(" Donor A16 OTA URL or VM path [q=quit, empty=cancel]: ").strip()
        else:
            print(f"{RED}Invalid donor selection.{NC}")
            return None
    else:
        print(f"   {DIM}Tip: Paste donor A16 OTA .zip URL or VM file path (e.g. /mnt/port_rom/donors/donor.zip){NC}")
        donor = read_input(" Donor A16 OTA URL or VM path [q=quit, empty=cancel]: ").strip()

    if not donor or donor.lower() in ("0", "b", "back"):
        return None

    while True:
        print(f"\n {BOLD}RMX2170 A16 Base (kernel + dtbo + vendor + odm):{NC}")
        print(f"   {GREEN}1){NC} Auto-reuse or build from A16 tree ({default_base_rom})")
        print(f"   {GREEN}2){NC} Use custom A16 base .zip / folder path on VM")
        base_choice = read_input(" Select base option [1-2, default: 1]: ").strip().lower() or "1"
        if base_choice == "2":
            base_source = read_input(" Enter RMX2170 A16 base .zip or image folder path on VM: ").strip()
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
    clear_screen()
    if not check_build_slot(vm):
        pause()
        return
    dev_cfg = oem_cfg.get("devices", {}).get(device, {})
    inputs = prompt_port_rom_inputs(oem_cfg["name"], oem_cfg, dev_cfg.get("default_base_rom", "evolution"))
    if inputs is None:
        return
    donor_input, base_source, permissive = inputs
    variant = prompt_build_variant(default=oem_cfg.get("default_variant", "userdebug"))
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    print(f"\n>>> Starting {oem_cfg['name']} Port Kitchen for {device} on /mnt/port_rom...", flush=True)
    dispatch_build(
        vm,
        target_type="port_rom",
        name=oem_key,
        version="16",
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
    oem_data = load_config("port_rom")
    entries = list(oem_data.items())
    while True:
        clear_screen()
        print_header("ANDROID 16 PORT ROMS KITCHEN (/mnt/port_rom)")
        print(" Choose Target OEM ROM to Port onto RMX2170 A16 Base:\n")
        for idx, (_key, cfg) in enumerate(entries, 1):
            print(f"   {GREEN}{idx}){NC} {cfg['name']}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select OEM ROM [0-{len(entries)}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(entries):
            o_key, o_cfg = entries[int(choice) - 1]
            dev = prompt_port_rom_device(o_cfg["name"], o_key)
            if dev:
                _run_port_rom_build(vm, o_key, o_cfg, dev)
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
        "build_label": "PORT ROM A16",
        "win_label": f"port-rom-{name}-{device}".lower(),
        "detail_label": f"{name.upper()} • {device.strip().upper()}",
        "target_id": f"port_rom:{name.lower()}:16",
        "args": args,
    }


def run_cli(vm: dict, add_upload_args, dispatch_options, forced_oem: str = "") -> None:
    oem_data = load_config("port_rom")
    default_oem = next(iter(oem_data), "oxygenos")
    all_oems = ", ".join(oem_data)

    default_dev = DEVICE_ORDER[0] if DEVICE_ORDER else "RMX2170"

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh port-rom")
    parser.add_argument("--rom", "--oem", default=forced_oem or default_oem, help=f"Port ROM ({all_oems})")
    parser.add_argument("--dev", "--device", default=default_dev, help=f"Target device ({default_dev})")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--donor", default="auto", help="Donor A16 preset/URL/path (default: auto)")
    parser.add_argument("--base", default="auto", help="RMX2170 A16 base ROM key/zip/dir (default: auto)")
    parser.add_argument("--enforcing", action="store_true", help="Keep SELinux enforcing on boot.img (default: permissive bring-up)")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    try:
        o_key = resolve_entry(oem_data, str(args.rom), "Port ROM")
    except KeyError:
        sys.exit(f"Unknown Port ROM '{args.rom}'. Choose from: {all_oems}")
    cfg = oem_data[o_key]
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg.get("default_variant", "userdebug")
    dispatch_build(
        vm=vm, target_type="port_rom", name=o_key, version="16",
        device=args.dev, variant=variant, donor_input=args.donor,
        base_source=args.base, permissive=not args.enforcing, **dispatch_options(args),
    )

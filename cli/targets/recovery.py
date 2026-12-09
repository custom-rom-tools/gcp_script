"""OrangeFox / TWRP Recovery target menus, prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import resolve_build_disk
from cli.infra.runner import check_build_slot, dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, MAGENTA, NC, RED, YELLOW,
    clear_screen, device_label, ordered_device_items, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, read_input,
)
from shared.config import get_display_name, load_config, resolve_entry


CLI_COMMANDS = ("recovery", "build-recovery")

DOWNLOAD_SPECS = {
    "recovery": {
        "label": "Recovery Builds",
        "patterns": [
            "OrangeFox*.zip", "OrangeFox*.img", "TWRP*.zip", "TWRP*.img",
            "recovery*.img", "*.img", "*sha256*", "*md5*",
        ],
        "roots": "/mnt/recovery /mnt/rom /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "",
    }
}


def load_recovery_devices(recovery_key: str) -> dict:
    return load_config("recovery").get(recovery_key, {}).get("devices", {})


def prompt_recovery_device(recovery_label: str, recovery_key: str) -> str:
    entries = ordered_device_items(load_recovery_devices(recovery_key))
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT TARGET DEVICE ({recovery_label})'.center(65)}{NC}")
        print_divider()

        index: dict[str, str] = {}
        num = 1
        for code, info in entries:
            suffix = f"   {YELLOW}[Recommended - Unified sm7125 tree]{NC}" if code == "sm7125" else ""
            print(f"   {GREEN}{num}){NC} {device_label(code, info)}{suffix}")
            index[str(num)] = code
            num += 1

        print(f"   {GREEN}{num}){NC} {YELLOW}All Specific Variants sequentially{NC}")
        index[str(num)] = "all"
        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        def_dev = entries[0][0] if entries else "sm7125"
        choice = read_input(f" Select device [0-{num}, q, default: 1 ({def_dev})]: ").strip().lower() or "1"
        if choice == "0":
            return ""
        if choice in index:
            return index[choice]
        print(f"{RED}Invalid device choice.{NC}")
        pause()


def _run_recovery_build(vm: dict, name: str, label: str, device: str) -> None:
    clear_screen()
    if not check_build_slot(vm):
        pause()
        return
    variant = prompt_build_variant(default="eng")
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    print(f"\n>>> Starting {label} build on VM...", flush=True)
    dispatch_build(
        vm,
        target_type="recovery",
        name=name,
        version="recovery",
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
    )
    pause()


def submenu_recovery_builds(vm: dict) -> None:
    rec_cfg = load_config("recovery")
    ofrp_name = rec_cfg.get("ofrp", {}).get("name", "OrangeFox")
    twrp_name = rec_cfg.get("twrp", {}).get("name", "TWRP")

    while True:
        clear_screen()
        print_header("RECOVERY BUILDS MENU (sm7125)")
        print(" Choose Recovery Project:\n")
        print(f"   {GREEN}1){NC} {ofrp_name} Recovery")
        print(f"   {GREEN}2){NC} {twrp_name} Recovery")
        print(f"   {MAGENTA}3){NC} Batch Sequential ({ofrp_name} + {twrp_name})")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select option [0-3, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice == "1":
            dev = prompt_recovery_device(ofrp_name, "ofrp")
            if dev:
                _run_recovery_build(vm, "ofrp", f"{ofrp_name} ({dev})", dev)
        elif choice == "2":
            dev = prompt_recovery_device(twrp_name, "twrp")
            if dev:
                _run_recovery_build(vm, "twrp", f"{twrp_name} ({dev})", dev)
        elif choice == "3":
            if check_build_slot(vm):
                dev = prompt_recovery_device("OrangeFox + TWRP Batch", "ofrp")
                if dev:
                    _run_recovery_build(vm, "all", f"OrangeFox + TWRP Batch ({dev})", dev)
            else:
                pause()
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def runner_spec(
    vm: dict,
    *,
    name: str,
    device: str,
    variant: str,
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, "recovery")
    rom_display = "All Recoveries" if name.strip().lower() == "all" else get_display_name("recovery", name.strip(), default=name.strip().upper())
    return {
        "resolved": resolved,
        "branch": "recovery",
        "target_label": f"{rom_display} Recovery",
        "build_label": "RECOVERY",
        "win_label": f"{name}_{device}".lower(),
        "detail_label": f"{name.upper()} • {device.strip().upper()}",
        "target_id": f"recovery:{name.lower()}:recovery",
        "args": ["--recovery", name, "--dev", device, "--variant", variant],
    }


def run_cli(vm: dict, add_upload_args, dispatch_options) -> None:
    recovery_data = load_config("recovery")
    default_flavor = next(iter(recovery_data), "ofrp")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh recovery")
    parser.add_argument("--flavor", "--recovery", default=default_flavor, help="Recovery flavor or all")
    parser.add_argument("--dev", "--device", default="sm7125", help="Device or all")
    parser.add_argument("--type", "--variant", default="", help="Variant: eng, userdebug, user")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    flavor = str(args.flavor).lower()
    if flavor != "all":
        try:
            flavor = resolve_entry(recovery_data, flavor, "recovery flavor")
        except KeyError:
            sys.exit(f"Unknown recovery '{args.flavor}'. Choose from: {', '.join(recovery_data)}, all")
    cfg = recovery_data.get(flavor, recovery_data.get(default_flavor, {}))
    if not cfg:
        sys.exit("No recovery configuration found.")
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg.get("default_variant", "eng")

    dispatch_build(
        vm=vm, target_type="recovery", name=flavor, device=args.dev,
        variant=variant, **dispatch_options(args),
    )

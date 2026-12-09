"""Linux OS (Ubuntu Touch / Sailfish OS) target menus, device prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import resolve_build_disk
from cli.infra.runner import check_build_slot, dispatch_build
from cli.ui.prompts import (
    CYAN, GREEN, MAGENTA, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, prompt_simple_device, read_input,
)
from shared.config import DEVICE_ORDER, get_display_name, load_config, resolve_entry

CLI_COMMANDS = ("linux", "build-linux", "ubuntu", "sailfish", "halium", "hybris")
FORCED_COMMANDS = ("ubuntu", "sailfish", "halium", "hybris")

DOWNLOAD_SPECS = {
    "linux": {
        "label": "Linux OS Builds",
        "patterns": [
            "UbuntuTouch*.zip", "SailfishOS*.zip", "*.zip",
            "halium-boot.img", "hybris-boot.img", "boot.img", "dtbo.img",
            "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
        ],
        "roots": "/mnt/linux /mnt/rom /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
    },
    "linux-ubuntu": {
        "label": "Ubuntu Touch Builds",
        "patterns": [
            "UbuntuTouch*.zip", "*halium*.zip", "halium-boot.img", "dtbo.img",
            "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
        ],
        "roots": "/mnt/linux /mnt/rom /tmp",
        "path_filter": "-path '*/ubuntu*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
    },
    "linux-sailfish": {
        "label": "Sailfish OS Builds",
        "patterns": [
            "SailfishOS*.zip", "*hybris*.zip", "hybris-boot.img", "boot.img", "dtbo.img",
            "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
        ],
        "roots": "/mnt/linux /mnt/rom /tmp",
        "path_filter": "-path '*/sailfish*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
    },
}


def load_linux_devices(linux_key: str) -> dict:
    return load_config("linux").get(linux_key, {}).get("devices", {})


def prompt_linux_device(linux_label: str, linux_key: str) -> str:
    return prompt_simple_device(linux_label, load_linux_devices(linux_key))


def _run_linux_build(vm: dict, linux_key: str, label: str, device: str) -> None:
    clear_screen()
    if not check_build_slot(vm):
        pause()
        return
    linux_data = load_config("linux")
    default_var = linux_data.get(linux_key, {}).get("default_variant", "userdebug")
    variant = prompt_build_variant(default=default_var)
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    print(f"\n>>> Starting {label} Linux OS build on /mnt/linux...", flush=True)
    dispatch_build(
        vm,
        target_type="linux",
        name=linux_key,
        version="",
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
    )
    pause()


def submenu_linux_builds(vm: dict) -> None:
    linux_data = load_config("linux")
    entries = list(linux_data.items())
    while True:
        clear_screen()
        print_header("LINUX OS BUILDS (Ubuntu Touch / Sailfish OS, /mnt/linux)")
        print(" Choose Linux OS Target:\n")
        for idx, (_key, cfg) in enumerate(entries, 1):
            branch = cfg.get("device_manifest_branch", "")
            print(f"   {GREEN}{idx}){NC} {cfg['name']}  {CYAN}[{branch}]{NC}")
        all_num = len(entries) + 1
        if len(entries) > 1:
            print(f"   {MAGENTA}{all_num}){NC} {YELLOW}Batch Sequential (Ubuntu Touch + Sailfish OS){NC}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        max_opt = all_num if len(entries) > 1 else len(entries)
        choice = read_input(f" Select option [0-{max_opt}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if len(entries) > 1 and choice == str(all_num):
            clear_screen()
            if check_build_slot(vm):
                first_key = entries[0][0]
                dev = prompt_linux_device("Ubuntu Touch + Sailfish OS", first_key)
                if dev:
                    _run_linux_build(vm, "all", f"All Linux OS ({dev})", dev)
            else:
                pause()
        elif choice.isdigit() and 1 <= int(choice) <= len(entries):
            l_key, l_cfg = entries[int(choice) - 1]
            dev = prompt_linux_device(l_cfg["name"], l_key)
            if dev:
                _run_linux_build(vm, l_key, f"{l_cfg['name']} ({dev})", dev)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def submenu_download_linux(vm: dict, download_fn) -> None:
    while True:
        clear_screen()
        print_header("DOWNLOAD LINUX OS BUILDS (/mnt/linux)")
        print(" Select Linux OS target to download:\n")
        print(f"   {GREEN}1){NC} Ubuntu Touch (Halium 11.0)")
        print(f"   {GREEN}2){NC} Sailfish OS (Hybris 18.1)")
        print(f"   {GREEN}3){NC} All Linux OS Builds")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select option [0-3, q, default: 3]: ").strip().lower() or "3"
        if choice == "0":
            return
        if choice == "1":
            download_fn(vm, "linux-ubuntu", "Ubuntu Touch builds")
            return
        if choice == "2":
            download_fn(vm, "linux-sailfish", "Sailfish OS builds")
            return
        if choice == "3":
            download_fn(vm, "linux", "Linux OS builds")
            return
        print(f"{RED}Invalid choice.{NC}")
        pause()


def runner_spec(
    vm: dict,
    *,
    name: str,
    version: str,
    device: str,
    variant: str,
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, "linux")
    linux_display = get_display_name("linux", name.strip(), default=name.strip().upper())
    return {
        "resolved": resolved,
        "branch": "linux",
        "target_label": linux_display,
        "build_label": "LINUX OS",
        "win_label": f"linux-{name}-{device}".lower(),
        "detail_label": f"{name.upper()} • {device.strip().upper()}",
        "target_id": f"linux:{name.lower()}:{version or name.lower()}",
        "args": ["--linux", name, "--dev", device, "--variant", variant],
    }


def run_cli(vm: dict, add_upload_args, dispatch_options, forced_target: str = "") -> None:
    linux_data = load_config("linux")
    default_linux = next(iter(linux_data), "ubuntu")
    default_dev = DEVICE_ORDER[0] if DEVICE_ORDER else "RMX2170"

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh linux")
    parser.add_argument("--linux", "--os", dest="linux", default=forced_target or default_linux, help="Linux OS target: ubuntu, sailfish, all")
    parser.add_argument("--dev", "--device", default=default_dev, help=f"Target device ({default_dev})")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    l_key = str(args.linux).lower()
    if l_key != "all" and "," not in l_key:
        try:
            l_key = resolve_entry(linux_data, l_key, "Linux OS")
        except KeyError:
            sys.exit(f"Unknown Linux OS '{args.linux}'. Choose from: {', '.join(linux_data)}, all")

    cfg = linux_data.get(l_key, linux_data.get(default_linux, {}))
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg.get("default_variant", "userdebug")
    dispatch_build(
        vm=vm, target_type="linux", name=l_key, version="",
        device=args.dev, variant=variant, **dispatch_options(args),
    )

"""Linux OS target menus, device prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import MOUNT_POINTS, resolve_build_disk
from cli.infra.runner import dispatch_build
from cli.ui.prompts import (
    CYAN, DEVICE_ACTION_DOWNLOAD, DEVICE_ACTION_REUPLOAD, GREEN, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, prompt_simple_device, read_input,
)
from shared.config import get_display_name, load_config, resolve_entry

LINUX_CONFIG = load_config("linux")
LINUX_COMMANDS = tuple(
    dict.fromkeys(
        name
        for key, cfg in LINUX_CONFIG.items()
        for name in (key, *(cfg.get("aliases") or []))
    )
)
CLI_COMMANDS = ("linux", "build-linux", *LINUX_COMMANDS)
FORCED_COMMANDS = LINUX_COMMANDS

def _linux_archive_pattern(target: str | None = None) -> str:
    linux_configs = LINUX_CONFIG
    configs = [linux_configs[target]] if target else linux_configs.values()
    prefixes = [cfg["archive_prefix"] for cfg in configs if cfg.get("archive_prefix")]
    return " ".join(f"{prefix}*.zip" for prefix in prefixes) or "*.zip"


def _linux_download_specs() -> dict[str, dict]:
    shared_patterns = [
        *_linux_archive_pattern().split(),
        "*.zip",
        *(f"{cfg['os_type']}-boot.img" for cfg in LINUX_CONFIG.values()),
        "boot.img", "dtbo.img", "system.img", "vendor.img", "odm.img",
        "*sha256*", "*md5*",
    ]
    specs = {
        "linux": {
            "label": "Linux OS Builds",
            "patterns": shared_patterns,
            "roots": f"{MOUNT_POINTS['linux']} {MOUNT_POINTS['rom']} /tmp",
            "path_filter": "-path '*/out/target/product/*'",
            "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
        }
    }
    for key, cfg in LINUX_CONFIG.items():
        os_type = cfg["os_type"]
        specs[f"linux-{key}"] = {
            "label": f"{cfg['name']} Builds",
            "patterns": [
                *_linux_archive_pattern(key).split(),
                f"*{os_type}*.zip", f"{os_type}-boot.img", "boot.img", "dtbo.img",
                "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
            ],
            "roots": f"{MOUNT_POINTS['linux']} {MOUNT_POINTS['rom']} /tmp",
            "path_filter": f"-path '*/{key}*'",
            "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
        }
    return specs


DOWNLOAD_SPECS = _linux_download_specs()


def load_linux_devices(linux_key: str) -> dict:
    return LINUX_CONFIG.get(linux_key, {}).get("devices", {})


def prompt_linux_device(
    linux_label: str,
    linux_key: str,
    *,
    show_artifact_actions: bool = False,
) -> str:
    return prompt_simple_device(
        linux_label,
        load_linux_devices(linux_key),
        show_artifact_actions=show_artifact_actions,
    )


def _run_linux_build(vm: dict, linux_key: str, label: str, device: str) -> None:
    linux_data = LINUX_CONFIG
    linux_cfg = linux_data.get(linux_key) or next(iter(linux_data.values()), {})
    if not linux_cfg:
        raise ValueError("No Linux OS configurations found.")
    default_var = linux_cfg["default_variant"]
    mount = linux_cfg["disk_mount"]
    variant = prompt_build_variant(default=default_var)
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    print(f"\n>>> Starting {label} Linux OS build on {mount}...", flush=True)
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
    linux_data = LINUX_CONFIG
    entries = list(linux_data.items())
    mount = entries[0][1].get("disk_mount") if entries else ""
    mount_tag = f", {mount}" if mount else ""
    names = " + ".join(str(cfg.get("name", key)) for key, cfg in entries)
    while True:
        clear_screen()
        print_header(f"LINUX OS BUILDS ({names}{mount_tag})")
        print(" Choose Linux OS Target:\n")
        for idx, (_key, cfg) in enumerate(entries, 1):
            branch = cfg.get("device_manifest_branch", "")
            print(f"   {GREEN}{idx}){NC} {cfg['name']}  {CYAN}[{branch}]{NC}")
        all_num = len(entries) + 1
        if len(entries) > 1:
            print(f"   {GREEN}{all_num}){NC} {YELLOW}Batch Sequential ({names}){NC}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        max_opt = all_num if len(entries) > 1 else len(entries)
        choice = read_input(f" Select option [0-{max_opt}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if len(entries) > 1 and choice == str(all_num):
            first_key = entries[0][0]
            while True:
                device = prompt_linux_device(names, first_key, show_artifact_actions=True)
                if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
                    from cli.ui.ops_menu import run_existing_artifact_action

                    action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
                    run_existing_artifact_action(
                        vm,
                        "linux",
                        action,
                        "Linux OS",
                        lambda: prompt_linux_device(names, first_key),
                    )
                    continue
                if not device:
                    break
                _run_linux_build(vm, "all", f"All Linux OS ({device})", device)
                break
        elif choice.isdigit() and 1 <= int(choice) <= len(entries):
            l_key, l_cfg = entries[int(choice) - 1]
            while True:
                device = prompt_linux_device(l_cfg["name"], l_key, show_artifact_actions=True)
                if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
                    from cli.ui.ops_menu import run_existing_artifact_action

                    action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
                    run_existing_artifact_action(
                        vm,
                        f"linux-{l_key}",
                        action,
                        "Linux OS",
                        lambda: prompt_linux_device(l_cfg["name"], l_key),
                    )
                    continue
                if not device:
                    break
                _run_linux_build(vm, l_key, f"{l_cfg['name']} ({device})", device)
                break
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def submenu_download_linux(vm: dict, download_fn) -> None:
    linux_data = LINUX_CONFIG
    entries = list(linux_data.items())
    while True:
        clear_screen()
        mount = entries[0][1].get("disk_mount") if entries else ""
        print_header(f"DOWNLOAD LINUX OS BUILDS ({mount})" if mount else "DOWNLOAD LINUX OS BUILDS")
        print(" Select Linux OS target to download:\n")
        for idx, (_key, cfg) in enumerate(entries, 1):
            print(f"   {GREEN}{idx}){NC} {cfg['name']}")
        all_num = len(entries) + 1
        print(f"   {GREEN}{all_num}){NC} All Linux OS Builds")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select option [0-{all_num}, q, default: {all_num}]: ").strip().lower() or str(all_num)
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(entries):
            key, cfg = entries[int(choice) - 1]
            spec_key = f"linux-{key}" if f"linux-{key}" in DOWNLOAD_SPECS else "linux"
            download_fn(vm, spec_key, cfg.get("name", key))
            return
        if choice == str(all_num):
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
    linux_data = LINUX_CONFIG
    default_linux = next(iter(linux_data), "")
    def_devs = list((linux_data.get(default_linux) or {}).get("devices", {}).keys())
    default_dev = def_devs[0] if def_devs else ""

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh linux")
    parser.add_argument("--linux", "--os", dest="linux", default=forced_target or default_linux, help=f"Linux OS target: {', '.join(linux_data)}, all")
    parser.add_argument("--dev", "--device", default=default_dev, help="Target device")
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
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg["default_variant"]
    dispatch_build(
        vm=vm, target_type="linux", name=l_key, version="",
        device=args.dev, variant=variant, **dispatch_options(args),
    )

"""Recovery target menus, prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import MOUNT_POINTS, resolve_build_disk
from cli.infra.runner import dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, DEVICE_ACTION_DOWNLOAD, DEVICE_ACTION_REUPLOAD, GREEN, NC, RED, YELLOW,
    clear_screen, device_label, ordered_device_items, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, read_input,
)
from shared.config import get_display_name, load_config, resolve_entry


CLI_COMMANDS = ("recovery", "build-recovery")

def _recovery_artifact_patterns() -> list[str]:
    prefixes = {
        str(cfg["archive_prefix"]).strip()
        for cfg in load_config("recovery").values()
        if cfg.get("archive_prefix")
    }
    return [
        *(f"{prefix}*.zip" for prefix in sorted(prefixes)),
        *(f"{prefix}*.img" for prefix in sorted(prefixes)),
        "recovery*.img", "*.img", "*sha256*", "*md5*",
    ]


DOWNLOAD_SPECS = {
    "recovery": {
        "label": "Recovery Builds",
        "patterns": _recovery_artifact_patterns(),
        "roots": f"{MOUNT_POINTS['recovery']} {MOUNT_POINTS['rom']} /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "",
    }
}


def load_recovery_devices(recovery_key: str) -> dict:
    return load_config("recovery").get(recovery_key, {}).get("devices", {})


def prompt_recovery_device(
    recovery_label: str,
    recovery_key: str,
    *,
    show_artifact_actions: bool = False,
) -> str:
    entries = ordered_device_items(load_recovery_devices(recovery_key))
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT TARGET DEVICE ({recovery_label})'.center(65)}{NC}")
        print_divider()

        index: dict[str, str] = {}
        num = 1
        for code, info in entries:
            print(f"   {GREEN}{num}){NC} {device_label(code, info)}")
            index[str(num)] = code
            num += 1

        print(f"   {GREEN}{num}){NC} {YELLOW}All Devices sequentially{NC}")
        index[str(num)] = "all"
        num += 1
        if show_artifact_actions:
            print()
            print(f"   {GREEN}{num}){NC} {BOLD}Re-upload existing artifact (skip build){NC}")
            index[str(num)] = DEVICE_ACTION_REUPLOAD
            num += 1
            print(f"   {GREEN}{num}){NC} {BOLD}Download existing artifact to Mac{NC}")
            index[str(num)] = DEVICE_ACTION_DOWNLOAD
        max_choice = max((int(option) for option in index), default=0)
        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        def_dev = entries[0][0] if entries else ""
        choice = read_input(f" Select device [0-{max_choice}, q, default: 1 ({def_dev})]: ").strip().lower() or "1"
        if choice == "0":
            return ""
        if choice in index:
            return index[choice]
        print(f"{RED}Invalid device choice.{NC}")
        pause()


def _run_recovery_build(vm: dict, name: str, label: str, device: str) -> None:
    recovery_data = load_config("recovery")
    recovery_cfg = recovery_data.get(name) or next(iter(recovery_data.values()), {})
    variant = prompt_build_variant(default=recovery_cfg["default_variant"])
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
    recoveries = list(rec_cfg.items())
    if not recoveries:
        raise ValueError("No recovery configurations found.")

    while True:
        clear_screen()
        print_header("RECOVERY BUILDS MENU")
        print(" Choose Recovery Project:\n")
        for number, (recovery_key, config) in enumerate(recoveries, start=1):
            print(f"   {GREEN}{number}){NC} {config['name']}")
        batch_number = len(recoveries) + 1
        recovery_names = " + ".join(config["name"] for _, config in recoveries)
        print(f"   {GREEN}{batch_number}){NC} Batch Sequential ({recovery_names})")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select option [0-{batch_number}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(recoveries):
            recovery_key, config = recoveries[int(choice) - 1]
            recovery_name = config["name"]
            while True:
                device = prompt_recovery_device(recovery_name, recovery_key, show_artifact_actions=True)
                if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
                    from cli.ui.ops_menu import run_existing_artifact_action

                    action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
                    run_existing_artifact_action(
                        vm,
                        "recovery",
                        action,
                        "Recovery",
                        lambda: prompt_recovery_device(recovery_name, recovery_key),
                    )
                    continue
                if not device:
                    break
                _run_recovery_build(vm, recovery_key, f"{recovery_name} ({device})", device)
                break
        elif choice == str(batch_number):
            first_key = recoveries[0][0]
            while True:
                device = prompt_recovery_device(
                    f"{recovery_names} Batch", first_key, show_artifact_actions=True,
                )
                if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
                    from cli.ui.ops_menu import run_existing_artifact_action

                    action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
                    run_existing_artifact_action(
                        vm,
                        "recovery",
                        action,
                        "Recovery",
                        lambda: prompt_recovery_device(f"{recovery_names} Batch", first_key),
                    )
                    continue
                if not device:
                    break
                _run_recovery_build(vm, "all", f"{recovery_names} Batch ({device})", device)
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
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, "recovery")
    recovery_data = load_config("recovery")
    rom_display = (
        " + ".join(cfg["name"] for cfg in recovery_data.values())
        if name.strip().lower() == "all"
        else get_display_name("recovery", name.strip(), default=name.strip().upper())
    )
    return {
        "resolved": resolved,
        "branch": "recovery",
        "target_label": rom_display,
        "build_label": "RECOVERY",
        "win_label": f"{name}_{device}".lower(),
        "detail_label": f"{name.upper()} • {device.strip().upper()}",
        "target_id": f"recovery:{name.lower()}:recovery",
        "args": ["--recovery", name, "--dev", device, "--variant", variant],
    }


def run_cli(vm: dict, add_upload_args, dispatch_options) -> None:
    recovery_data = load_config("recovery")
    default_flavor = next(iter(recovery_data), "")
    def_devs = list((recovery_data.get(default_flavor) or {}).get("devices", {}).keys())
    default_dev = def_devs[0] if def_devs else ""

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh recovery")
    parser.add_argument("--flavor", "--recovery", default=default_flavor, help="Recovery flavor or all")
    parser.add_argument("--dev", "--device", default=default_dev, help="Device or all")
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
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or cfg["default_variant"]

    dispatch_build(
        vm=vm, target_type="recovery", name=flavor, device=args.dev,
        variant=variant, **dispatch_options(args),
    )

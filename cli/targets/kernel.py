"""Standalone AnyKernel3 kernel target menus, prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import DISK_PRESETS, MOUNT_POINTS, resolve_build_disk
from cli.infra.runner import dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, DEVICE_ACTION_DOWNLOAD, DEVICE_ACTION_REUPLOAD, GREEN, NC, RED, YELLOW,
    clear_screen, device_label, ordered_device_items, pause, print_divider, print_header,
    prompt_build_options, read_input,
)
from shared.config import (
    get_display_name, kernel_legacy_zip_prefixes, load_config, load_kernel_config,
    resolve_device, resolve_entry, resolve_kernel_flavors,
)


CLI_COMMANDS = ("kernel", "build-kernel")


def _kernel_artifact_patterns() -> list[str]:
    prefixes: set[str] = set()
    for kernel_cfg in load_config("kernel").values():
        base = str(kernel_cfg.get("zip_prefix", "")).strip()
        if base:
            prefixes.add(base)
        for version_cfg in (kernel_cfg.get("versions") or {}).values():
            for flavor in (version_cfg.get("flavors") or {}).values():
                legacy = str(flavor.get("zip_prefix", "")).strip()
                if legacy:
                    prefixes.add(legacy)
                base = str(kernel_cfg.get("zip_prefix", "")).strip()
                flavor_tag = str(flavor.get("zip_flavor", "")).strip()
                prefixes.update(kernel_legacy_zip_prefixes(base, flavor_tag))
    zips = [f"{prefix}*.zip" for prefix in sorted(prefixes)] or ["*.zip"]
    return [*zips, "boot.img", "dtbo.img", "*sha256*", "*md5*"]


DOWNLOAD_SPECS = {
    "kernel": {
        "label": "Kernel Builds",
        "patterns": _kernel_artifact_patterns(),
        "roots": f"{MOUNT_POINTS['kernel']} {MOUNT_POINTS['rom']} /tmp",
        "path_filter": "",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*' -not -path '*/toolchains/*'",
    }
}


def load_kernel_devices(kernel_key: str, version: str) -> dict:
    kernel_cfg = load_config("kernel").get(kernel_key, {})
    versions = kernel_cfg.get("versions", {})
    ver_cfg = versions.get(str(version), {})
    return ver_cfg.get("devices", kernel_cfg.get("devices", {}))


def load_kernel_flavors(kernel_key: str, version: str) -> dict:
    versions = load_config("kernel").get(kernel_key, {}).get("versions", {})
    ver_cfg = versions.get(str(version), {})
    return ver_cfg.get("flavors", {})


def _default_kernel_key() -> str:
    return next(iter(load_kernel_config()), "")


def prompt_kernel_flavor(version: str, kernel_key: str = "") -> str:
    kernel_key = kernel_key or _default_kernel_key()
    kernel_cfg = load_config("kernel").get(kernel_key, {})
    flavors = load_kernel_flavors(kernel_key, version)
    if not flavors:
        raise KeyError(f"No kernel flavors configured for Android {version}.")
    items = list(flavors.items())
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT KERNEL BRANCH / FLAVOR (Android {version})'.center(65)}{NC}")
        print_divider()

        index: dict[str, str] = {}
        for num, (f_key, f_cfg) in enumerate(items, 1):
            branch = f_cfg.get("kernel_branch", "")
            print(f"   {GREEN}{num}){NC} {BOLD}{f_cfg.get('name', f_key)}{NC}  {CYAN}[{branch}]{NC}")
            index[str(num)] = f_key

        default_num = "1"
        if len(items) > 1:
            num = len(items) + 1
            custom = kernel_cfg.get("custom_flavors") or []
            if custom and set(custom) < set(flavors):
                names = " + ".join(flavors[key].get("name", key) for key in custom)
                print(f"   {GREEN}{num}){NC} {YELLOW}Custom flavors ({names}){NC}")
                index[str(num)] = "custom"
                num += 1
            print(f"   {GREEN}{num}){NC} {YELLOW}All flavors (including stock){NC}")
            index[str(num)] = "all"
            default = kernel_cfg.get("default_flavor", "all")
            default_num = next((n for n, key in index.items() if key == default), str(num))

        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")
        choice = read_input(f" Select flavor [0-{len(index)}, q, default: {default_num}]: ").strip().lower() or default_num
        if choice == "0":
            return ""
        if choice in index:
            return index[choice]
        print(f"{RED}Invalid flavor choice.{NC}")
        pause()


def prompt_kernel_device(
    version: str,
    kernel_key: str = "",
    *,
    show_artifact_actions: bool = False,
) -> str:
    kernel_key = kernel_key or _default_kernel_key()
    entries = ordered_device_items(load_kernel_devices(kernel_key, version))
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT KERNEL TARGET (Android {version})'.center(65)}{NC}")
        print_divider()

        index: dict[str, str] = {}
        for idx, (code, info) in enumerate(entries, 1):
            label = device_label(code, info)
            print(f"   {GREEN}{idx}){NC} {label}")
            index[str(idx)] = code

        if show_artifact_actions:
            print()
            next_number = len(entries) + 1
            print(f"   {GREEN}{next_number}){NC} {BOLD}Re-upload existing artifact (skip build){NC}")
            index[str(next_number)] = DEVICE_ACTION_REUPLOAD
            next_number += 1
            print(f"   {GREEN}{next_number}){NC} {BOLD}Download existing artifact to Mac{NC}")
            index[str(next_number)] = DEVICE_ACTION_DOWNLOAD

        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        def_kern = entries[0][0] if entries else ""
        max_choice = len(entries) + (2 if show_artifact_actions else 0)
        choice = read_input(f" Select target [0-{max_choice}, q, default: 1 ({def_kern})]: ").strip().lower() or "1"
        if choice == "0":
            return ""
        if choice in index:
            return index[choice]
        print(f"{RED}Invalid target choice.{NC}")
        pause()


def submenu_kernel_target_build(vm: dict, version: str = "") -> None:
    kdata = load_kernel_config()
    kernel_key = next(iter(kdata), "")
    kernel_cfg = kdata.get(kernel_key, {})
    version = version or next(iter(kernel_cfg.get("versions", {})), "")
    name = kernel_cfg.get("name", kernel_key or "Kernel")
    flavor = prompt_kernel_flavor(version, kernel_key=kernel_key)
    if not flavor:
        return
    while True:
        device = prompt_kernel_device(version, kernel_key=kernel_key, show_artifact_actions=True)
        if device in (DEVICE_ACTION_REUPLOAD, DEVICE_ACTION_DOWNLOAD):
            from cli.ui.ops_menu import run_existing_artifact_action

            action = "reupload" if device == DEVICE_ACTION_REUPLOAD else "download"
            run_existing_artifact_action(
                vm,
                "kernel",
                action,
                "Kernel",
                lambda: prompt_kernel_device(version, kernel_key=kernel_key),
            )
            continue
        if not device:
            return
        break
    opts = prompt_build_options()
    if opts is None:
        return

    mount = kernel_cfg["disk_mount"]
    print(f"\n>>> Starting standalone {name} A{version} ({flavor}) AnyKernel3 build on {mount}...", flush=True)
    dispatch_build(
        vm,
        target_type="kernel",
        name=kernel_key,
        version=version,
        device=device,
        variant=kernel_cfg["default_variant"],
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        kernel_flavor=flavor,
    )
    pause()


def submenu_kernel_builds(vm: dict) -> None:
    kdata = load_kernel_config()
    kernel_key = next(iter(kdata), "")
    kernel_cfg = kdata.get(kernel_key, {})
    kernel_name = kernel_cfg.get("name", kernel_key or "Kernel")
    versions = list(kernel_cfg.get("versions", {}))
    while True:
        clear_screen()
        print_header(f"STANDALONE KERNEL BUILDS MENU (AnyKernel3 / {MOUNT_POINTS['kernel']})")
        print(f" Builds flashable AnyKernel3 .zip using dedicated {DISK_PRESETS['kernel']['name']} at {MOUNT_POINTS['kernel']}:\n")
        for idx, ver in enumerate(versions, 1):
            print(f"   {GREEN}{idx}){NC} Android {ver} Kernel ({kernel_name} AnyKernel3)")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()
        choice = read_input(f" Select option [0-{len(versions)}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(versions):
            submenu_kernel_target_build(vm, version=versions[int(choice) - 1])
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def runner_spec(
    vm: dict,
    *,
    name: str,
    version: str,
    device: str,
    variant: str,
    kernel_flavor: str = "",
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, "kernel")
    rom_display = get_display_name("kernel", name.strip(), default=name.strip().upper())
    flavor_tag = (kernel_flavor or "custom").lower()
    args = ["--kernel", name, "--ver", str(version), "--dev", device, "--variant", variant]
    if kernel_flavor:
        args.extend(["--kernel-flavor", kernel_flavor])
    return {
        "resolved": resolved,
        "branch": "kernel",
        "target_label": f"{rom_display} A{version} Kernel ({flavor_tag})",
        "build_label": f"KERNEL A{version}",
        "win_label": f"kernel-{name}-{version}-{flavor_tag}".lower(),
        "detail_label": f"{flavor_tag.upper()} • {device.strip().upper()}",
        "target_id": f"kernel:{name.lower()}:{version}",
        "args": args,
    }


def run_cli(vm: dict, add_upload_args, dispatch_options) -> None:
    kernel_data = load_config("kernel")
    default_kernel = next(iter(kernel_data), "")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh kernel")
    parser.add_argument("--kernel", default=default_kernel, help="Kernel key from configs/kernel.json")
    parser.add_argument("--ver", "--version", default=None, help="Android version")
    parser.add_argument("--dev", "--device", default=None, help="Device tag from configs/kernel.json")
    parser.add_argument("--flavor", "--kernel-flavor", default=None, help="Kernel flavor(s), custom, or all")
    parser.add_argument("--type", "--variant", default="", help="Build label (unused for standalone kernel)")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    try:
        kernel_key = resolve_entry(kernel_data, str(args.kernel), "kernel")
        kernel_cfg = kernel_data[kernel_key]
        versions = kernel_cfg["versions"]
        version = args.ver or next(iter(versions), "")
        if version not in versions:
            parser.error(f"Unknown kernel version '{version}'. Choose from: {', '.join(versions)}")
        devices = load_kernel_devices(kernel_key, version)
        device = args.dev or next(iter(devices), "all")
        if device.lower() != "all":
            device = resolve_device(devices, device)
        flavor = args.flavor or kernel_cfg.get("default_flavor") or "custom"
        # Validate against the selected version before starting a VM.
        resolve_kernel_flavors(versions[version], kernel_cfg, flavor)
    except KeyError as error:
        parser.error(error.args[0])
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or kernel_cfg["default_variant"]

    dispatch_build(
        vm=vm, target_type="kernel", name=kernel_key, version=version,
        device=device, variant=variant, kernel_flavor=flavor, **dispatch_options(args),
    )

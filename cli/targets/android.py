"""Android ROM (A16 / A17) target menus, device prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import sys

from cli.infra.disk import resolve_build_disk
from cli.infra.runner import check_build_slot, dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, MAGENTA, NC, RED, YELLOW,
    clear_screen, ordered_device_items, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant, read_input, device_label,
)
from shared.config import build_alias_map, get_display_name, load_config, load_rom_options, resolve_entry


CLI_COMMANDS = ("build", "build-rom")

DOWNLOAD_SPECS = {
    "rom": {
        "label": "ROM ZIPs",
        "patterns": ["*.zip", "*sha256*", "*md5*", "*json"],
        "roots": "/mnt/rom /mnt/recovery /mnt/kernel /mnt/linux /mnt/port_rom /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
    }
}


def load_rom_devices(rom_key: str = "", version: str = "") -> dict:
    data = load_config("rom")
    if rom_key and rom_key in data:
        versions = data[rom_key].get("versions", {})
        if version and str(version) in versions:
            return versions[str(version)].get("devices", {})
        if versions:
            return next(iter(versions.values())).get("devices", {})
    combined: dict = {}
    for rom_cfg in data.values():
        versions = rom_cfg.get("versions", {})
        ver_items = [versions[str(version)]] if version and str(version) in versions else versions.values()
        for ver_cfg in ver_items:
            for dev_code, info in ver_cfg.get("devices", {}).items():
                combined.setdefault(dev_code, info)
    return combined


def prompt_rom_device(
    rom_label: str,
    rom_key: str = "",
    version: str = "",
    *,
    show_kernel_option: bool = False,
) -> tuple[str, bool]:
    """Prompt for a target device from rom.json, returning ``(device_or_all, kernel_only)``."""
    entries = ordered_device_items(load_rom_devices(rom_key, version))
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT TARGET DEVICE ({rom_label})'.center(65)}{NC}")
        print_divider()

        index: dict[str, tuple[str, bool]] = {}
        num = 1
        for code, info in entries:
            print(f"   {GREEN}{num}){NC} {device_label(code, info)}")
            index[str(num)] = (code, False)
            num += 1

        all_label = ", ".join(code for code, _ in entries)
        print(f"   {GREEN}{num}){NC} {YELLOW}All Devices sequentially ({all_label}){NC}")
        all_choice = str(num)
        index[all_choice] = ("all", False)
        num += 1

        kernel_choice = ""
        if show_kernel_option:
            print()
            print(f"   {MAGENTA}{num}){NC} {BOLD}Build Kernel Only (bootimage + dtboimage from {rom_label} source){NC}")
            kernel_choice = str(num)
            index[kernel_choice] = ("__kernel__", True)
            num += 1

        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        choice = read_input(f" Select device [0-{num - 1}, q, default: {all_choice} (all)]: ").strip().lower() or all_choice
        if choice == "0":
            return "", False
        if choice not in index:
            print(f"{RED}Invalid device choice.{NC}")
            pause()
            continue

        selected, is_kernel = index[choice]
        if is_kernel or (kernel_choice and choice == kernel_choice):
            dev_choice, _ = prompt_rom_device(f"{rom_label} Kernel", rom_key, version, show_kernel_option=False)
            if dev_choice:
                return dev_choice, True
            continue
        return selected, False


def parse_rom_selection(user_input: str, available_roms: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Parse ``all`` or comma/space-separated ROM numbers/aliases cleanly."""
    cleaned = user_input.strip().lower()
    if not cleaned:
        return []
    if cleaned in ("all", "a"):
        return list(available_roms)

    alias_map = build_alias_map("rom", {"all": "all", "evox": "evolution", "los": "lineage", "lunar": "lunaris"})
    available_dict = dict(available_roms)
    selected: list[tuple[str, str]] = []
    seen_keys: set[str] = set()

    for tok in (t.strip().lower() for t in cleaned.replace(" ", ",").split(",") if t.strip()):
        matched_key = None
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(available_roms):
                matched_key = available_roms[idx - 1][0]
        else:
            canon = alias_map.get(tok)
            if canon and canon in available_dict:
                matched_key = canon
        if matched_key and matched_key not in seen_keys:
            seen_keys.add(matched_key)
            selected.append((matched_key, available_dict[matched_key]))
    return selected


def _run_rom_build(vm: dict, rom_key: str, label: str, version: str) -> None:
    clear_screen()
    if not check_build_slot(vm):
        pause()
        return

    dev, rom_kernel_only = prompt_rom_device(f"{label} A{version}", rom_key, version, show_kernel_option=True)
    if not dev:
        return
    variant = prompt_build_variant(default="userdebug")
    if not variant:
        return
    opts = prompt_build_options()
    if opts is None:
        return

    build_label = f"{label} Kernel A{version}" if rom_kernel_only else f"{label} A{version}"
    if rom_kernel_only:
        print(f"\n>>> Starting {build_label} build on VM using {label} ROM source...", flush=True)
    else:
        print(f"\n>>> Starting {build_label} build on VM...", flush=True)

    dispatch_build(
        vm,
        target_type="rom",
        name=rom_key,
        version=version,
        device=dev,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        rom_kernel_only=rom_kernel_only,
    )
    pause()


def _run_batch_rom_build(vm: dict, version: str, available_roms: list[tuple[str, str]]) -> None:
    clear_screen()
    if not check_build_slot(vm):
        pause()
        return

    clear_screen()
    print_header(f"CUSTOM / BATCH BUILD - ANDROID {version}")
    print(f" Select which ROMs to build sequentially (e.g. {YELLOW}all{NC}, {YELLOW}1,3{NC}, or names):\n")
    for idx, (_key, name) in enumerate(available_roms, 1):
        print(f"   {GREEN}{idx}){NC} {name}")
    print(f"\n   {CYAN}all){NC} Build ALL {len(available_roms)} ROMs sequentially")
    print(f"   {CYAN}0){NC}   Back\n   {RED}q){NC}   Quit")
    print_divider()

    sel = read_input(" Enter ROMs to batch-build (or 0 to go back): ").strip()
    if sel == "0":
        return
    chosen = parse_rom_selection(sel, available_roms)
    if not chosen:
        print(f"\n{RED}>>> No valid ROMs selected.{NC}")
        pause()
        return

    rom_names_csv = ",".join(k for k, _ in chosen)
    display_names = " -> ".join(n for _, n in chosen)
    if len(chosen) == len(available_roms):
        rom_names_csv = "all"

    print(f"\n {GREEN}Batch Queue:{NC} {BOLD}{display_names}{NC} (Android {version})")
    print(f" {CYAN}Note:{NC} Each successful ROM cleans its workspace before the next starts.\n       Failure stops immediately and archives logs.\n")

    dev, _ = prompt_rom_device(f"Batch ({len(chosen)} ROMs) A{version}", version=version)
    if not dev:
        return
    variant = prompt_build_variant(default="userdebug")
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=True)
    if opts is None:
        return

    print(f"\n>>> Starting Sequential Multi-ROM Batch Pipeline ({display_names})...", flush=True)
    dispatch_build(
        vm,
        target_type="rom",
        name=rom_names_csv,
        version=version,
        device=dev,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
    )
    pause()


def submenu_android_builds(vm: dict, version: str = "16") -> None:
    """Display ROM options for the chosen Android version."""
    while True:
        rom_entries = [
            (key, name, cfg)
            for key, name, cfg in load_rom_options()
            if version in cfg.get("versions", {})
        ]
        available_roms = [(key, name) for key, name, _ in rom_entries]
        clear_screen()
        print_header(f"ANDROID {version} BUILDS MENU")
        print(" Choose a ROM to build on the VM:\n")
        for idx, (_key, name, _cfg) in enumerate(rom_entries, 1):
            print(f"   {GREEN}{idx}){NC} {name}")
        batch_num = len(rom_entries) + 1
        print()
        print(f"   {MAGENTA}{batch_num}){NC} {YELLOW}Custom / All ROMs Batch (Auto-Clean, Multi-ROM){NC}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select build [0-{batch_num}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice == str(batch_num):
            _run_batch_rom_build(vm, version, available_roms)
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(rom_entries):
            key, name, _ = rom_entries[int(choice) - 1]
            _run_rom_build(vm, key, name, version)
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
    rom_kernel_only: bool = False,
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, version)
    if name.lower() == "all" or "," in name:
        rom_display = "All ROMs" if name.lower() == "all" else "Multi-ROM Batch"
        target_label, build_label = f"{rom_display} A{version}", f"BATCH A{version}"
        win_label, detail_label = f"batch_roms_a{version}".lower(), f"{rom_display} • {device.strip().upper()}"
    else:
        rom_display = get_display_name("rom", name.strip(), default=name.strip().upper())
        if rom_kernel_only:
            target_label, build_label = f"{rom_display} Kernel A{version}", f"ROM KERNEL A{version}"
            win_label, detail_label = f"{name}_kernel_{device}".lower(), f"{rom_display} Kernel • {device.strip().upper()}"
        else:
            target_label, build_label = f"{rom_display} ROM A{version}", f"ROM A{version}"
            win_label, detail_label = f"{name}_{device}".lower(), f"{rom_display} • {device.strip().upper()}"
    args = ["--rom", name, "--ver", str(version), "--dev", device, "--variant", variant]
    if rom_kernel_only:
        args.append("--kernel-only")
    return {
        "resolved": resolved,
        "branch": "rom",
        "target_label": target_label,
        "build_label": build_label,
        "win_label": win_label,
        "detail_label": detail_label,
        "target_id": f"rom:{name.lower()}:{version}",
        "args": args,
    }


def run_cli(vm: dict, add_upload_args, dispatch_options) -> None:
    rom_data = load_config("rom")
    default_rom = next(iter(rom_data), "evolution")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh build")
    parser.add_argument("--rom", default=default_rom, help="ROM key, comma-separated list, or all")
    parser.add_argument("--ver", "--version", default="16", help="Android version (16 or 17)")
    parser.add_argument("--dev", "--device", default="all", help="Device code or all")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--kernel-only", action="store_true", help="Build only bootimage+dtboimage from ROM source")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    rom_key = str(args.rom).lower()
    if rom_key != "all" and "," not in rom_key:
        try:
            rom_key = resolve_entry(rom_data, rom_key, "ROM")
        except KeyError:
            sys.exit(f"Unknown ROM '{args.rom}'. Choose from: {', '.join(rom_data)}")

    rom_cfg = rom_data.get(rom_key, {})
    if rom_cfg:
        versions = rom_cfg.get("versions", {})
        if str(args.ver) not in versions:
            sys.exit(f"Unknown version '{args.ver}' for {rom_key}. Choose from: {', '.join(versions)}")
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or rom_cfg.get("default_variant", "userdebug")

    dispatch_build(
        vm=vm, target_type="rom", name=rom_key, version=str(args.ver),
        device=args.dev, variant=variant, rom_kernel_only=bool(args.kernel_only),
        **dispatch_options(args),
    )

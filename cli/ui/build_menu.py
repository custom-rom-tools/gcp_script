"""Android ROM, Recovery, Kernel, and Linux Port Build Menus."""

from __future__ import annotations

from cli.infra.runner import check_build_slot, dispatch_build
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, MAGENTA, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header,
    prompt_build_options, prompt_build_variant,
    prompt_kernel_device, prompt_kernel_flavor,
    prompt_oem_port_device, prompt_oem_port_inputs,
    prompt_port_device, prompt_recovery_device, prompt_rom_device,
    read_input,
)
from shared.config import build_alias_map, load_config, load_kernel_config, load_rom_options


def _run_rom_build(vm: dict, rom_key: str, label: str, version: str) -> None:
    if not check_build_slot(vm):
        pause()
        return

    dev, rom_kernel_only = prompt_rom_device(f"{label} A{version}", rom_key, version, show_kernel_option=True)
    if not dev:
        return
    variant = prompt_build_variant(default="userdebug")
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=False)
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


def parse_rom_selection(user_input: str, available_roms: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Parse 'all' or comma/space-separated ROM numbers/aliases cleanly."""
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


def _run_batch_rom_build(vm: dict, version: str, available_roms: list[tuple[str, str]]) -> None:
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


def _run_recovery_build(vm: dict, name: str, label: str, device: str) -> None:
    if not check_build_slot(vm):
        pause()
        return
    variant = prompt_build_variant(default="eng")
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=False)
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


def submenu_atoll_kernel(vm: dict, version: str = "16") -> None:
    if not check_build_slot(vm):
        pause()
        return

    kdata = load_kernel_config()
    atoll = kdata.get("atoll", {})
    name = atoll.get("name", "Realme Atoll Kernel")
    flavor = prompt_kernel_flavor(version, kernel_key="atoll")
    if not flavor:
        return
    dev = prompt_kernel_device(version, kernel_key="atoll")
    if not dev:
        return
    opts = prompt_build_options(default_shutdown=False)
    if opts is None:
        return

    print(f"\n>>> Starting standalone {name} A{version} ({flavor}) AnyKernel3 build on /mnt/kernel...", flush=True)
    dispatch_build(
        vm,
        target_type="kernel",
        name="atoll",
        version=version,
        device=dev,
        variant="userdebug",
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        kernel_flavor=flavor,
    )
    pause()


def submenu_kernel_builds(vm: dict) -> None:
    kdata = load_kernel_config()
    versions = list((kdata.get("atoll", {}).get("versions") or {"16": {}, "17": {}}).keys())
    while True:
        clear_screen()
        print_header("STANDALONE KERNEL BUILDS MENU (AnyKernel3 / /mnt/kernel)")
        print(" Builds flashable AnyKernel3 .zip using dedicated gcp-kernel-disk:\n")
        for idx, ver in enumerate(versions, 1):
            print(f"   {GREEN}{idx}){NC} Android {ver} Kernel (Realme sm7125 Unified AnyKernel3)")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()
        choice = read_input(f" Select option [0-{len(versions)}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice.isdigit() and 1 <= int(choice) <= len(versions):
            submenu_atoll_kernel(vm, version=versions[int(choice) - 1])
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def _run_port_build(vm: dict, port_key: str, label: str, device: str) -> None:
    if not check_build_slot(vm):
        pause()
        return
    port_data = load_config("port")
    default_var = port_data.get(port_key, {}).get("default_variant", "userdebug")
    variant = prompt_build_variant(default=default_var)
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=False)
    if opts is None:
        return

    print(f"\n>>> Starting {label} Linux OS build on /mnt/port...", flush=True)
    dispatch_build(
        vm,
        target_type="port",
        name=port_key,
        version="",
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
    )
    pause()


def submenu_port_builds(vm: dict) -> None:
    port_data = load_config("port")
    entries = list(port_data.items())
    while True:
        clear_screen()
        print_header("LINUX OS BUILDS (Ubuntu Touch / Sailfish OS, /mnt/port)")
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
            if check_build_slot(vm):
                first_key = entries[0][0]
                dev = prompt_port_device("Ubuntu Touch + Sailfish OS", first_key)
                if dev:
                    _run_port_build(vm, "all", f"All Linux OS ({dev})", dev)
            else:
                pause()
        elif choice.isdigit() and 1 <= int(choice) <= len(entries):
            p_key, p_cfg = entries[int(choice) - 1]
            dev = prompt_port_device(p_cfg["name"], p_key)
            if dev:
                _run_port_build(vm, p_key, f"{p_cfg['name']} ({dev})", dev)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def _run_oem_port_build(vm: dict, oem_key: str, oem_cfg: dict, device: str) -> None:
    if not check_build_slot(vm):
        pause()
        return
    dev_cfg = oem_cfg.get("devices", {}).get(device, {})
    inputs = prompt_oem_port_inputs(oem_cfg["name"], oem_cfg, dev_cfg.get("default_base_rom", "evolution"))
    if inputs is None:
        return
    donor_input, base_source, permissive = inputs
    variant = prompt_build_variant(default=oem_cfg.get("default_variant", "userdebug"))
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=False)
    if opts is None:
        return

    print(f"\n>>> Starting {oem_cfg['name']} Port Kitchen for {device} on /mnt/port-rom...", flush=True)
    dispatch_build(
        vm,
        target_type="port-rom",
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


def submenu_oem_port_builds(vm: dict) -> None:
    oem_data = load_config("oem_port")
    entries = list(oem_data.items())
    while True:
        clear_screen()
        print_header("ANDROID 16 PORT ROMS KITCHEN (/mnt/port-rom)")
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
            dev = prompt_oem_port_device(o_cfg["name"], o_key)
            if dev:
                _run_oem_port_build(vm, o_key, o_cfg, dev)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

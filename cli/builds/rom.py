"""
ROM Build Menu (cli/builds/rom.py)
Android 16 / 17 ROM submenus for Evolution X, LineageOS and Lunaris.
"""

from cli.base import clear_screen, print_header, pause, CYAN
from cli.helper import prompt_rom_device, prompt_build_variant, prompt_build_options
from cli.services.runner import dispatch_build


def _run_rom_build(vm: dict, rom_key: str, label: str, version: str) -> None:
    clear_screen()
    print_header(f"{label} - Android {version}")
    selection = prompt_rom_device(label, rom_key, version)
    if not selection:
        return

    rom_kernel_only = (selection == "rom_kernel")
    if rom_kernel_only:
        clear_screen()
        print_header(f"{label} Kernel (boot.img + dtbo.img) - Android {version}")
        device = prompt_rom_device(f"{label} Kernel", rom_key, version, allow_kernel_option=False)
        if not device:
            return
    else:
        device = selection

    variant = prompt_build_variant("userdebug")
    if not variant:
        print(">>> Build cancelled.")
        pause()
        return

    options = prompt_build_options()
    if not options:
        print(">>> Build cancelled.")
        pause()
        return
    started = dispatch_build(
        vm=vm,
        target_type="rom",
        name=rom_key,
        version=version,
        device=device,
        variant=variant,
        attach_live=True,
        rom_kernel_only=rom_kernel_only,
        **options,
    )
    if not started:
        pause()


def _rom_alias_map() -> dict[str, str]:
    """Build ROM alias lookup dynamically from configs/rom.json."""
    import json
    from pathlib import Path
    aliases: dict[str, str] = {}
    cfg_path = Path(__file__).resolve().parent.parent.parent / "configs" / "rom.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            for r_key, info in data.items():
                aliases[r_key.lower()] = r_key
                for a in info.get("aliases", []):
                    aliases[str(a).lower()] = r_key
        except Exception:
            pass
    return aliases


def parse_rom_selection(user_input: str, available_roms: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Parse comma/space/range inputs like '1,2,4' or '1-3,5' or 'a' / 'all'."""
    raw = user_input.strip().lower()
    if not raw or raw in ("a", "all"):
        return list(available_roms)

    total = len(available_roms)
    selected_indices: list[int] = []

    tokens = [t.strip() for t in raw.replace(" ", ",").split(",") if t.strip()]
    alias_map = _rom_alias_map()
    for token in tokens:
        if "-" in token:
            parts = token.split("-", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                start = int(parts[0])
                end = int(parts[1])
                for idx in range(start, end + 1):
                    if 1 <= idx <= total and idx not in selected_indices:
                        selected_indices.append(idx)
        elif token.isdigit():
            idx = int(token)
            if 1 <= idx <= total and idx not in selected_indices:
                selected_indices.append(idx)
        else:
            token_norm = alias_map.get(token, token)
            for i, (r_key, r_name) in enumerate(available_roms, 1):
                if token_norm in (r_key.lower(), r_name.lower()) and i not in selected_indices:
                    selected_indices.append(i)

    return [available_roms[i - 1] for i in selected_indices]


def _run_batch_rom_build(vm: dict, version: str, available_roms: list[tuple[str, str]]) -> None:
    from cli.base import read_input, GREEN, CYAN, RED, BOLD, NC
    clear_screen()
    print_header(f"Multi-ROM Batch (Android {version})", "Choose ROMs to Build")
    print(f"\n{BOLD}  Select which ROMs should be built for Android {version}:{NC}")
    print(f"{CYAN}{'-' * 65}{NC}")
    for idx, (r_key, r_name) in enumerate(available_roms, 1):
        print(f"   {GREEN}{idx:>2}){NC} {r_name}")
    print(f"   {GREEN} a){NC} All ROMs ({len(available_roms)} ROMs)")
    print(f"\n   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print(f"{CYAN}{'-' * 65}{NC}")

    sel_input = read_input(" Select ROMs [e.g. 1,2,4 or 1-3 or 'a' for all, default: a]: ").strip()
    if sel_input.lower() == "0":
        return

    chosen_roms = parse_rom_selection(sel_input, available_roms)
    if not chosen_roms:
        print(f"{RED}No valid ROMs selected.{NC}")
        pause()
        return

    chosen_names = [name for _, name in chosen_roms]
    chosen_keys = [key for key, _ in chosen_roms]
    # Use the special "all" selector only when the user requested the default
    # ordering. An explicit list containing every ROM may have a custom order.
    if not sel_input or sel_input.lower() in ("a", "all"):
        target_name = "all"
        display_label = f"All Android {version} ROMs Batch"
    else:
        target_name = ",".join(chosen_keys)
        display_label = f"Multi-ROM Batch ({', '.join(chosen_names)})"

    clear_screen()
    print_header(display_label)
    print(f" {GREEN}Selected ROMs:{NC} {', '.join(chosen_names)}")

    device = prompt_rom_device(display_label, target_name, version)
    if not device:
        return

    variant = prompt_build_variant("userdebug")
    if not variant:
        print(">>> Build cancelled.")
        pause()
        return

    options = prompt_build_options()
    if not options:
        print(">>> Build cancelled.")
        pause()
        return

    started = dispatch_build(
        vm=vm,
        target_type="rom",
        name=target_name,
        version=version,
        device=device,
        variant=variant,
        attach_live=True,
        **options,
    )
    if not started:
        pause()


def submenu_android_builds(vm: dict, version: str = "16"):
    """Unified submenu for Android ROMs of a specific version."""
    import json
    from pathlib import Path
    from cli.base import print_divider, read_input, GREEN, CYAN, YELLOW, MAGENTA, RED, BOLD, NC

    cfg_path = Path(__file__).resolve().parent.parent.parent / "configs" / "rom.json"
    rom_configs = {}
    if cfg_path.is_file():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                rom_configs = json.load(f)
        except Exception:
            pass

    # Detect ROMs that have a configured target for this version
    available_roms = []
    for r_key, r_info in rom_configs.items():
        if version in r_info.get("versions", {}):
            available_roms.append((r_key, r_info.get("name", r_key)))

    while True:
        clear_screen()
        print_header(f"ANDROID {version} ROM BUILDS")

        print(f" {BOLD}[ROMS]{NC}")
        idx = 1
        actions = {}
        for r_key, r_name in available_roms:
            print(f"   {GREEN}{idx}){NC} {r_name}")
            actions[str(idx)] = ("rom", r_key, r_name)
            idx += 1

        batch_rom_idx = idx
        print(f"   {GREEN}{batch_rom_idx}){NC} Multi-ROM Batch (Choose ROMs to Build)")
        actions[str(batch_rom_idx)] = ("batch_rom", "all", f"Multi-ROM Batch")

        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        max_idx = batch_rom_idx
        prompt_str = f" Select Android {version} ROM [1-{max_idx}, r, q, default: 0]: "
        choice = read_input(prompt_str).strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue

        if choice in actions:
            kind, target_key, target_label = actions[choice]
            if kind == "rom":
                _run_rom_build(vm, target_key, target_label, version)
            elif kind == "batch_rom":
                _run_batch_rom_build(vm, version, available_roms)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

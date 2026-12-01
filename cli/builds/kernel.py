"""
Kernel Build Menu (cli/builds/kernel.py)
Builds the Realme Atoll (sm7125) standalone kernel packaged as a flashable
AnyKernel3 .zip for Android 16 and 17 (no full ROM source sync required).
"""

from cli.base import clear_screen, print_header, pause, CYAN
from cli.helper import prompt_kernel_flavor, prompt_kernel_device, prompt_build_options
from cli.services.runner import dispatch_build


def submenu_atoll_kernel(vm: dict, version: str = "16"):
    """Submenu for compiling the standalone Realme Atoll AnyKernel3 zip."""
    clear_screen()
    print_header(f"Realme Atoll Kernel - Android {version} (Standalone AnyKernel3)")
    flavor = prompt_kernel_flavor(version, "atoll")
    if not flavor:
        return

    device = prompt_kernel_device(version, "atoll")
    if not device:
        return

    options = prompt_build_options()
    if not options:
        print(">>> Build cancelled.")
        pause()
        return
    started = dispatch_build(
        vm=vm,
        target_type="kernel",
        name="atoll",
        version=version,
        device=device,
        variant="release",
        kernel_flavor=flavor,
        attach_live=True,
        **options,
    )
    if not started:
        pause()


def submenu_kernel_builds(vm: dict) -> None:
    """Unified submenu for Realme Atoll Kernel builds (Android 16 or 17)."""
    from cli.base import print_divider, read_input, YELLOW, RED, BOLD, GREEN, NC

    while True:
        clear_screen()
        print_header("REALME ATOLL KERNEL BUILDS (Standalone AnyKernel3 .zip)")
        print(f" {BOLD}[VERSIONS]{NC}")
        print(f"   {GREEN}1){NC} Android 16 Kernel (AnyKernel3 .zip)")
        print(f"   {GREEN}2){NC} Android 17 Kernel (AnyKernel3 .zip)")
        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select kernel version [1-2, r, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice == "1":
            submenu_atoll_kernel(vm, "16")
        elif choice == "2":
            submenu_atoll_kernel(vm, "17")

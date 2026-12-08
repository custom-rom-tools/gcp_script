"""Backwards-compatible build menu facade delegating to per-target modules in ``cli.targets``."""

from cli.targets.android import parse_rom_selection, submenu_android_builds
from cli.targets.kernel import submenu_atoll_kernel, submenu_kernel_builds
from cli.targets.linux import submenu_linux_builds
from cli.targets.port_rom import submenu_port_rom_builds
from cli.targets.recovery import submenu_recovery_builds

__all__ = [
    "parse_rom_selection",
    "submenu_android_builds",
    "submenu_atoll_kernel",
    "submenu_kernel_builds",
    "submenu_linux_builds",
    "submenu_port_rom_builds",
    "submenu_recovery_builds",
]

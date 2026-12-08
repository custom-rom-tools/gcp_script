"""Modular Android 16 OEM Port Kitchen components."""

from builders.port_rom.donor import fetch_or_resolve_donor, resolve_donor_preset
from builders.port_rom.package import (
    build_dynamic_op_list,
    build_shell_update_binary,
    img2sdat,
    package_oem_release,
    sdat2img,
)
from builders.port_rom.pipeline import build_port_rom, dry_run_port_rom, run_cli
from builders.port_rom.stage import stage_and_patch
from builders.port_rom.unpack import (
    BASE_PARTITIONS,
    locate_host_tool,
    patch_boot_permissive,
    resolve_or_build_base,
    unpack_donor,
)

__all__ = [
    "BASE_PARTITIONS",
    "build_dynamic_op_list",
    "build_port_rom",
    "build_shell_update_binary",
    "dry_run_port_rom",
    "fetch_or_resolve_donor",
    "img2sdat",
    "locate_host_tool",
    "package_oem_release",
    "patch_boot_permissive",
    "resolve_donor_preset",
    "resolve_or_build_base",
    "run_cli",
    "sdat2img",
    "stage_and_patch",
    "unpack_donor",
]

"""Terminal styling, input helpers, and shared interactive device/variant prompts."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from shutil import which

from cli.infra.gcloud import check_gcloud_auth, login_gcloud
from cli.infra.ssh import restore_terminal_state
from shared.config import DEVICE_ORDER, load_config, ordered_devices

CYAN = "\033[1;36m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
RED = "\033[1;31m"
BLUE = "\033[1;34m"
CATEGORY_BLUE = "\033[38;5;33m"
MAGENTA = "\033[1;35m"
WHITE = "\033[97m"
BOLD = "\033[1m"
DIM = "\033[2m"
NC = "\033[0m"

DIVIDER = "=" * 65
THIN_DIVIDER = "-" * 65
ANSI_ESCAPE = re.compile(r"\033\[[0-?]*[ -/]*[@-~]")
PREFERRED_DEVICE_ORDER = tuple(DEVICE_ORDER[:2])


def clear_screen() -> None:
    if os.environ.get("TERM") and which("tput"):
        subprocess.run(["tput", "clear"], capture_output=True)
    print("\033[H\033[2J\033[3J", end="", flush=True)


def restore_local_terminal() -> None:
    restore_terminal_state()


def print_divider() -> None:
    print(f"{CYAN}{DIVIDER}{NC}", flush=True)


def print_thin_divider() -> None:
    print(f"{CYAN}{THIN_DIVIDER}{NC}", flush=True)


def print_header(title: str, subtitle: str | None = None) -> None:
    print_divider()
    print(f"{BOLD}{title.center(65)}{NC}", flush=True)
    if subtitle:
        print(f"{subtitle.center(65)}", flush=True)
    print_divider()


def print_section(title: str) -> None:
    print(f"\n{BOLD}{CATEGORY_BLUE}{title}{NC}", flush=True)


def print_status(label: str, value: str, color: str = GREEN) -> None:
    print(f"{label:<12} {color}{value}{NC}", flush=True)


def print_kv(label: str, value: str, color: str = CYAN, width: int = 14) -> None:
    print(f" {BOLD}{label:<{width}}{NC}: {color}{value}{NC}", flush=True)


def print_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    indent: str = "  ",
    right_align: tuple[int, ...] = (),
    min_widths: dict[int, int] | None = None,
    details: list[str] | None = None,
    details_column: int = 1,
) -> None:
    if not headers:
        return
    cells = [headers, *rows]
    widths = [
        max(
            [len(ANSI_ESCAPE.sub("", str(row[i]))) for row in cells if i < len(row)]
            + [(min_widths or {}).get(i, 0)]
        )
        for i in range(len(headers))
    ]

    def render(row: list[str]) -> str:
        padded = []
        for i, width in enumerate(widths):
            value = str(row[i]) if i < len(row) else ""
            visible_len = len(ANSI_ESCAPE.sub("", value))
            spaces = " " * max(0, width - visible_len)
            padded.append(spaces + value if i in right_align else value + spaces)
        return indent + "  ".join(padded).rstrip()

    print(render(headers))
    print(indent + "  ".join("-" * width for width in widths))
    details_column = max(0, min(details_column, len(widths)))
    detail_indent = indent + " " * (sum(widths[:details_column]) + (2 * details_column))
    for index, row in enumerate(rows):
        print(render(row))
        if details and index < len(details) and details[index]:
            print(detail_indent + details[index])


def read_input(prompt: str) -> str:
    try:
        value = input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        value = "q"

    normalized = value.strip().lower()
    if normalized in ("q", "quit", "exit"):
        print("Goodbye!")
        sys.exit(0)
    if normalized == "e" and "e=abort" in prompt.lower():
        return "q"
    return value


def pause(message: str = "Press Enter to continue...") -> None:
    read_input(f"\n{message}")


def is_interactive() -> bool:
    return sys.stdin.isatty()


def ensure_gcloud_authenticated() -> bool:
    if check_gcloud_auth():
        return True
    print("\n" + "=" * 65)
    print(" ⚠️  No active Google Cloud account detected.")
    print("=" * 65)
    choice = read_input("Sign in to Google Cloud now? [Y/n, default: Y, e=abort]: ").strip().lower()
    if choice in ("q", "quit", "exit"):
        return False
    if choice not in ("n", "no"):
        return login_gcloud()
    return False


def confirm_action(prompt_text: str, default_yes: bool = False) -> bool:
    suffix = "Y/n, e=abort" if default_yes else "y/N, e=abort"
    ans = read_input(f"{prompt_text} [{suffix}]: ").strip().lower()
    if ans in ("q", "quit", "exit"):
        return False
    return default_yes if not ans else ans in ("y", "yes")


def _ordered_device_items(devices: dict) -> list[tuple[str, dict]]:
    return [(code, devices[code]) for code in ordered_devices(devices)]


def _device_label(code: str, info: dict) -> str:
    model = str(info.get("model") or info.get("codename") or "").strip()
    return f"{code} ({model})" if model and model.upper() != code.upper() else code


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


def load_recovery_devices(recovery_key: str) -> dict:
    return load_config("recovery").get(recovery_key, {}).get("devices", {})


def load_port_devices(port_key: str) -> dict:
    return load_config("port").get(port_key, {}).get("devices", {})


def load_oem_port_devices(oem_key: str) -> dict:
    return load_config("oem_port").get(oem_key, {}).get("devices", {})


def load_kernel_devices(kernel_key: str, version: str) -> dict:
    versions = load_config("kernel").get(kernel_key, {}).get("versions", {})
    ver_cfg = versions.get(str(version)) or next(iter(versions.values()), {})
    return ver_cfg.get("devices", {})


def load_kernel_flavors(kernel_key: str, version: str) -> dict:
    versions = load_config("kernel").get(kernel_key, {}).get("versions", {})
    ver_cfg = versions.get(str(version)) or next(iter(versions.values()), {})
    return ver_cfg.get("flavors", {})


def prompt_rom_device(
    rom_label: str,
    rom_key: str = "",
    version: str = "",
    *,
    show_kernel_option: bool = False,
) -> tuple[str, bool]:
    """Prompt for a target device from rom.json, returning (device_or_all, kernel_only)."""
    entries = _ordered_device_items(load_rom_devices(rom_key, version))
    print()
    print_divider()
    print(f"{BOLD}{f'SELECT TARGET DEVICE ({rom_label})'.center(65)}{NC}")
    print_divider()

    index: dict[str, tuple[str, bool]] = {}
    num = 1
    for code, info in entries:
        print(f"   {GREEN}{num}){NC} {_device_label(code, info)}")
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
        return "", False

    selected, is_kernel = index[choice]
    if is_kernel or (kernel_choice and choice == kernel_choice):
        dev_choice, _ = prompt_rom_device(f"{rom_label} Kernel", rom_key, version, show_kernel_option=False)
        return (dev_choice, True) if dev_choice else ("", False)
    return selected, False


def prompt_recovery_device(recovery_label: str, recovery_key: str) -> str:
    entries = _ordered_device_items(load_recovery_devices(recovery_key))
    print()
    print_divider()
    print(f"{BOLD}{f'SELECT TARGET DEVICE ({recovery_label})'.center(65)}{NC}")
    print_divider()

    index: dict[str, str] = {}
    num = 1
    for code, info in entries:
        suffix = f"   {YELLOW}[Recommended - Unified sm7125 tree]{NC}" if code == "sm7125" else ""
        print(f"   {GREEN}{num}){NC} {_device_label(code, info)}{suffix}")
        index[str(num)] = code
        num += 1

    print(f"   {GREEN}{num}){NC} {YELLOW}All Specific Variants sequentially{NC}")
    index[str(num)] = "all"
    print(f"\n   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print(f"{CYAN}{'-' * 65}{NC}")

    def_dev = entries[0][0] if entries else "sm7125"
    choice = read_input(f" Select device [0-{num}, q, default: 1 ({def_dev})]: ").strip().lower() or "1"
    if choice == "0":
        return ""
    return index.get(choice, "")


def _prompt_simple_device(title: str, devices: dict, *, default_fallback: str = "RMX2170") -> str:
    entries = _ordered_device_items(devices)
    print()
    print_divider()
    print(f"{BOLD}{f'SELECT TARGET DEVICE ({title})'.center(65)}{NC}")
    print_divider()

    index: dict[str, str] = {}
    for num, (code, info) in enumerate(entries, 1):
        print(f"   {GREEN}{num}){NC} {_device_label(code, info)}")
        index[str(num)] = code
    if len(entries) > 1:
        all_num = len(entries) + 1
        print(f"   {GREEN}{all_num}){NC} {YELLOW}All Devices sequentially{NC}")
        index[str(all_num)] = "all"
    max_num = len(index)
    print(f"\n   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print(f"{CYAN}{'-' * 65}{NC}")

    def_dev = entries[0][0] if entries else default_fallback
    choice = read_input(f" Select device [0-{max_num}, q, default: 1 ({def_dev})]: ").strip().lower() or "1"
    return "" if choice == "0" else index.get(choice, "")


def prompt_port_device(port_label: str, port_key: str) -> str:
    return _prompt_simple_device(port_label, load_port_devices(port_key))


def prompt_oem_port_device(oem_label: str, oem_key: str) -> str:
    return _prompt_simple_device(oem_label, load_oem_port_devices(oem_key))


def prompt_oem_port_inputs(
    oem_label: str,
    oem_cfg: dict | None = None,
    default_base_rom: str = "evolution",
) -> tuple[str, str, bool] | None:
    """Prompt for verified donor A16 preset/URL, RMX2170 A16 base source, and SELinux boot mode."""
    presets = (oem_cfg or {}).get("donor_presets") or []
    print(f"\n{BOLD}Donor & Base Setup ({oem_label}):{NC}")
    donor = ""
    if presets:
        print(f" {BOLD}Verified Snapdragon/ARM64 A16 Donor Sources:{NC}")
        for idx, p in enumerate(presets, 1):
            rec = f" {GREEN}(Recommended){NC}" if idx == 1 else ""
            print(f"   {GREEN}{idx}){NC} {p['label']}{rec}")
        custom_num = len(presets) + 1
        print(f"   {GREEN}{custom_num}){NC} Custom OTA .zip URL or VM folder/file path")
        print(f"   {CYAN}0){NC} Back")
        d_choice = read_input(f" Select donor [0-{custom_num}, default: 1]: ").strip().lower() or "1"
        if d_choice == "0":
            return None
        if d_choice.isdigit() and 1 <= int(d_choice) <= len(presets):
            donor = f"preset:{int(d_choice)}"
        elif d_choice == str(custom_num):
            donor = read_input(" Donor A16 OTA URL or VM path [q=quit, empty=cancel]: ").strip()
        else:
            print(f"{RED}Invalid donor selection.{NC}")
            return None
    else:
        print(f"   {DIM}Tip: Paste donor A16 OTA .zip URL or VM file path (e.g. /mnt/port-rom/donors/donor.zip){NC}")
        donor = read_input(" Donor A16 OTA URL or VM path [q=quit, empty=cancel]: ").strip()

    if not donor or donor.lower() in ("0", "b", "back"):
        return None

    print(f"\n {BOLD}RMX2170 A16 Base (kernel + dtbo + vendor + odm):{NC}")
    print(f"   {GREEN}1){NC} Auto-reuse or build from A16 tree ({default_base_rom})")
    print(f"   {GREEN}2){NC} Use custom A16 base .zip / folder path on VM")
    base_choice = read_input(" Select base option [1-2, default: 1]: ").strip().lower() or "1"
    if base_choice == "2":
        base_source = read_input(" Enter RMX2170 A16 base .zip or image folder path on VM: ").strip()
        if not base_source:
            return None
    else:
        base_source = default_base_rom

    selinux_ans = read_input(" Patch boot.img SELinux permissive for initial bring-up? [Y/n, default: Y]: ").strip().lower()
    permissive = selinux_ans not in ("n", "no")
    return donor, base_source, permissive


def prompt_kernel_flavor(version: str, kernel_key: str = "atoll") -> str:
    flavors = load_kernel_flavors(kernel_key, version)
    print()
    print_divider()
    print(f"{BOLD}{f'SELECT KERNEL BRANCH / FLAVOR (Android {version})'.center(65)}{NC}")
    print_divider()

    items = list(flavors.items())
    index: dict[str, str] = {}
    num = 1
    for f_key, f_cfg in items:
        branch = f_cfg.get("kernel_branch", "")
        print(f"   {GREEN}{num}){NC} {BOLD}{f_cfg.get('name', f_key)}{NC}  {CYAN}[{branch}]{NC}")
        index[str(num)] = f_key
        num += 1

    if len(items) > 1:
        names = " + ".join(cfg.get("name", k) for k, cfg in items)
        print(f"   {MAGENTA}{num}){NC} {YELLOW}All Flavors sequentially ({names}){NC}")
        index[str(num)] = "custom" if set(flavors) >= {"ksu", "sukisu"} else "all"
        default_num = str(num)
    else:
        default_num = "1"
        num -= 1

    print(f"\n   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print(f"{CYAN}{'-' * 65}{NC}")
    choice = read_input(f" Select flavor [0-{num}, q, default: {default_num}]: ").strip().lower() or default_num
    return "" if choice == "0" else index.get(choice, "")


def prompt_kernel_device(version: str, kernel_key: str = "atoll") -> str:
    entries = _ordered_device_items(load_kernel_devices(kernel_key, version))
    print()
    print_divider()
    print(f"{BOLD}{f'SELECT KERNEL TARGET (Android {version})'.center(65)}{NC}")
    print_divider()

    index: dict[str, str] = {}
    for idx, (code, info) in enumerate(entries, 1):
        label = _device_label(code, info)
        if code == "sm7125":
            label = f"Unified sm7125 ({', '.join(PREFERRED_DEVICE_ORDER)}) - Recommended"
        print(f"   {GREEN}{idx}){NC} {label}")
        index[str(idx)] = code

    print(f"\n   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print(f"{CYAN}{'-' * 65}{NC}")

    def_kern = entries[0][0] if entries else "sm7125"
    choice = read_input(f" Select target [0-{len(entries)}, q, default: 1 ({def_kern})]: ").strip().lower() or "1"
    return "" if choice == "0" else index.get(choice, "")


def prompt_build_variant(default: str = "userdebug") -> str:
    recovery = default == "eng"
    print(f"\n{BOLD}Select Build Variant:{NC}")
    if recovery:
        print(f"  {GREEN}1){NC} eng        (Recommended)\n  {GREEN}2){NC} userdebug  (Debug)\n  {GREEN}3){NC} user       (Release)")
        mapping = {"1": "eng", "2": "userdebug", "3": "user"}
        prompt = " Select variant [1-3, 0/q, default: 1 (eng)]: "
    else:
        print(f"  {GREEN}1){NC} userdebug  (Recommended)\n  {GREEN}2){NC} user       (Official Release)\n  {GREEN}3){NC} eng        (Debug)")
        mapping = {"1": "userdebug", "2": "user", "3": "eng"}
        prompt = " Select variant [1-3, 0/q, default: 1 (userdebug)]: "
    print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")

    raw = read_input(prompt).strip().lower()
    if raw == "0":
        return ""
    if raw in ("", "1"):
        return default if raw == "" else mapping["1"]
    return mapping.get(raw, raw if raw in ("userdebug", "user", "eng") else default)


def prompt_build_options(default_shutdown: bool = False) -> dict | None:
    print(f"\n{BOLD}Build options (or 'q' to quit):{NC}")
    sf_in = read_input(" Upload to SourceForge too? [y/N, default: N, e=abort]: ").strip().lower()
    if sf_in in ("q", "quit", "exit"):
        return None
    gofile_in = read_input(" Upload to Gofile.io too? [Y/n, default: Y, e=abort]: ").strip().lower()
    if gofile_in in ("q", "quit", "exit"):
        return None
    prompt = (
        " Power off immediately when build ends? [Y/n, default: Y, e=abort]: "
        if default_shutdown
        else " Power off immediately when build ends? [y/N, default: N, e=abort]: "
    )
    shut_in = read_input(prompt).strip().lower()
    if shut_in in ("q", "quit", "exit"):
        return None
    auto_shutdown = (shut_in not in ("n", "no")) if default_shutdown else (shut_in in ("y", "yes"))
    return {
        "sf_upload": sf_in in ("y", "yes"),
        "gofile_upload": gofile_in not in ("n", "no"),
        "auto_shutdown": auto_shutdown,
    }

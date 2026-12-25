"""Terminal styling, input helpers, and shared interactive device/variant prompts."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from shutil import which

from cli.infra.gcloud import check_gcloud_auth, login_gcloud
from cli.infra.ssh import restore_terminal_state
from shared.config import DEVICE_ORDER, env_truthy, ordered_devices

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

DEVICE_ACTION_REUPLOAD = "__reupload__"
DEVICE_ACTION_DOWNLOAD = "__download__"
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


def print_menu_footer(
    *,
    show_reload: bool = False,
    extra_items: tuple[tuple[str, str, str], ...] = (),
    leading_newline: bool = True,
) -> None:
    """Render consistent stacked menu navigation (`0) Back`, optional `r) Reload`, `q) Quit`)."""
    if leading_newline:
        print()
    for key, label, color in extra_items:
        print(f"   {color}{key}){NC} {label}")
    print(f"   {CYAN}0){NC} Back")
    if show_reload:
        print(f"   {YELLOW}r){NC} Reload")
    print(f"   {RED}q){NC} Quit")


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


def drain_stdin() -> None:
    """Discard queued typeahead keystrokes pressed during remote waits."""
    try:
        if sys.stdin.isatty():
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def wait_keypress_timeout(seconds: float = 10.0) -> bool:
    """Wait up to ``seconds`` for a single keypress without pressing Enter; returns True if pressed."""
    drain_stdin()
    if not sys.stdin.isatty():
        return False
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ready, _, _ = select.select([sys.stdin], [], [], seconds)
        if ready:
            sys.stdin.read(1)
            return True
        return False
    except Exception:
        return False
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def read_input(prompt: str) -> str:
    drain_stdin()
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


def ordered_device_items(devices: dict) -> list[tuple[str, dict]]:
    return [(code, devices[code]) for code in ordered_devices(devices)]


def device_label(code: str, info: dict) -> str:
    model = str(info.get("model") or info.get("codename") or "").strip()
    return f"{code} ({model})" if model and model.upper() != code.upper() else code


def prompt_simple_device(title: str, devices: dict, *, show_artifact_actions: bool = False) -> str:
    entries = ordered_device_items(devices)
    index: dict[str, str] = {}
    for num, (code, _info) in enumerate(entries, 1):
        index[str(num)] = code
    if len(entries) > 1:
        index[str(len(entries) + 1)] = "all"
    num = len(index) + 1
    reupload_choice = ""
    download_choice = ""
    if show_artifact_actions:
        reupload_choice = str(num)
        index[reupload_choice] = DEVICE_ACTION_REUPLOAD
        num += 1
        download_choice = str(num)
        index[download_choice] = DEVICE_ACTION_DOWNLOAD
        num += 1
    max_num = num - 1
    def_dev = entries[0][0] if entries else (DEVICE_ORDER[0] if DEVICE_ORDER else "")

    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT TARGET DEVICE ({title})'.center(65)}{NC}")
        print_divider()
        for num, (code, info) in enumerate(entries, 1):
            print(f"   {GREEN}{num}){NC} {device_label(code, info)}")
        if len(entries) > 1:
            print(f"   {GREEN}{len(entries) + 1}){NC} {YELLOW}All Devices sequentially{NC}")
        if show_artifact_actions:
            print()
            print(f"   {GREEN}{reupload_choice}){NC} {BOLD}Re-upload existing artifact (skip build){NC}")
            print(f"   {GREEN}{download_choice}){NC} {BOLD}Download existing artifact to Mac{NC}")
        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        choice = read_input(f" Select device [0-{max_num}, q, default: 1 ({def_dev})]: ").strip().lower() or "1"
        if choice == "0":
            return ""
        if choice in index:
            return index[choice]
        print(f"{RED}Invalid device choice.{NC}")
        pause()


def prompt_build_variant(default: str = "userdebug") -> str:
    env_var = os.environ.get("BUILD_VARIANT", "").strip().lower()
    if env_var in ("userdebug", "user", "eng"):
        default = env_var
    labels = {"userdebug": "Recommended / Debug", "user": "Official Release", "eng": "Engineering / Recovery"}
    variants = [default] + [v for v in ("userdebug", "user", "eng") if v != default]
    mapping = {str(idx): v for idx, v in enumerate(variants, 1)}
    while True:
        print(f"\n{BOLD}Select Build Variant:{NC}")
        for idx, v in enumerate(variants, 1):
            tag = "Default" if v == default else labels[v]
            print(f"  {GREEN}{idx}){NC} {v:<10} ({tag})")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")

        raw = read_input(f" Select variant [1-3, 0/q, default: 1 ({default})]: ").strip().lower()
        if raw == "0":
            return ""
        if raw in ("", "1"):
            return default
        if raw in mapping:
            return mapping[raw]
        if raw in ("userdebug", "user", "eng"):
            return raw
        print(f"{RED}Invalid variant choice.{NC}")


def _ask_yes_no_quit(label: str, default: bool) -> bool | None:
    """Prompt for yes/no with ``e`` to abort back to the menu (and ``q`` to quit)."""
    yn = "Y/n, default: Y" if default else "y/N, default: N"
    while True:
        raw = read_input(f" {label} [{yn}, e=abort, q=quit]: ").strip().lower()
        if raw in ("q", "quit", "exit"):
            return None
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print(f"{RED}Enter y, n, e, or q.{NC}")


def prompt_auto_shutdown(when_label: str = "build ends", default: bool | None = None) -> bool | None:
    """Prompt whether to power off the VM immediately when ``when_label``."""
    shut_default = env_truthy("DEFAULT_AUTO_SHUTDOWN", True) if default is None else default
    return _ask_yes_no_quit(f"Power off immediately when {when_label}?", shut_default)


def prompt_reupload_options(header_detail: str = "") -> dict | None:
    """Prompt upload providers and auto-shutdown option for re-uploading an existing artifact."""
    sf_default = env_truthy("DEFAULT_SF_UPLOAD", False)
    gofile_default = env_truthy("DEFAULT_GOFILE_UPLOAD", True)
    title = f"Upload options for {header_detail}:" if header_detail else "Upload options (or 'q' to quit):"
    print(f"\n{BOLD}{title}{NC}")
    if (sf_upload := _ask_yes_no_quit("Upload to SourceForge?", sf_default)) is None:
        return None
    if (gofile_upload := _ask_yes_no_quit("Upload to Gofile.io?", gofile_default)) is None:
        return None
    if not sf_upload and not gofile_upload:
        print(f"\n{YELLOW}>>> No upload targets selected. Aborting.{NC}")
        return None
    if (auto_shutdown := prompt_auto_shutdown("upload ends")) is None:
        return None
    return {
        "sf_upload": sf_upload,
        "gofile_upload": gofile_upload,
        "auto_shutdown": auto_shutdown,
    }


def prompt_build_options(default_shutdown: bool | None = None) -> dict | None:
    sf_default = env_truthy("DEFAULT_SF_UPLOAD", False)
    gofile_default = env_truthy("DEFAULT_GOFILE_UPLOAD", True)

    print(f"\n{BOLD}Build options (or 'q' to quit):{NC}")
    if (sf_upload := _ask_yes_no_quit("Upload to SourceForge?", sf_default)) is None:
        return None
    if (gofile_upload := _ask_yes_no_quit("Upload to Gofile.io?", gofile_default)) is None:
        return None
    if (auto_shutdown := prompt_auto_shutdown("build ends", default_shutdown)) is None:
        return None
    return {
        "sf_upload": sf_upload,
        "gofile_upload": gofile_upload,
        "auto_shutdown": auto_shutdown,
    }

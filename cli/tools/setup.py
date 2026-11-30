"""
Setup & Environment Tools Menu (cli/tools/setup.py)
Environment setup, SourceForge key, idle watchdog, git identity, timezone,
.env upload and machine-type switching.
"""

from __future__ import annotations

from cli.base import (
    clear_screen, print_divider, print_header, pause, read_input,
    GREEN, CYAN, YELLOW, RED, BOLD, NC, print_table,
)
from cli.services.tool import (
    upload_env_file, upload_sf_key, configure_gitcookies, set_vm_timezone,
    setup_environment, deploy_watchdog,
    get_vm_timezone, get_watchdog_status,
)
from cli.services.vm import (
    is_vm_running, get_instance_machine_type, get_vm_info, set_machine_type,
    MACHINE_TYPES,
)


def submenu_upload_env(vm: dict):
    """Upload a local .env file to ~/.build_env on the VM."""
    clear_screen()
    print_header("UPLOAD .ENV CREDENTIALS")
    upload_env_file(vm)
    pause()


def submenu_upload_sf_key(vm: dict):
    """Upload the SourceForge SSH key and test authentication."""
    clear_screen()
    print_header("UPLOAD SOURCEFORGE SSH KEY")
    upload_sf_key(vm)
    pause()


def submenu_watchdog(vm: dict):
    """Show watchdog status and optionally redeploy the service."""
    clear_screen()
    print_header("AUTO-IDLE SHUTDOWN WATCHDOG", "30-minute threshold")
    if not is_vm_running(vm):
        print(">>> VM is powered OFF. Start it to inspect the watchdog.")
        pause()
        return

    print(get_watchdog_status(vm))
    print()
    answer = read_input("Re-deploy / restart watchdog service now? [y/N, default: N, e=abort]: ").strip().lower()
    if answer in ("q", "quit", "exit"):
        return
    if answer in ("y", "yes"):
        deploy_watchdog(vm)
    pause()


def submenu_timezone(vm: dict):
    """Change the VM system timezone."""
    if not is_vm_running(vm):
        clear_screen()
        print_header("CHANGE VM TIMEZONE")
        print(">>> VM is powered OFF. Start it first.")
        pause()
        return

    mapping = {
        "1": "Asia/Kolkata",
        "2": "UTC",
        "3": "America/New_York",
        "4": "America/Los_Angeles",
    }

    while True:
        clear_screen()
        print_header("CHANGE VM TIMEZONE")
        current_tz, current_time = get_vm_timezone(vm)
        print(f" Current VM Timezone : {YELLOW}{current_tz}{NC}")
        print(f" Current VM Date/Time: {YELLOW}{current_time}{NC}\n")
        print(" Choose target timezone:")
        print(f"  {GREEN}1){NC} India Standard Time ({GREEN}Asia/Kolkata{NC}, UTC+5:30)")
        print(f"  {GREEN}2){NC} Universal Coordinated Time ({GREEN}UTC{NC})")
        print(f"  {GREEN}3){NC} US Eastern ({GREEN}America/New_York{NC})")
        print(f"  {GREEN}4){NC} US Pacific ({GREEN}America/Los_Angeles{NC})")
        print(f"  {GREEN}5){NC} Custom timezone (e.g. Europe/London, Asia/Dubai)")
        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()
        choice = read_input("Select option [1-5, r, 0/q, default: 1 (IST)]: ").strip().lower() or "1"

        if choice == "0":
            print("Timezone change cancelled.")
            pause()
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice == "5":
            target = read_input("Enter timezone name [default: Asia/Kolkata, q=quit]: ").strip() or "Asia/Kolkata"
            break
        if choice in mapping:
            target = mapping[choice]
            break
        print(f"{RED}Invalid timezone selection.{NC}")

    if not target:
        print(">>> Error: No timezone specified.")
        pause()
        return
    set_vm_timezone(vm, target)
    pause()


def submenu_machine_type(vm: dict):
    """Machine-type and failover manager."""
    # Grouped display: (header, suffix_filter, cores, ram)
    GROUPS = [
        ("8-Core  /  32GB RAM",   ["-8"],       " 8c",  " 32GB"),
        ("16-Core /  64GB RAM",   ["-16"],       "16c",  " 64GB"),
        ("32-Core / 128GB RAM (one VM at a time; global quota 32)", ["-32"], "32c", "128GB"),
    ]
    DESCRIPTIONS = {
        # 8c
        "t2d-standard-8":  ("AMD Milan",        "1:1 cores", "32GB",  "$0.338/hr", ""),
        "n2d-standard-8":  ("AMD Rome",         "balanced",  "32GB",  "$0.349/hr", ""),
        "c2d-standard-8":  ("AMD Milan",        "compute",   "32GB",  "$0.363/hr", ""),
        # 16c
        "t2d-standard-16": ("AMD Milan",        "1:1 cores", "64GB",  "$0.675/hr", "Cheapest"),
        "n2d-standard-16": ("AMD Rome",         "balanced",  "64GB",  "$0.698/hr", ""),
        "c2d-standard-16": ("AMD Milan",        "compute",   "64GB",  "$0.726/hr", "Fastest 16c"),
        "n2-standard-16":  ("Intel IceLake",     "balanced",  "64GB",  "$0.778/hr", ""),
        "c2-standard-16":  ("Intel Cascade Lake", "compute",  "64GB",  "$0.835/hr", ""),
        # 32c
        "c2d-standard-32": ("AMD Milan",        "compute",   "128GB", "$1.452/hr", "Fastest 32c"),
        "n2-standard-32":  ("Intel IceLake",     "balanced",  "128GB", "$1.556/hr", ""),
    }
    while True:
        clear_screen()
        current_mt = get_instance_machine_type(vm)
        info = get_vm_info(vm)
        current_status = (info or {}).get("status", "UNKNOWN")
        status_color = GREEN if current_status == "RUNNING" else RED

        print_header("MACHINE TYPE & FAILOVER MANAGER")
        print(f" Current Machine: {GREEN}{BOLD}{current_mt}{NC} | "
              f"Status: {status_color}{BOLD}{current_status}{NC}\n")

        idx = 1
        for group_label, suffixes, _, _ in GROUPS:
            members = [m for m in MACHINE_TYPES if any(m.endswith(s) for s in suffixes)]
            if not members:
                continue
            print(f"{BOLD}{group_label}:{NC}")
            rows = []
            for machine in members:
                marker = f"{GREEN}*{NC} " if machine == current_mt else ""
                cpu_arch, profile, ram, cost, note = DESCRIPTIONS[machine]
                note_text = f"({note})" if note else ""
                rows.append([
                    f"{marker}{GREEN}{idx:>2}){NC}", machine, cpu_arch, profile, ram, f"~{cost}", note_text,
                ])
                idx += 1
            print_table(
                ["#", "Machine Type", "CPU / Arch", "Profile", "RAM", "Hourly Cost", "Notes"],
                rows,
                indent="  ",
                min_widths={0: 3, 1: 20, 2: 19, 3: 10, 4: 5, 5: 11},
            )
            print()

        total = idx - 1
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(
            f"Select machine type [1-{total}, r, 0]: "
        ).strip().lower()
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue

        target_mt = ""
        if choice.isdigit() and 1 <= int(choice) <= total:
            # rebuild ordered list same way as display
            ordered = []
            for _, suffixes, _, _ in GROUPS:
                ordered += [m for m in MACHINE_TYPES if any(m.endswith(s) for s in suffixes)]
            target_mt = ordered[int(choice) - 1]
        else:
            print(f"{RED}Invalid selection.{NC}")
            pause()
            continue

        if target_mt == current_mt:
            print(f"{YELLOW}VM is already using {target_mt}.{NC}")
            pause()
            continue

        set_machine_type(vm, target_mt)
        pause()


def submenu_gitcookies(vm: dict):
    """Configure Google Source .gitcookies to bypass shared anonymous 429 rate limits."""
    clear_screen()
    print_header("CONFIGURE GOOGLE SOURCE AUTH (.gitcookies)")
    if not is_vm_running(vm):
        print(">>> VM is powered OFF. Start it first.")
        pause()
        return

    print(" Google Source (android.googlesource.com) rate-limits anonymous requests from GCP VMs.")
    print(" To bypass rate limits and get personal quota:")
    print(f"  1. In your browser, open: {CYAN}https://android.googlesource.com/new-password{NC}")
    print(f"  2. Sign in with any Google account and copy the generated authentication code.\n")

    cookie_line = read_input("Paste the generated auth line or script [q=quit]: ").strip()
    if not cookie_line or cookie_line.lower() in ("q", "quit", "exit"):
        print("Cancelled.")
        pause()
        return

    configure_gitcookies(vm, cookie_line)
    pause()


def run_tools_menu(vm: dict):
    """Setup & tools submenu loop."""
    while True:
        clear_screen()
        print_header("VM SETUP & TOOLS", vm["instance"])
        print(f" {GREEN}1){NC} Run Environment Setup (packages, repo, ccache)")
        print(f" {GREEN}2){NC} Upload SourceForge SSH Key (~/.ssh/crave_sf)")
        print(f" {GREEN}3){NC} Deploy 30m Auto-Idle Shutdown Watchdog")
        print(f" {GREEN}4){NC} Configure Google Source Auth (.gitcookies to bypass 429 rate limits)")
        print(f" {GREEN}5){NC} Change VM Timezone (IST or custom)")
        print(f" {GREEN}6){NC} Upload .env Credentials")
        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input("Select option [0-6, r, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice == "1":
            clear_screen()
            print_header("SETTING UP BUILD ENVIRONMENT")
            if setup_environment(vm):
                upload_sf_key(vm)
            pause()
        elif choice == "2":
            submenu_upload_sf_key(vm)
        elif choice == "3":
            submenu_watchdog(vm)
        elif choice == "4":
            submenu_gitcookies(vm)
        elif choice == "5":
            submenu_timezone(vm)
        elif choice == "6":
            submenu_upload_env(vm)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

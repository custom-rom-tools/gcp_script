"""VM Host Environment, Keys, Watchdog, Timezone, and Git Setup Menus."""

from __future__ import annotations

import os

from cli.infra.ssh import is_vm_running
from cli.infra.tool import (
    configure_dummy_git,
    configure_gitcookies,
    default_timezone,
    deploy_watchdog,
    get_git_identity,
    get_timezone_presets,
    get_vm_timezone,
    get_watchdog_status,
    set_vm_timezone,
    setup_environment,
    upload_env_file,
    upload_sf_key,
)
from cli.ui.ops_menu import require_vm_running
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header, print_menu_footer, read_input,
)


def submenu_upload_env(vm: dict) -> None:
    clear_screen()
    print_header("SYNC BUILD SECRETS (.env -> ~/.build_env)", vm["instance"])
    if not require_vm_running(vm, "upload .env"):
        pause()
        return
    path = read_input("\nEnter path to local .env file [default: .env, q=quit]: ").strip() or ".env"
    upload_env_file(vm, path)
    pause()


def submenu_upload_sf_key(vm: dict) -> None:
    clear_screen()
    default_path = os.environ.get("SF_KEY_PATH", "").strip() or "~/.ssh/sf_key"
    print_header(f"UPLOAD SOURCEFORGE SSH KEY ({default_path})", vm["instance"])
    if not require_vm_running(vm, "upload SF SSH key"):
        pause()
        return
    path = read_input(f"\nEnter path to SourceForge SSH private key [default: {default_path}, q=quit]: ").strip() or default_path
    upload_sf_key(vm, path)
    pause()


def submenu_watchdog(vm: dict) -> None:
    clear_screen()
    print_header("AUTO-IDLE SHUTDOWN WATCHDOG (30 MIN)", vm["instance"])
    if not require_vm_running(vm, "configure watchdog"):
        pause()
        return
    status = get_watchdog_status(vm)
    if status:
        print(f" Current Status:\n{status}\n")
    if read_input("\nDeploy / Refresh Auto-Idle Watchdog on VM now? [Y/n, default: Y, e=abort]: ").strip().lower() not in ("n", "no", "q"):
        deploy_watchdog(vm)
    pause()


def submenu_timezone(vm: dict) -> None:
    clear_screen()
    print_header("CHANGE VM TIMEZONE", vm["instance"])
    if not require_vm_running(vm, "configure timezone"):
        pause()
        return
    current_tz, current_time = get_vm_timezone(vm)
    tz_entries = get_timezone_presets()
    def_tz = default_timezone()
    print(f"\n   Current Timezone : {GREEN}{current_tz}{NC}\n   VM Local Time    : {CYAN}{current_time}{NC}\n")
    print(" Select Timezone Preset:")
    presets: dict[str, str] = {}
    for idx, tz_cfg in enumerate(tz_entries, 1):
        print(f"   {idx}) {tz_cfg['tz']:<19} ({tz_cfg['label']})")
        presets[str(idx)] = tz_cfg["tz"]
    custom_tz_idx = str(len(tz_entries) + 1)
    print(f"   {custom_tz_idx}) Custom Timezone (e.g. Asia/Tokyo, Europe/Berlin)")
    print_menu_footer()
    print_divider()

    choice = read_input(f" Select timezone [0-{custom_tz_idx}, q, default: 1 ({def_tz})]: ").strip() or "1"
    if choice == "0":
        return
    if choice == custom_tz_idx:
        target_tz = read_input(" Enter timezone (e.g. Asia/Tokyo or Europe/Berlin): ").strip()
    elif choice == "1":
        target_tz = presets.get("1", def_tz)
    else:
        target_tz = presets.get(choice, choice)
    if target_tz:
        set_vm_timezone(vm, target_tz)
    pause()


def submenu_gitcookies(vm: dict) -> None:
    clear_screen()
    print_header("GOOGLE SOURCE AUTHENTICATION (.gitcookies)", vm["instance"])
    if not require_vm_running(vm, "configure .gitcookies"):
        pause()
        return
    print(" Paste cookie content or full shell snippet below, then press Enter on a blank line:")
    lines: list[str] = []
    while True:
        try:
            line = input()
            if not line.strip() and lines:
                break
            lines.append(line)
        except (EOFError, KeyboardInterrupt):
            break
    data = "\n".join(lines).strip()
    if data:
        configure_gitcookies(vm, data)
    pause()


def run_tools_menu(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("VM ENVIRONMENT, BUILD TOOLS & ACCOUNT SETTINGS", f"VM: {vm['instance']} ({vm['zone']})")
        print(f" {BOLD}Build Environment & Dependencies:{NC}")
        print(f"   {GREEN}1){NC} Setup Host Environment & Dependencies (Java, ccache, watchdog)")
        print(f"   {GREEN}2){NC} Sync Secrets (.env -> ~/.build_env)")
        print(f"   {GREEN}3){NC} Upload SourceForge SSH Key (~/.ssh/sf_key)")
        print(f"   {GREEN}4){NC} Install / Restart 30-Min Auto-Idle Watchdog")
        print(f"\n {BOLD}Git & Locale Configuration:{NC}")
        print(f"   {GREEN}5){NC} Configure Dummy Git Identity")
        print(f"   {GREEN}6){NC} Configure Google Source Auth (.gitcookies)")
        print(f"   {GREEN}7){NC} Change VM Timezone (IST / UTC / Custom)")
        print(f"   {GREEN}8){NC} Test Telegram / Discord Notifications (.env)")
        print_menu_footer()
        print_divider()

        choice = read_input(" Select option [0-8, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice == "1":
            setup_environment(vm)
            pause()
        elif choice == "2":
            submenu_upload_env(vm)
        elif choice == "3":
            submenu_upload_sf_key(vm)
        elif choice == "4":
            submenu_watchdog(vm)
        elif choice == "5":
            clear_screen()
            print_header("CONFIGURE DUMMY GIT IDENTITY", vm["instance"])
            if require_vm_running(vm, "configure Git identity"):
                cur_n, cur_e = get_git_identity(vm)
                if cur_n or cur_e:
                    print(f" Current Identity: {cur_n} <{cur_e}>\n")
                name = read_input(" Enter Git user.name [default: Android Builder]: ").strip()
                email = read_input(" Enter Git user.email [default: random dummy]: ").strip()
                configure_dummy_git(vm, name, email)
            pause()
        elif choice == "6":
            submenu_gitcookies(vm)
        elif choice == "7":
            submenu_timezone(vm)
        elif choice == "8":
            from shared import notify
            clear_screen()
            print_header("TEST TELEGRAM / DISCORD NOTIFICATIONS", vm["instance"])
            notify.main(["--test"])
            pause()
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

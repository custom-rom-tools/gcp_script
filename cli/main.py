"""
GCP Build Farm CLI Dispatcher & Dashboard Router (cli/main.py)
Drives both the interactive build dashboard and the non-interactive CLI flags.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cli import base, services, builds, ops, storage, tools, cluster
from cli.base import (
    clear_screen, print_divider, print_section, print_status,
    is_interactive,
    CYAN, GREEN, YELLOW, RED, MAGENTA, WHITE, BOLD, NC,
    read_input, print_header,
)
from cli.services.vm import (
    get_active_vm, start_vm, stop_vm, restart_vm, get_vm_info, get_vm_state,
    check_gcloud_auth, login_gcloud,
)
from cli.cluster.vm import run_cluster_menu
from cli.builds import rom, recovery, kernel
from cli.ops import download, monitor, link
from cli.storage import disk, swap
from cli.tools import setup, auth, console
from cli.services.runner import dispatch_build

REPO_ROOT = Path(__file__).resolve().parent.parent


def reload_all():
    """Reload the CLI modules so edits are reflected without restarting."""
    for module in (
        base,
        services.vm, services.runner, services.disk, services.download,
        services.tool, services.monitor, services.link, services.swap,
        builds.rom, builds.recovery, builds.kernel,
        ops.download, ops.monitor, ops.link,
        storage.disk, storage.swap,
        tools.setup, tools.auth, tools.console,
        cluster.vm,
    ):
        importlib.reload(module)


def run_build_dashboard(vm: dict):
    """Main Build & Operations Dashboard interactive loop."""
    do_refresh = False
    while True:
        clear_screen()
        account = check_gcloud_auth(refresh=do_refresh) or "Not Authenticated"
        vm_state, _ = get_vm_state(vm, refresh=do_refresh)
        vm_running = (vm_state == "RUNNING")
        status_color = GREEN if vm_running else RED
        status_text = "ONLINE" if vm_running else "OFFLINE"
        do_refresh = False

        print_header("GCP BUILD & DOWNLOAD MANAGER")
        print_status("Account", account, GREEN)
        print_status("VM", f"{vm['instance']}  {vm['zone']}", GREEN)
        print_status("Disk", vm.get("general_disk", "gcp-general-disk"), CYAN)
        print_status("Status", status_text, status_color)
        print_divider()

        print_section("[BUILD TARGETS]")
        print(f"   {GREEN}1){NC} Android 16 ROMs")
        print(f"   {GREEN}2){NC} Android 17 ROMs")
        print(f"   {GREEN}3){NC} Recovery (/mnt/recovery)")
        print(f"   {GREEN}4){NC} Kernel (Standalone AnyKernel3, /mnt/kernel)")
        print()
        print_section("[DOWNLOADS TO MAC]")
        print(f"   {GREEN}5){NC} Download ROM (.zip)")
        print(f"   {GREEN}6){NC} Download Recovery (.img/.zip)")
        print(f"   {GREEN}7){NC} Download Kernel (.zip/.img)")
        print(f"   {GREEN}8){NC} Download Build Log (.log)")
        print()
        print_section("[MONITOR]")
        print(f"   {GREEN}9){NC} {GREEN}Live Build Progress (tmux){NC}")
        print(f"  {GREEN}10){NC} {WHITE}Build Status & Err\u200bor Logs{NC}")
        print(f"  {GREEN}11){NC} {RED}Stop Active Build{NC}")
        print(f"  {GREEN}12){NC} Live System Monitor (htop/top/net)")
        print()
        print_section("[VM MANAGEMENT]")
        print(f"  {GREEN}13){NC} {WHITE}VM Status & In\u200bfo{NC}")
        print(f"  {GREEN}14){NC} {GREEN}Start VM{NC}")
        print(f"  {GREEN}15){NC} {RED}Stop VM{NC}")
        print(f"  {GREEN}16){NC} {YELLOW}Restart VM{NC}")
        print(f"  {GREEN}17){NC} Disk Manager")
        print(f"  {GREEN}18){NC} Swap Manager")
        print(f"  {GREEN}19){NC} Machine Type Switcher")
        print(f"  {GREEN}20){NC} {GREEN}SSH Console{NC}")
        print()
        print_section("[TOOLS]")
        print(f"  {GREEN}21){NC} Setup & Tools")
        print(f"  {GREEN}22){NC} Upload Links (works while VM stopped)")
        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select option [0-22, r, q, default: r]: ").strip().lower() or "r"

        if choice in ("q", "quit", "exit"):
            print("Goodbye!")
            sys.exit(0)
        if choice in ("r", "reload", "refresh"):
            do_refresh = True
            from cli.services.vm import invalidate_vm_cache
            from cli.services.disk import invalidate_disk_cache
            invalidate_vm_cache(vm)
            invalidate_disk_cache(vm)
            reload_all()
            continue
        if choice == "1":
            rom.submenu_android_builds(vm, "16")
        elif choice == "2":
            rom.submenu_android_builds(vm, "17")
        elif choice == "3":
            recovery.submenu_recovery_builds(vm)
        elif choice == "4":
            kernel.submenu_kernel_builds(vm)
        elif choice == "5":
            download.submenu_download_rom(vm)
        elif choice == "6":
            download.submenu_download_recovery(vm)
        elif choice == "7":
            download.submenu_download_kernel(vm)
        elif choice == "8":
            download.submenu_download_log(vm)
        elif choice == "9":
            monitor.submenu_live_tmux(vm)
        elif choice == "10":
            monitor.submenu_build_status(vm)
        elif choice == "11":
            monitor.submenu_stop_build(vm)
        elif choice == "12":
            monitor.submenu_live_monitor(vm)
        elif choice == "13":
            monitor.submenu_vm_info(vm)
        elif choice == "14":
            clear_screen()
            start_vm(vm)
            base.pause()
        elif choice == "15":
            clear_screen()
            stop_vm(vm)
            base.pause()
        elif choice == "16":
            clear_screen()
            restart_vm(vm)
            base.pause()
        elif choice == "17":
            disk.submenu_disk_manager(vm)
        elif choice == "18":
            swap.submenu_swap_manager(vm)
        elif choice == "19":
            setup.submenu_machine_type(vm)
        elif choice == "20":
            console.submenu_ssh_console(vm)
        elif choice == "21":
            setup.run_tools_menu(vm)
        elif choice == "22":
            link.submenu_view_links(vm)
        elif choice == "0":
            new_vm = run_cluster_menu()
            if new_vm and new_vm.get("instance"):
                vm = new_vm
                from cli.services.vm import invalidate_vm_cache
                invalidate_vm_cache(vm)
        else:
            print(f"{RED}Invalid choice.{NC}")
            base.pause()


def _load_config(name: str) -> dict:
    try:
        return json.loads((REPO_ROOT / "configs" / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"Could not read configs/{name}: {exc}")


def _add_upload_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sf", action="store_true", help="Upload to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Skip SourceForge upload")
    parser.add_argument("--gofile", action="store_true", default=True,
                        help="Upload to Gofile.io (default)")
    parser.add_argument("--no-gofile", action="store_true", help="Skip Gofile.io upload")
    parser.add_argument("--shutdown", nargs="?", const="true", default="true",
                        help="Auto shutdown VM on completion (true/false)")
    parser.add_argument("--keep-alive", action="store_true",
                        help="Keep the VM running after the build")
    parser.add_argument("--format", action="store_true",
                        help="Format the target disk clean ext4 before building")
    parser.add_argument("--no-attach", action="store_true",
                        help="Do not attach to the tmux session after launch")


def _dispatch_options(args) -> dict:
    return {
        "sf_upload": False if args.no_sf else bool(args.sf),
        "gofile_upload": False if args.no_gofile else bool(args.gofile),
        "auto_shutdown": False if args.keep_alive else (str(args.shutdown).lower() != "false"),
        "format_disk": bool(args.format),
        "attach_live": False if args.no_attach else is_interactive(),
    }


def _cli_build(vm: dict):
    parser = argparse.ArgumentParser(prog="./gcp_menu.sh build")
    parser.add_argument("--rom", default="evox", help="ROM name (evox, lineage, lunaris)")
    parser.add_argument("--ver", "--version", default="16", help="Android version")
    parser.add_argument("--dev", "--device", default="RMX2170", help="Device code or 'all'")
    parser.add_argument("--type", "--variant", default=None, help="Build variant")
    parser.add_argument("--kernel-only", action="store_true",
                        help="Build only bootimage + dtboimage from the selected ROM source")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    rom_data = _load_config("rom.json")
    alias = {}
    for r_key, r_info in rom_data.items():
        alias[r_key.lower()] = r_key
        for a in r_info.get("aliases", []):
            alias[str(a).lower()] = r_key
    rom_name = alias.get(str(args.rom).lower(), str(args.rom).lower())
    if rom_name == "all" or "," in str(args.rom):
        version = str(args.ver)
        variant = args.type or "userdebug"
        dispatch_build(
            vm=vm, target_type="rom", name=str(args.rom), version=version,
            device=args.dev, variant=variant,
            rom_kernel_only=bool(args.kernel_only), **_dispatch_options(args),
        )
        return

    if rom_name not in rom_data:
        sys.exit(f"Unknown ROM '{args.rom}'. Choose from: {', '.join(rom_data)}, all")
    versions = rom_data[rom_name].get("versions", {})
    version = str(args.ver)
    if version not in versions:
        sys.exit(f"Unknown version '{version}' for {rom_name}. Choose from: {', '.join(versions)}")
    variant = args.type or rom_data[rom_name].get("default_variant", "userdebug")

    dispatch_build(
        vm=vm, target_type="rom", name=rom_name, version=version,
        device=args.dev, variant=variant,
        rom_kernel_only=bool(args.kernel_only), **_dispatch_options(args),
    )


def _cli_recovery(vm: dict):
    recovery_data = _load_config("recovery.json")
    default_flavor = next(iter(recovery_data), "ofrp")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh recovery")
    parser.add_argument("--flavor", "--recovery", default=default_flavor,
                        help=f"Recovery flavor: {', '.join(recovery_data)}, all")
    parser.add_argument("--dev", "--device", default="sm7125", help="Device code or 'all'")
    parser.add_argument("--type", "--variant", default=None, help="Build variant")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    alias = {}
    for r_key, r_info in recovery_data.items():
        alias[r_key.lower()] = r_key
        for a in r_info.get("aliases", []):
            alias[str(a).lower()] = r_key
    flavor = alias.get(str(args.flavor).lower(), str(args.flavor).lower())
    if flavor != "all" and flavor not in recovery_data:
        sys.exit(f"Unknown recovery flavor '{args.flavor}'. Choose from: {', '.join(recovery_data)}, all")
    cfg = recovery_data.get(flavor, recovery_data.get(default_flavor, {}))
    if not cfg:
        sys.exit("No recovery configuration found.")
    variant = args.type or cfg.get("default_variant", "eng")

    dispatch_build(
        vm=vm, target_type="recovery", name=flavor, device=args.dev,
        variant=variant, **_dispatch_options(args),
    )


def _cli_kernel(vm: dict):
    kernel_data = _load_config("kernel.json")
    default_kernel = next(iter(kernel_data), "atoll")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh kernel")
    parser.add_argument("--kernel", default=default_kernel, help="Kernel key from configs/kernel.json")
    parser.add_argument("--ver", "--version", default="16", help="Android version (16 or 17)")
    parser.add_argument("--dev", "--device", default="sm7125", help="Device tag (sm7125, RMX2170, RMX2061, RMX3081)")
    parser.add_argument("--flavor", "--kernel-flavor", default="custom",
                        help="Kernel flavor: ksu, sukisu, custom (both), stock, all")
    parser.add_argument("--type", "--variant", default="release", help="Build label (unused for standalone kernel)")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    kernel_key = str(args.kernel).lower()
    if kernel_key not in kernel_data:
        for k_key, k_info in kernel_data.items():
            if kernel_key in [str(a).lower() for a in k_info.get("aliases", [])]:
                kernel_key = k_key
                break
    kernel_cfg = kernel_data.get(kernel_key, {})
    versions = kernel_cfg.get("versions", {})
    version = str(args.ver)
    if version not in versions:
        sys.exit(f"Unknown kernel version '{version}'. Choose from: {', '.join(versions)}")
    variant = args.type or kernel_cfg.get("default_variant", "release")

    dispatch_build(
        vm=vm, target_type="kernel", name=kernel_key, version=version,
        device=args.dev, variant=variant,
        kernel_flavor=args.flavor, **_dispatch_options(args),
    )


def _print_help():
    print("Usage:")
    print("  ./gcp_menu.sh                         Interactive dashboard")
    print("  ./gcp_menu.sh build                   Build a ROM (defaults: evox/16/RMX2170)")
    print("  ./gcp_menu.sh recovery                Build a recovery (defaults: ofrp/sm7125)")
    print("  ./gcp_menu.sh kernel                  Build standalone kernel zip (defaults: A16/sm7125)")
    print("  ./gcp_menu.sh start | stop | restart | status")
    print("  ./gcp_menu.sh ssh                     Open an SSH shell on the VM")
    print("  ./gcp_menu.sh tmux                    Attach to the live build session")
    print("  ./gcp_menu.sh htop | top | net        Live process/network monitor")
    print("  ./gcp_menu.sh vms                     Switch active VM")
    print("  ./gcp_menu.sh download-rom|recovery|kernel|log [--all | --pick 1,3]")
    print("  ./gcp_menu.sh create-disk [name] [size]")
    print("  ./gcp_menu.sh delete-disk [name]")
    print("  ./gcp_menu.sh attach-disk | detach-disk [name]")
    print("  ./gcp_menu.sh swap | swap-create [size] [path] | swap-off")
    print("  ./gcp_menu.sh links                   Show upload links")
    print("  ./gcp_menu.sh setup                   Run VM environment setup")
    print("  ./gcp_menu.sh machine-type [type]")
    print("  ./gcp_menu.sh format-disk <disk_name>")
    print("  ./gcp_menu.sh info                    Farm specifications")
    print("  ./gcp_menu.sh stop-build | log-errors")


def main():
    """Entrypoint for both the interactive menu and headless CLI flags."""
    if len(sys.argv) == 1:
        active_vm = run_cluster_menu()
        if active_vm and active_vm.get("instance"):
            run_build_dashboard(active_vm)
        return

    if sys.argv[1].lower() in ("-h", "--help", "help"):
        _print_help()
        return

    command = sys.argv[1].lower()
    vm = get_active_vm()

    if command in ("cluster", "menu-cluster", "vms", "switch-vm", "select-vm"):
        chosen = run_cluster_menu()
        if chosen and chosen.get("instance"):
            print(f">>> Selected VM: {chosen['instance']} {chosen['zone']}")

    elif command in ("build", "build-rom"):
        _cli_build(vm)

    elif command in ("recovery", "build-recovery"):
        _cli_recovery(vm)

    elif command in ("kernel", "build-kernel"):
        _cli_kernel(vm)

    elif command == "start":
        start_vm(vm)
    elif command == "stop":
        stop_vm(vm)
    elif command in ("restart", "reboot"):
        restart_vm(vm)
    elif command == "status":
        info = get_vm_info(vm, refresh=True)
        status, ip = get_vm_state(vm)
        if info:
            print(f"Name         : {info.get('name')}")
            print(f"Status       : {info.get('status')}")
            print(f"External IP  : {ip or 'none'}")
            print(f"Machine Type : {(info.get('machineType', '') or '').rstrip('/').split('/')[-1]}")
            print(f"Zone         : {(info.get('zone', '') or '').rstrip('/').split('/')[-1]}")
            print(f"Project      : {vm.get('project', '')}")
        else:
            print(f"Could not query VM status for {vm['instance']} (state: {status}).")

    elif command in ("login", "auth"):
        login_gcloud()

    elif command in ("info", "specs"):
        from cli.ops.monitor import show_farm_specs
        show_farm_specs(vm)

    elif command == "ssh":
        from cli.ops.monitor import require_vm_running
        if require_vm_running(vm, "open an SSH console"):
            from cli.services.vm import vm_exec_tty
            vm_exec_tty(vm, "bash -l")

    elif command in ("htop", "top", "net", "netspeed", "net-speed"):
        from cli.ops.monitor import require_vm_running, _net_speed_cmd
        if require_vm_running(vm, "monitor processes"):
            from cli.services.vm import vm_exec_tty
            if command == "htop":
                vm_exec_tty(vm, "htop")
            elif command == "top":
                vm_exec_tty(vm, "top")
            else:
                vm_exec_tty(vm, _net_speed_cmd())

    elif command in ("monitor",):
        monitor.submenu_live_monitor(vm)

    elif command in ("logs", "log", "status-build", "build-status"):
        monitor.submenu_build_status(vm)

    elif command == "create-disk":
        from cli.services.disk import create_and_attach_disk
        if len(sys.argv) > 2:
            disk_name = sys.argv[2]
        else:
            in_name = read_input("Enter disk name [default: gcp-general-disk]: ").strip()
            disk_name = in_name or "gcp-general-disk"
        if len(sys.argv) > 3 and sys.argv[3].isdigit():
            size = int(sys.argv[3])
        else:
            in_size = read_input("Enter disk size in GB [default: 500]: ").strip()
            size = int(in_size) if in_size.isdigit() and int(in_size) > 0 else 500
        description = sys.argv[4] if len(sys.argv) > 4 else "General build storage"
        create_and_attach_disk(vm, disk_name, size, description)

    elif command == "delete-disk":
        from cli.services.disk import delete_disk_action
        delete_disk_action(vm, sys.argv[2] if len(sys.argv) > 2 else "")

    elif command in ("attach-disk", "detach-disk", "mount-disk", "mount"):
        from cli.services.disk import attach_disk_action, detach_disk_action, mount_disk_action
        target = sys.argv[2] if len(sys.argv) > 2 else ""
        if command == "attach-disk":
            attach_disk_action(vm, target)
        elif command == "detach-disk":
            detach_disk_action(vm, target)
        else:
            mp = sys.argv[3] if len(sys.argv) > 3 else ""
            mount_disk_action(vm, target, mp)

    elif command in ("swap", "swap-menu"):
        swap.submenu_swap_manager(vm)

    elif command == "swap-create":
        from cli.services.swap import create_swap
        size = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 16
        path = sys.argv[3] if len(sys.argv) > 3 else "/mnt/rom/swapfile"
        mount = path.rsplit("/", 1)[0] or "/"
        create_swap(vm, mount, size)

    elif command in ("swap-off", "swapoff"):
        from cli.services.swap import disable_all_swap
        disable_all_swap(vm)

    elif command == "setup":
        from cli.services.tool import setup_environment
        setup_environment(vm)

    elif command in ("watchdog", "deploy-watchdog"):
        from cli.services.tool import deploy_watchdog
        deploy_watchdog(vm)

    elif command in ("upload-env", "env"):
        from cli.services.tool import upload_env_file
        upload_env_file(vm, sys.argv[2] if len(sys.argv) > 2 else ".env")

    elif command in ("upload-key", "key"):
        from cli.services.tool import upload_sf_key
        upload_sf_key(vm, sys.argv[2] if len(sys.argv) > 2 else "~/.ssh/crave_sf")

    elif command in ("git-config", "dummy-git"):
        from cli.services.tool import configure_dummy_git
        configure_dummy_git(vm)

    elif command in ("timezone", "tz"):
        from cli.services.tool import set_vm_timezone
        set_vm_timezone(vm, sys.argv[2] if len(sys.argv) > 2 else "Asia/Kolkata")

    elif command in ("machine-type", "type"):
        from cli.tools.setup import submenu_machine_type
        from cli.services.vm import set_machine_type
        if len(sys.argv) > 2:
            target = sys.argv[2]
            if target.lower() == "cheapest":
                target = "t2d-standard-16"
            elif target.lower() == "fastest":
                target = "c2d-standard-16"
            set_machine_type(vm, target)
        else:
            submenu_machine_type(vm)

    elif command == "format-disk":
        from cli.services.disk import format_disk_action
        if len(sys.argv) < 3:
            sys.exit("Usage: ./gcp_menu.sh format-disk <disk_name>")
        format_disk_action(vm, sys.argv[2], auto_yes=True)

    elif command in ("links", "urls", "upload-links"):
        from cli.services.link import sync_links_from_vm
        links = sync_links_from_vm(vm)
        if not links:
            print("No upload links recorded yet.")
        for line in links:
            print(line)

    elif command in ("tmux", "attach"):
        from cli.services.runner import attach_tmux_session
        attach_tmux_session(vm)

    elif command in ("log-errors", "errors", "scan"):
        from cli.services.monitor import scan_log_for_errors
        scan_log_for_errors(vm)

    elif command in ("stop-build", "kill", "cancel-build"):
        from cli.services.monitor import stop_active_build
        stop_active_build(vm)

    elif command in ("download-rom", "download-recovery", "download-kernel", "download-log"):
        from cli.services.download import download_artifacts
        artifact = command.rsplit("-", 1)[-1]
        selection = None
        rest = sys.argv[2:]
        for index, arg in enumerate(rest):
            if arg == "--all":
                selection = "all"
            elif arg.startswith("--pick="):
                selection = arg.split("=", 1)[1]
            elif arg == "--pick":
                if index + 1 >= len(rest):
                    sys.exit("Usage: ./gcp_menu.sh download-rom [--all | --pick 1,3]")
                selection = rest[index + 1]
        download_artifacts(vm, artifact, selection=selection)

    else:
        print(f"Unknown command '{command}'.")
        print("Run './gcp_menu.sh --help' or './gcp_menu.sh' for the interactive menu.")
        sys.exit(1)


def _run_cli() -> int:
    """Run the CLI and turn Ctrl+C into a clean terminal exit."""
    try:
        main()
    except KeyboardInterrupt:
        base.restore_local_terminal()
        print("\nInterrupted. Exiting gcp_script.", flush=True)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(_run_cli())

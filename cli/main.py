#!/usr/bin/env python3
"""
GCP Build Farm Control Panel (cli/main.py)
Main interactive dashboard and headless CLI entrypoint for ROM, recovery, and kernel builds.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli import targets as cli_targets  # noqa: E402
from cli.infra import (  # noqa: E402
    billing,
    disk,
    download,
    gcloud,
    link,
    monitor,
    runner,
    ssh,
    swap,
    tool,
    vm as vm_svc,
)
from cli.targets import android as target_android  # noqa: E402
from cli.targets import kernel as target_kernel  # noqa: E402
from cli.targets import linux as target_linux  # noqa: E402
from cli.targets import port_rom as target_port_rom  # noqa: E402
from cli.targets import recovery as target_recovery  # noqa: E402
from cli.ui import (  # noqa: E402
    ops_menu,
    prompts,
    setup_menu,
    storage_menu,
    vm_menu,
)
from shared import config as shared_config  # noqa: E402
from shared import log_clean as shared_log_clean  # noqa: E402


def reload_all() -> None:
    """Reload every CLI and shared module after user-requested refresh ('r')."""
    for module in (
        shared_config, shared_log_clean,
        gcloud, ssh, vm_svc, disk, swap, monitor, download, link, billing, tool, runner,
        prompts, target_android, target_port_rom, target_linux, target_kernel, target_recovery,
        cli_targets, vm_menu, storage_menu, ops_menu, setup_menu,
    ):
        importlib.reload(module)


def _rom_versions() -> list[str]:
    """Android ROM versions available across every ROM in configs/rom.json."""
    versions: set[str] = set()
    for cfg in shared_config.load_config("rom").values():
        versions.update(str(v) for v in (cfg.get("versions") or {}))
    return sorted(versions, key=lambda v: (not v.isdigit(), int(v) if v.isdigit() else 0, v))


def run_build_dashboard(vm: dict) -> None:
    """Main Build & Operations Dashboard interactive loop."""
    do_refresh = False
    while True:
        rom_versions = _rom_versions()
        rom_v1 = rom_versions[0] if rom_versions else ""
        rom_v2 = rom_versions[1] if len(rom_versions) > 1 else ""
        linux_names = " / ".join(
            str(cfg["name"]) for cfg in shared_config.load_config("linux").values()
        )
        prompts.clear_screen()
        prompts.print_header("GCP BUILD & DOWNLOAD MANAGER")
        print(f" {prompts.CYAN}Checking VM status...{prompts.NC}", flush=True)
        account = gcloud.check_gcloud_auth(refresh=do_refresh) or "Not Authenticated"
        vm_state, _ = ssh.get_vm_state(vm, refresh=do_refresh)
        vm_running = vm_state == "RUNNING"
        status_color = prompts.GREEN if vm_running else prompts.RED
        status_text = "ONLINE" if vm_running else "OFFLINE"
        do_refresh = False

        prompts.clear_screen()
        prompts.print_header("GCP BUILD & DOWNLOAD MANAGER")
        prompts.print_status("Account", account, prompts.GREEN)
        prompts.print_status("VM", f"{vm['instance']}  {vm['zone']}", prompts.GREEN)
        prompts.print_status("Disk", vm.get("general_disk", disk.GENERAL_DISK), prompts.CYAN)
        prompts.print_status("Status", status_text, status_color)
        prompts.print_divider()

        prompts.print_section("[BUILD TARGETS]")
        if rom_v1:
            print(f"   {prompts.GREEN}1){prompts.NC} Android {rom_v1} ROMs")
        if rom_v2:
            print(f"   {prompts.GREEN}2){prompts.NC} Android {rom_v2} ROMs")
        print(f"   {prompts.GREEN}3){prompts.NC} Port ROMs")
        print(f"   {prompts.GREEN}4){prompts.NC} Recovery")
        print(f"   {prompts.GREEN}5){prompts.NC} Kernel")
        print(f"   {prompts.GREEN}6){prompts.NC} Linux OS")
        print()
        prompts.print_section("[DOWNLOADS]")
        print(f"   {prompts.GREEN}7){prompts.NC} Download Build Log (.log)")
        print()
        prompts.print_section("[MONITOR]")
        print(f"   {prompts.GREEN}8){prompts.NC} {prompts.GREEN}Live Build Progress (tmux){prompts.NC}")
        print(f"   {prompts.GREEN}9){prompts.NC} Build Status & Error Logs")
        print(f"  {prompts.GREEN}10){prompts.NC} {prompts.RED}Stop Active Build{prompts.NC}")
        print(f"  {prompts.GREEN}11){prompts.NC} Live System Monitor (htop/top/net)")
        print()
        prompts.print_section("[VM MANAGEMENT]")
        print(f"  {prompts.GREEN}12){prompts.NC} VM Status & Info")
        print(f"  {prompts.GREEN}13){prompts.NC} {prompts.GREEN}Start VM{prompts.NC}")
        print(f"  {prompts.GREEN}14){prompts.NC} {prompts.RED}Stop VM{prompts.NC}")
        print(f"  {prompts.GREEN}15){prompts.NC} {prompts.YELLOW}Restart VM{prompts.NC}")
        print(f"  {prompts.GREEN}16){prompts.NC} Disk Manager")
        print(f"  {prompts.GREEN}17){prompts.NC} Swap Manager")
        print(f"  {prompts.GREEN}18){prompts.NC} Machine Type Switcher")
        print(f"  {prompts.GREEN}19){prompts.NC} {prompts.GREEN}SSH Console{prompts.NC}")
        print()
        prompts.print_section("[TOOLS]")
        print(f"  {prompts.GREEN}20){prompts.NC} Setup & Tools")
        print(f"  {prompts.GREEN}21){prompts.NC} Download Links (works while VM stopped)")
        prompts.print_menu_footer(show_reload=True)
        prompts.print_divider()

        choice = prompts.read_input(" Select option [0-21, r, q, default: r]: ").strip().lower() or "r"
        if choice in ("q", "quit", "exit"):
            print("Goodbye!")
            sys.exit(0)
        if choice in ("r", "reload", "refresh"):
            do_refresh = True
            gcloud.invalidate_vm_cache(vm)
            disk.invalidate_disk_cache(vm)
            reload_all()
            continue

        actions = {
            "3": lambda: target_port_rom.submenu_port_rom_builds(vm),
            "4": lambda: target_recovery.submenu_recovery_builds(vm),
            "5": lambda: target_kernel.submenu_kernel_builds(vm),
            "6": lambda: target_linux.submenu_linux_builds(vm),
            "7": lambda: ops_menu.submenu_download_log(vm),
            "8": lambda: ops_menu.submenu_live_tmux(vm),
            "9": lambda: ops_menu.submenu_build_status(vm),
            "10": lambda: ops_menu.submenu_stop_build(vm),
            "11": lambda: ops_menu.submenu_live_monitor(vm),
            "12": lambda: ops_menu.submenu_vm_info(vm),
            "16": lambda: storage_menu.submenu_disk_manager(vm),
            "17": lambda: storage_menu.submenu_swap_manager(vm),
            "18": lambda: vm_menu.submenu_machine_type(vm),
            "19": lambda: ops_menu.submenu_ssh_console(vm),
            "20": lambda: setup_menu.run_tools_menu(vm),
            "21": lambda: ops_menu.submenu_upload_links(vm),
        }
        if rom_v1:
            actions["1"] = lambda v=rom_v1: target_android.submenu_android_builds(vm, v)
        if rom_v2:
            actions["2"] = lambda v=rom_v2: target_android.submenu_android_builds(vm, v)
        if choice in actions:
            actions[choice]()
        elif choice in ("13", "14", "15"):
            prompts.clear_screen()
            {"13": vm_svc.start_vm, "14": vm_svc.stop_vm, "15": vm_svc.restart_vm}[choice](vm)
            prompts.pause()
        elif choice == "0":
            new_vm = vm_menu.run_cluster_menu()
            if new_vm and new_vm.get("instance"):
                vm = new_vm
                gcloud.invalidate_vm_cache(vm)
        else:
            print(f"{prompts.RED}Invalid choice.{prompts.NC}")
            prompts.pause()


def _print_help() -> None:
    print("Usage:")
    print("  ./gcp_menu.sh                         Interactive dashboard")
    print("  ./gcp_menu.sh build                   Build a ROM (defaults from configs/rom.json)")
    print("  ./gcp_menu.sh port-rom                Port OEM ROM (configs/port_rom.json)")
    print("  ./gcp_menu.sh recovery                Build a recovery (configs/recovery.json)")
    print("  ./gcp_menu.sh kernel                  Build standalone kernel zip (configs/kernel.json)")
    linux_targets = ", ".join(shared_config.load_config("linux"))
    print(f"  ./gcp_menu.sh linux                   Build Linux OS ({linux_targets} / all)")
    print("  ./gcp_menu.sh start | stop | restart | status")
    print("  ./gcp_menu.sh ssh                     Open an SSH shell on the VM")
    print("  ./gcp_menu.sh tmux                    Attach to the live build session")
    print("  ./gcp_menu.sh htop | top | net        Live process/network monitor")
    print("  ./gcp_menu.sh vms                     Switch active VM")
    print("  ./gcp_menu.sh download-rom|port-rom|recovery|kernel|linux|log [--all | --pick 1,3]")
    print("  ./gcp_menu.sh create-disk [name] [size]")
    print("  ./gcp_menu.sh delete-disk [name]")
    print("  ./gcp_menu.sh attach-disk | detach-disk [name]")
    print("  ./gcp_menu.sh swap | swap-create [size] [path] | swap-off")
    print("  ./gcp_menu.sh links                   Show upload links")
    print("  ./gcp_menu.sh setup                   Run VM environment setup")
    print("  ./gcp_menu.sh upload-env | upload-key | test-notify")
    print("  ./gcp_menu.sh machine-type [type]")
    print("  ./gcp_menu.sh format-disk <disk_name>")
    print("  ./gcp_menu.sh info                    Farm specifications")
    print("  ./gcp_menu.sh stop-build | log-errors")


def main() -> None:
    """Entrypoint for both interactive menu and headless CLI flags."""
    gcloud.load_local_env()

    if len(sys.argv) == 1:
        active_vm = vm_menu.run_cluster_menu()
        if active_vm and active_vm.get("instance"):
            run_build_dashboard(active_vm)
        return

    if sys.argv[1].lower() in ("-h", "--help", "help"):
        _print_help()
        return

    command = sys.argv[1].lower()
    if command in ("test-notify", "notify-test", "notify"):
        from shared import notify
        sys.exit(notify.main(["--test"]))

    if command in ("login", "auth"):
        gcloud.login_gcloud()
        return

    if command in ("post-tg", "tg-post", "post"):
        from cli.ui import tg_post
        tg_post.submenu_tg_post()
        return

    vm = vm_svc.get_active_vm()

    if command in ("cluster", "menu-cluster", "vms", "switch-vm", "select-vm"):
        chosen = vm_menu.run_cluster_menu()
        if chosen and chosen.get("instance"):
            print(f">>> Selected VM: {chosen['instance']} {chosen['zone']}")
        return

    if not vm or not vm.get("instance"):
        print(">>> No active VM configured/selected. Run './gcp_menu.sh vms' or add a VM preset first.")
        sys.exit(1)

    if cli_targets.dispatch_cli_target(command, vm):
        return
    elif command == "start":
        vm_svc.start_vm(vm)
    elif command == "stop":
        vm_svc.stop_vm(vm)
    elif command in ("restart", "reboot"):
        vm_svc.restart_vm(vm)
    elif command == "status":
        info = vm_svc.get_vm_info(vm, refresh=True)
        status, ip = ssh.get_vm_state(vm)
        if info:
            print(f"Name         : {info.get('name')}")
            print(f"Status       : {info.get('status')}")
            print(f"External IP  : {ip or 'none'}")
            print(f"Machine Type : {(info.get('machineType', '') or '').rstrip('/').split('/')[-1]}")
            print(f"Zone         : {(info.get('zone', '') or '').rstrip('/').split('/')[-1]}")
            print(f"Project      : {vm.get('project', '')}")
        else:
            print(f"Could not query VM status for {vm['instance']} (state: {status}).")
    elif command in ("info", "specs"):
        ops_menu.show_farm_specs(vm)
    elif command == "ssh":
        if ops_menu.require_vm_running(vm, "open an SSH console"):
            ssh.vm_exec_tty(vm, "bash -l")
    elif command in ("htop", "top", "net", "netspeed", "net-speed"):
        if ops_menu.require_vm_running(vm, "monitor processes"):
            ssh.vm_exec_tty(vm, "htop" if command == "htop" else ("top" if command == "top" else ops_menu._net_speed_cmd()))
    elif command == "monitor":
        ops_menu.submenu_live_monitor(vm)
    elif command in ("logs", "log", "status-build", "build-status"):
        ops_menu.submenu_build_status(vm)
    elif command == "create-disk":
        def_disk = disk.GENERAL_DISK
        def_size = disk.DISK_PRESETS["general"]["size_gb"]
        disk_name = sys.argv[2] if len(sys.argv) > 2 else (prompts.read_input(f"Enter disk name [default: {def_disk}]: ").strip() or def_disk)
        if len(sys.argv) > 3:
            if not sys.argv[3].isdigit() or int(sys.argv[3]) <= 0:
                print(f"Invalid disk size '{sys.argv[3]}': expected a positive number (GB).")
                sys.exit(1)
            size = int(sys.argv[3])
        else:
            in_sz = prompts.read_input(f"Enter disk size in GB [default: {def_size}]: ").strip()
            size = int(in_sz) if in_sz.isdigit() and int(in_sz) > 0 else def_size
        storage_menu.create_disk_action(vm, disk_name, size, sys.argv[4] if len(sys.argv) > 4 else "General build storage")
    elif command == "delete-disk":
        storage_menu.delete_disk_action(vm, sys.argv[2] if len(sys.argv) > 2 else "")
    elif command in ("attach-disk", "detach-disk", "mount-disk", "mount"):
        target = sys.argv[2] if len(sys.argv) > 2 else ""
        if command == "attach-disk":
            storage_menu.attach_disk_action(vm, target)
        elif command == "detach-disk":
            storage_menu.detach_disk_action(vm, target)
        else:
            storage_menu.mount_disk_action(vm, target, sys.argv[3] if len(sys.argv) > 3 else "")
    elif command in ("swap", "swap-menu"):
        storage_menu.submenu_swap_manager(vm)
    elif command == "swap-create":
        if len(sys.argv) > 2:
            if not sys.argv[2].isdigit() or int(sys.argv[2]) <= 0:
                print(f"Invalid swap size '{sys.argv[2]}': expected a positive number (GB).")
                sys.exit(1)
            size = int(sys.argv[2])
        else:
            size = 16
        mount = (sys.argv[3].rsplit("/", 1)[0] or "/") if len(sys.argv) > 3 else disk.MOUNT_POINTS["rom"]
        swap.create_swap(vm, size_gb=size, target_dir=mount)
    elif command in ("swap-off", "swapoff"):
        swap.disable_all_swap(vm)
    elif command == "setup":
        tool.setup_environment(vm)
    elif command in ("watchdog", "deploy-watchdog"):
        tool.deploy_watchdog(vm)
    elif command in ("upload-env", "env"):
        tool.upload_env_file(vm, sys.argv[2] if len(sys.argv) > 2 else ".env")
    elif command in ("upload-key", "key"):
        default_key = os.environ.get("SF_KEY_PATH", "").strip() or "~/.ssh/sf_key"
        tool.upload_sf_key(vm, sys.argv[2] if len(sys.argv) > 2 else default_key)
    elif command in ("git-config", "dummy-git"):
        tool.configure_dummy_git(vm)
    elif command in ("timezone", "tz"):
        tool.set_vm_timezone(vm, sys.argv[2] if len(sys.argv) > 2 else tool.default_timezone())
    elif command in ("machine-type", "type"):
        if len(sys.argv) > 2:
            aliases = {"cheapest": vm_svc.DEFAULT_MACHINE_TYPE, "fastest": vm_svc.MACHINE_TYPES[0]}
            for m in vm_svc.MACHINE_TYPES:
                if "16" in m and ("c2d" in m or "Fastest" in str(vm_svc.MACHINE_TYPE_DETAILS.get(m, ""))):
                    aliases["fastest"] = m
                    break
            vm_svc.set_machine_type(vm, aliases.get(sys.argv[2].lower(), sys.argv[2]))
        else:
            vm_menu.submenu_machine_type(vm)
    elif command == "format-disk":
        if len(sys.argv) < 3:
            sys.exit("Usage: ./gcp_menu.sh format-disk <disk_name>")
        storage_menu.format_disk_action(vm, sys.argv[2], auto_yes=True)
    elif command in ("links", "urls", "upload-links"):
        links = link.sync_links_from_vm(vm)
        print("\n".join(links) if links else "No upload links recorded yet.")
    elif command in ("tmux", "attach"):
        runner.attach_tmux_session(vm)
    elif command in ("log-errors", "errors", "scan"):
        monitor.scan_log_for_errors(vm)
    elif command in ("stop-build", "kill", "cancel-build"):
        monitor.stop_active_build(vm)
    elif command in ("download-rom", "download-port-rom", "download-recovery", "download-kernel", "download-linux", "download-log"):
        if command == "download-linux":
            os_filter = ""
            rest = sys.argv[2:]
            for idx, arg in enumerate(rest):
                if arg in ("--os", "--target") and idx + 1 < len(rest):
                    os_filter = rest[idx + 1].lower()
            linux_config = shared_config.load_config("linux")
            try:
                linux_target = shared_config.resolve_entry(linux_config, os_filter, "Linux OS")
            except KeyError:
                linux_target = ""
            candidate = f"linux-{linux_target}"
            artifact = candidate if candidate in target_linux.DOWNLOAD_SPECS else "linux"
        elif command == "download-port-rom":
            artifact = "port_rom"
        else:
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
        ops_menu.download_artifacts(vm, artifact, selection=selection)
    else:
        print(f"Unknown command '{command}'.")
        print("Run './gcp_menu.sh --help' or './gcp_menu.sh' for the interactive menu.")
        sys.exit(1)


def _run_cli() -> int:
    try:
        main()
    except KeyboardInterrupt:
        prompts.restore_local_terminal()
        print("\nInterrupted. Exiting gcp_script.", flush=True)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(_run_cli())

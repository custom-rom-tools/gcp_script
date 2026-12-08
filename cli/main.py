#!/usr/bin/env python3
"""
GCP Build Farm Control Panel (cli/main.py)
Main interactive dashboard and headless CLI entrypoint for ROM, recovery, and kernel builds.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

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
from cli.ui import (  # noqa: E402
    build_menu,
    ops_menu,
    prompts,
    setup_menu,
    storage_menu,
    vm_menu,
)
from shared import config as shared_config  # noqa: E402
from shared.config import load_config, resolve_entry  # noqa: E402


def reload_all() -> None:
    """Reload every CLI and shared module after user-requested refresh ('r')."""
    for module in (
        shared_config,
        gcloud, ssh, vm_svc, disk, swap, monitor, download, link, billing, tool, runner,
        prompts, build_menu, vm_menu, storage_menu, ops_menu, setup_menu,
    ):
        importlib.reload(module)


def run_build_dashboard(vm: dict) -> None:
    """Main Build & Operations Dashboard interactive loop."""
    do_refresh = False
    while True:
        prompts.clear_screen()
        account = gcloud.check_gcloud_auth(refresh=do_refresh) or "Not Authenticated"
        vm_state, _ = ssh.get_vm_state(vm, refresh=do_refresh)
        vm_running = vm_state == "RUNNING"
        status_color = prompts.GREEN if vm_running else prompts.RED
        status_text = "ONLINE" if vm_running else "OFFLINE"
        do_refresh = False

        prompts.print_header("GCP BUILD & DOWNLOAD MANAGER")
        prompts.print_status("Account", account, prompts.GREEN)
        prompts.print_status("VM", f"{vm['instance']}  {vm['zone']}", prompts.GREEN)
        prompts.print_status("Disk", vm.get("general_disk", "gcp-general-disk"), prompts.CYAN)
        prompts.print_status("Status", status_text, status_color)
        prompts.print_divider()

        prompts.print_section("[BUILD TARGETS]")
        print(f"   {prompts.GREEN}1){prompts.NC} Android 16 ROMs")
        print(f"   {prompts.GREEN}2){prompts.NC} Android 17 ROMs")
        print(f"   {prompts.GREEN}3){prompts.NC} Port ROMs (A16 OEM Kitchen, /mnt/port-rom)")
        print(f"   {prompts.GREEN}4){prompts.NC} Recovery (/mnt/recovery)")
        print(f"   {prompts.GREEN}5){prompts.NC} Kernel (Standalone AnyKernel3, /mnt/kernel)")
        print(f"   {prompts.GREEN}6){prompts.NC} Linux OS (Ubuntu Touch / Sailfish OS, /mnt/port)")
        print()
        prompts.print_section("[DOWNLOADS TO MAC]")
        print(f"   {prompts.GREEN}7){prompts.NC} Download ROM (.zip)")
        print(f"   {prompts.GREEN}8){prompts.NC} Download Port ROM (.zip)")
        print(f"   {prompts.GREEN}9){prompts.NC} Download Recovery (.img/.zip)")
        print(f"  {prompts.GREEN}10){prompts.NC} Download Kernel (.zip/.img)")
        print(f"  {prompts.GREEN}11){prompts.NC} Download Linux OS (Ubuntu Touch / Sailfish OS)")
        print(f"  {prompts.GREEN}12){prompts.NC} Download Build Log (.log)")
        print()
        prompts.print_section("[MONITOR]")
        print(f"  {prompts.GREEN}13){prompts.NC} {prompts.GREEN}Live Build Progress (tmux){prompts.NC}")
        print(f"  {prompts.GREEN}14){prompts.NC} {prompts.WHITE}Build Status & Error Logs{prompts.NC}")
        print(f"  {prompts.GREEN}15){prompts.NC} {prompts.RED}Stop Active Build{prompts.NC}")
        print(f"  {prompts.GREEN}16){prompts.NC} Live System Monitor (htop/top/net)")
        print()
        prompts.print_section("[VM MANAGEMENT]")
        print(f"  {prompts.GREEN}17){prompts.NC} {prompts.WHITE}VM Status & Info{prompts.NC}")
        print(f"  {prompts.GREEN}18){prompts.NC} {prompts.GREEN}Start VM{prompts.NC}")
        print(f"  {prompts.GREEN}19){prompts.NC} {prompts.RED}Stop VM{prompts.NC}")
        print(f"  {prompts.GREEN}20){prompts.NC} {prompts.YELLOW}Restart VM{prompts.NC}")
        print(f"  {prompts.GREEN}21){prompts.NC} Disk Manager")
        print(f"  {prompts.GREEN}22){prompts.NC} Swap Manager")
        print(f"  {prompts.GREEN}23){prompts.NC} Machine Type Switcher")
        print(f"  {prompts.GREEN}24){prompts.NC} {prompts.GREEN}SSH Console{prompts.NC}")
        print()
        prompts.print_section("[TOOLS]")
        print(f"  {prompts.GREEN}25){prompts.NC} Setup & Tools")
        print(f"  {prompts.GREEN}26){prompts.NC} Upload Links (works while VM stopped)")
        print()
        print(f"   {prompts.CYAN}0){prompts.NC} Back")
        print(f"   {prompts.YELLOW}r){prompts.NC} Reload")
        print(f"   {prompts.RED}q){prompts.NC} Quit")
        prompts.print_divider()

        choice = prompts.read_input(" Select option [0-26, r, q, default: r]: ").strip().lower() or "r"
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
            "1": lambda: build_menu.submenu_android_builds(vm, "16"),
            "2": lambda: build_menu.submenu_android_builds(vm, "17"),
            "3": lambda: build_menu.submenu_oem_port_builds(vm),
            "4": lambda: build_menu.submenu_recovery_builds(vm),
            "5": lambda: build_menu.submenu_kernel_builds(vm),
            "6": lambda: build_menu.submenu_port_builds(vm),
            "7": lambda: ops_menu.submenu_download_rom(vm),
            "8": lambda: ops_menu.submenu_download_port_rom(vm),
            "9": lambda: ops_menu.submenu_download_recovery(vm),
            "10": lambda: ops_menu.submenu_download_kernel(vm),
            "11": lambda: ops_menu.submenu_download_linux(vm),
            "12": lambda: ops_menu.submenu_download_log(vm),
            "13": lambda: ops_menu.submenu_live_tmux(vm),
            "14": lambda: ops_menu.submenu_build_status(vm),
            "15": lambda: ops_menu.submenu_stop_build(vm),
            "16": lambda: ops_menu.submenu_live_monitor(vm),
            "17": lambda: ops_menu.submenu_vm_info(vm),
            "21": lambda: storage_menu.submenu_disk_manager(vm),
            "22": lambda: storage_menu.submenu_swap_manager(vm),
            "23": lambda: vm_menu.submenu_machine_type(vm),
            "24": lambda: ops_menu.submenu_ssh_console(vm),
            "25": lambda: setup_menu.run_tools_menu(vm),
            "26": lambda: ops_menu.submenu_upload_links(vm),
        }
        if choice in actions:
            actions[choice]()
        elif choice in ("18", "19", "20"):
            prompts.clear_screen()
            {"18": vm_svc.start_vm, "19": vm_svc.stop_vm, "20": vm_svc.restart_vm}[choice](vm)
            prompts.pause()
        elif choice == "0":
            new_vm = vm_menu.run_cluster_menu()
            if new_vm and new_vm.get("instance"):
                vm = new_vm
                gcloud.invalidate_vm_cache(vm)
        else:
            print(f"{prompts.RED}Invalid choice.{prompts.NC}")
            prompts.pause()


def _add_upload_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sf", action="store_true", help="Upload to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Do not upload to SourceForge")
    parser.add_argument("--gofile", action="store_true", default=True, help="Upload to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true", help="Do not upload to Gofile.io")
    parser.add_argument("--shutdown", action="store_true", help="Power off VM when done")
    parser.add_argument("--no-shutdown", action="store_true", help="Keep VM alive when done")
    parser.add_argument("--format", action="store_true", help="Wipe and format disk before starting")
    parser.add_argument("--detach", action="store_true", help="Launch build without attaching live tmux")


def _dispatch_options(args: argparse.Namespace) -> dict:
    return {
        "sf_upload": bool(args.sf) and not args.no_sf,
        "gofile_upload": not bool(args.no_gofile),
        "auto_shutdown": bool(args.shutdown) and not args.no_shutdown,
        "format_disk": bool(args.format),
        "attach_live": not bool(args.detach),
    }


def _cli_build(vm: dict) -> None:
    rom_data = load_config("rom")
    default_rom = next(iter(rom_data), "evolution")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh build")
    parser.add_argument("--rom", default=default_rom, help="ROM key, comma-separated list, or all")
    parser.add_argument("--ver", "--version", default="16", help="Android version (16 or 17)")
    parser.add_argument("--dev", "--device", default="all", help="Device code or all")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--kernel-only", action="store_true", help="Build only bootimage+dtboimage from ROM source")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    rom_key = str(args.rom).lower()
    if rom_key != "all" and "," not in rom_key:
        try:
            rom_key = resolve_entry(rom_data, rom_key, "ROM")
        except KeyError:
            sys.exit(f"Unknown ROM '{args.rom}'. Choose from: {', '.join(rom_data)}")

    rom_cfg = rom_data.get(rom_key, {})
    if rom_cfg:
        versions = rom_cfg.get("versions", {})
        if str(args.ver) not in versions:
            sys.exit(f"Unknown version '{args.ver}' for {rom_key}. Choose from: {', '.join(versions)}")
    variant = args.type or rom_cfg.get("default_variant", "userdebug")

    runner.dispatch_build(
        vm=vm, target_type="rom", name=rom_key, version=str(args.ver),
        device=args.dev, variant=variant, rom_kernel_only=bool(args.kernel_only),
        **_dispatch_options(args),
    )


def _cli_recovery(vm: dict) -> None:
    recovery_data = load_config("recovery")
    default_flavor = next(iter(recovery_data), "ofrp")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh recovery")
    parser.add_argument("--flavor", "--recovery", default=default_flavor, help="Recovery flavor or all")
    parser.add_argument("--dev", "--device", default="sm7125", help="Device or all")
    parser.add_argument("--type", "--variant", default="", help="Variant: eng, userdebug, user")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    flavor = str(args.flavor).lower()
    if flavor != "all":
        try:
            flavor = resolve_entry(recovery_data, flavor, "recovery flavor")
        except KeyError:
            sys.exit(f"Unknown recovery '{args.flavor}'. Choose from: {', '.join(recovery_data)}, all")
    cfg = recovery_data.get(flavor, recovery_data.get(default_flavor, {}))
    if not cfg:
        sys.exit("No recovery configuration found.")
    variant = args.type or cfg.get("default_variant", "eng")

    runner.dispatch_build(
        vm=vm, target_type="recovery", name=flavor, device=args.dev,
        variant=variant, **_dispatch_options(args),
    )


def _cli_kernel(vm: dict) -> None:
    kernel_data = load_config("kernel")
    default_kernel = next(iter(kernel_data), "atoll")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh kernel")
    parser.add_argument("--kernel", default=default_kernel, help="Kernel key from configs/kernel.json")
    parser.add_argument("--ver", "--version", default="16", help="Android version (16 or 17)")
    parser.add_argument("--dev", "--device", default="sm7125", help="Device tag (sm7125, RMX2170, RMX2061, RMX3081)")
    parser.add_argument("--flavor", "--kernel-flavor", default="custom", help="ksu, sukisu, custom, stock, all")
    parser.add_argument("--type", "--variant", default="release", help="Build label (unused for standalone kernel)")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    try:
        kernel_key = resolve_entry(kernel_data, str(args.kernel), "kernel")
    except KeyError:
        kernel_key = str(args.kernel).lower()
    kernel_cfg = kernel_data.get(kernel_key, {})
    versions = kernel_cfg.get("versions", {})
    version = str(args.ver)
    if version not in versions:
        sys.exit(f"Unknown kernel version '{version}'. Choose from: {', '.join(versions)}")
    variant = args.type or kernel_cfg.get("default_variant", "release")

    runner.dispatch_build(
        vm=vm, target_type="kernel", name=kernel_key, version=version,
        device=args.dev, variant=variant, kernel_flavor=args.flavor, **_dispatch_options(args),
    )


def _cli_port(vm: dict, forced_target: str = "") -> None:
    port_data = load_config("port")
    default_port = next(iter(port_data), "ubuntu")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh port")
    parser.add_argument("--port", "--os", default=forced_target or default_port, help="Linux port target: ubuntu, sailfish, all")
    parser.add_argument("--dev", "--device", default="RMX2170", help="Target device (RMX2170)")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    p_key = str(args.port).lower()
    if p_key != "all" and "," not in p_key:
        try:
            p_key = resolve_entry(port_data, p_key, "Linux port")
        except KeyError:
            sys.exit(f"Unknown Linux port '{args.port}'. Choose from: {', '.join(port_data)}, all")

    cfg = port_data.get(p_key, port_data.get(default_port, {}))
    variant = args.type or cfg.get("default_variant", "userdebug")
    runner.dispatch_build(
        vm=vm, target_type="port", name=p_key, version="",
        device=args.dev, variant=variant, **_dispatch_options(args),
    )


def _cli_port_rom(vm: dict, forced_oem: str = "") -> None:
    oem_data = load_config("oem_port")
    default_oem = next(iter(oem_data), "oxygenos")

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh port-rom")
    parser.add_argument("--rom", "--oem", default=forced_oem or default_oem, help="OEM ROM: oxygenos, coloros, realmeui, hyperos, oneui")
    parser.add_argument("--dev", "--device", default="RMX2170", help="Target device (RMX2170)")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--donor", default="auto", help="Donor A16 preset/URL/path (default: auto)")
    parser.add_argument("--base", default="auto", help="RMX2170 A16 base ROM key/zip/dir (default: auto)")
    parser.add_argument("--enforcing", action="store_true", help="Keep SELinux enforcing on boot.img (default: permissive bring-up)")
    _add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    try:
        o_key = resolve_entry(oem_data, str(args.rom), "OEM Port ROM")
    except KeyError:
        sys.exit(f"Unknown OEM Port ROM '{args.rom}'. Choose from: {', '.join(oem_data)}")
    cfg = oem_data[o_key]
    variant = args.type or cfg.get("default_variant", "userdebug")
    runner.dispatch_build(
        vm=vm, target_type="port-rom", name=o_key, version="16",
        device=args.dev, variant=variant, donor_input=args.donor,
        base_source=args.base, permissive=not args.enforcing, **_dispatch_options(args),
    )


def _print_help() -> None:
    print("Usage:")
    print("  ./gcp_menu.sh                         Interactive dashboard")
    print("  ./gcp_menu.sh build                   Build a ROM (defaults: evox/16/all)")
    print("  ./gcp_menu.sh port-rom                Port A16 OEM ROM (oos/cos/rui/hyperos/oneui/nos/origin/pixel/moto/magic)")
    print("  ./gcp_menu.sh recovery                Build a recovery (defaults: ofrp/sm7125)")
    print("  ./gcp_menu.sh kernel                  Build standalone kernel zip (defaults: A16/sm7125)")
    print("  ./gcp_menu.sh linux | port            Build Linux OS (ubuntu / sailfish / all)")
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
    print("  ./gcp_menu.sh machine-type [type]")
    print("  ./gcp_menu.sh format-disk <disk_name>")
    print("  ./gcp_menu.sh info                    Farm specifications")
    print("  ./gcp_menu.sh stop-build | log-errors")


def main() -> None:
    """Entrypoint for both interactive menu and headless CLI flags."""
    if len(sys.argv) == 1:
        active_vm = vm_menu.run_cluster_menu()
        if active_vm and active_vm.get("instance"):
            run_build_dashboard(active_vm)
        return

    if sys.argv[1].lower() in ("-h", "--help", "help"):
        _print_help()
        return

    command = sys.argv[1].lower()
    vm = vm_svc.get_active_vm()

    if command in ("cluster", "menu-cluster", "vms", "switch-vm", "select-vm"):
        chosen = vm_menu.run_cluster_menu()
        if chosen and chosen.get("instance"):
            print(f">>> Selected VM: {chosen['instance']} {chosen['zone']}")
    elif command in ("build", "build-rom"):
        _cli_build(vm)
    elif command in ("recovery", "build-recovery"):
        _cli_recovery(vm)
    elif command in ("kernel", "build-kernel"):
        _cli_kernel(vm)
    elif command in ("port", "build-port", "linux", "ubuntu", "sailfish", "halium", "hybris"):
        forced = "" if command in ("port", "build-port", "linux") else command
        _cli_port(vm, forced_target=forced)
    elif command in ("port-rom", "oem-port", "oxygenos", "coloros", "realmeui", "hyperos", "oneui", "nothingos", "originos", "pixel", "helloui", "magicos"):
        forced = "" if command in ("port-rom", "oem-port") else command
        _cli_port_rom(vm, forced_oem=forced)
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
    elif command in ("login", "auth"):
        gcloud.login_gcloud()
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
        disk_name = sys.argv[2] if len(sys.argv) > 2 else (prompts.read_input("Enter disk name [default: gcp-general-disk]: ").strip() or "gcp-general-disk")
        if len(sys.argv) > 3 and sys.argv[3].isdigit():
            size = int(sys.argv[3])
        else:
            in_sz = prompts.read_input("Enter disk size in GB [default: 500]: ").strip()
            size = int(in_sz) if in_sz.isdigit() and int(in_sz) > 0 else 500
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
        size = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 16
        mount = (sys.argv[3].rsplit("/", 1)[0] or "/") if len(sys.argv) > 3 else "/mnt/rom"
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
        tool.upload_sf_key(vm, sys.argv[2] if len(sys.argv) > 2 else "~/.ssh/crave_sf")
    elif command in ("git-config", "dummy-git"):
        tool.configure_dummy_git(vm)
    elif command in ("timezone", "tz"):
        tool.set_vm_timezone(vm, sys.argv[2] if len(sys.argv) > 2 else "Asia/Kolkata")
    elif command in ("machine-type", "type"):
        if len(sys.argv) > 2:
            aliases = {"cheapest": "t2d-standard-16", "fastest": "c2d-standard-16"}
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
    elif command in ("download-rom", "download-port-rom", "download-recovery", "download-kernel", "download-linux", "download-port", "download-log"):
        if command in ("download-linux", "download-port"):
            os_filter = ""
            rest = sys.argv[2:]
            for idx, arg in enumerate(rest):
                if arg in ("--os", "--target") and idx + 1 < len(rest):
                    os_filter = rest[idx + 1].lower()
            artifact = "port-ubuntu" if os_filter in ("ubuntu", "ut", "halium") else (
                "port-sailfish" if os_filter in ("sailfish", "sfos", "hybris") else "port"
            )
        elif command == "download-port-rom":
            artifact = "port-rom"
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

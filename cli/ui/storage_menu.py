"""GCP Disk & Swap Memory Management Menus."""

from __future__ import annotations

import re

from cli.infra.disk import (
    BOOT_DISK_MARKERS,
    DISK_PRESETS,
    GENERAL_DISK,
    MOUNT_POINTS,
    attach_disk,
    create_and_attach_disk,
    delete_disk_gcp,
    detach_disk,
    disk_exists,
    ensure_disk_attached,
    format_disk_gcp,
    get_attached_disks,
    get_disk_meta,
    get_disk_role_label,
    get_disk_size,
    get_mount_info,
    list_disks,
    mount_disk_on_vm,
    non_boot_disk_names,
    normalize_disk_name,
    secondary_disks,
    unmount_disk_on_vm,
)
from cli.infra.ssh import is_vm_running
from cli.infra.swap import (
    create_boot_swap,
    create_swap,
    delete_swapfile_at,
    disable_all_swap,
    find_existing_swapfiles,
    get_swap_details,
)
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header, print_menu_footer, print_table, read_input,
)

# Disk mount point -> default swapfile size (GB), in menu order.
SWAP_TARGETS = (
    (MOUNT_POINTS["rom"], 32),
    (MOUNT_POINTS["recovery"], 16),
    (MOUNT_POINTS["kernel"], 16),
    (MOUNT_POINTS["linux"], 24),
    (MOUNT_POINTS["port_rom"], 24),
)


def _hdd_fallback_prompt() -> bool:
    print("\n>>> Notice: Regional SSD quota ('SSD_TOTAL_GB' = 500GB) may be exceeded.")
    ans = read_input("Create as pd-standard HDD instead? [Y/n, default: Y, e=abort]: ").strip().lower()
    return ans not in ("n", "no", "q", "quit", "exit")


def print_disk_tables(vm: dict, refresh: bool = False) -> None:
    disks = list_disks(vm, refresh=refresh)
    attached = get_attached_disks(vm)
    usage = get_mount_info(vm, refresh=refresh)
    dev_for_disk = {d["name"]: d.get("device_name", "") for d in attached}

    print(f"{BOLD}Disks in Project:{NC}")
    disk_rows = []
    if not disks:
        disk_rows.append(["(none)", "", "", "", "", "", "", "", ""])
    for disk in disks:
        name = disk.get("name", "")
        zone = (disk.get("zone", "") or "").rstrip("/").split("/")[-1]
        size = f"{disk.get('sizeGb', '?')}G"
        dtype = (disk.get("type", "") or "").rstrip("/").split("/")[-1]
        status = disk.get("status", "")
        info = usage.get(dev_for_disk.get(name, ""), {})
        media = "HDD" if dtype == "pd-standard" else (
            "SSD" if re.match(r"^(pd-ssd|pd-balanced|pd-extreme|hyperdisk|local-ssd)", dtype) else "?"
        )
        disk_rows.append([
            name, zone, size, info.get("used", "-"), info.get("free", "-"),
            info.get("pct", "-"), dtype, media, status,
        ])
    print_table(
        ["NAME", "ZONE", "SIZE", "USED", "FREE", "USE%", "TYPE", "MEDIA", "STATUS"],
        disk_rows, indent=" ", right_align=(2, 3, 4, 5),
        min_widths={0: 18, 1: 14, 2: 6, 3: 5, 4: 5, 5: 4, 6: 12, 7: 5},
    )

    print()
    vm_running = is_vm_running(vm)
    print(f"{BOLD}Attached to VM:{NC}{'' if vm_running else ' (VM OFF)'}")
    attached_rows = []
    if not attached:
        attached_rows.append(["(none or VM unreachable)", "", "", "", "", "", ""])
    for disk in attached:
        dev = disk.get("device_name", "")
        info = usage.get(dev, {})
        attached_rows.append([
            disk["name"], dev, str(disk.get("boot", False)),
            info.get("mount_point", "-" if vm_running else "(VM OFF)"),
            info.get("used", "-"), info.get("free", "-"), info.get("pct", "-"),
        ])
    print_table(
        ["ATTACHED DISK", "DEVICE NAME", "BOOT", "MOUNT", "USED", "FREE", "USE%"],
        attached_rows, indent=" ", right_align=(4, 5, 6),
        min_widths={0: 18, 1: 22, 2: 5, 3: 15, 4: 5, 5: 5, 6: 4},
    )


def _select_disk(vm: dict, disks: list[str], title: str, action: str) -> str:
    if not disks:
        print(f">>> No disks available to {action}.")
        return ""
    disks = sorted(disks)
    print_divider()
    print(f" {title}")
    print_divider()
    for idx, name in enumerate(disks, 1):
        size = get_disk_size(vm, name)
        print(f" {GREEN}{idx}){NC} {name} ({size or '?'} GB - {get_disk_role_label(name, vm)})")
    print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
    choice = read_input(f"Select disk number to {action} [1-{len(disks)} or 0/q, default: 1]: ").strip().lower() or "1"
    if choice == "0" or not choice.isdigit():
        return ""
    idx = int(choice)
    return disks[idx - 1] if 1 <= idx <= len(disks) else ""


def create_disk_action(vm: dict, target_disk: str = "", size_gb: int | None = None, description: str = "") -> bool:
    return create_and_attach_disk(vm, target_disk, size_gb, description, on_hdd_fallback=_hdd_fallback_prompt)


def attach_disk_action(vm: dict, target_disk: str = "") -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    if not disk_name:
        attached = {d["name"] for d in secondary_disks(vm)}
        unattached = [d for d in non_boot_disk_names(vm) if d not in attached]
        disk_name = _select_disk(vm, unattached, "SELECT UNATTACHED DISK TO ATTACH", "attach")
        if not disk_name:
            return False

    print_divider()
    print(f" Attaching Disk ({disk_name}) to {vm['instance']}...")
    print_divider()
    if not ensure_disk_attached(vm, disk_name, on_hdd_fallback=_hdd_fallback_prompt):
        return False
    meta = get_disk_meta(disk_name, vm)
    if meta["is_general"]:
        print(f">>> General disk '{disk_name}' attached (mounts automatically when a build starts).")
    elif is_vm_running(vm):
        return mount_disk_on_vm(vm, disk_name, meta["default_mount"] or MOUNT_POINTS["rom"])
    else:
        print(f">>> Disk is attached and will auto-mount to {meta['default_mount']} at boot.")
    return True


def detach_disk_action(vm: dict, target_disk: str = "") -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    if not disk_name:
        disks = [d["name"] for d in secondary_disks(vm)]
        disk_name = _select_disk(vm, disks, "SELECT ATTACHED DISK TO DETACH", "detach")
        if not disk_name:
            return False
    print_divider()
    print(f" Detaching Disk ({disk_name}) from {vm['instance']}...")
    print_divider()
    if is_vm_running(vm):
        unmount_disk_on_vm(vm, disk_name)
    if not detach_disk(vm, disk_name):
        return False
    print(f">>> Disk {disk_name} detached successfully!")
    return True


def mount_disk_action(vm: dict, target_disk: str = "", mount_point: str = "") -> bool:
    if not is_vm_running(vm):
        print(f"\n{YELLOW}>>> VM '{vm['instance']}' is powered OFF. Start the VM first to mount disks.{NC}")
        return False
    attached = sorted(secondary_disks(vm), key=lambda d: d.get("name", ""))
    if not attached:
        print(f"\n{YELLOW}>>> No attached secondary disks found on '{vm['instance']}'.{NC}")
        return False
    usage = get_mount_info(vm)

    if not target_disk:
        print_divider()
        print(f"{BOLD}                   MOUNT ATTACHED DISK                           {NC}")
        print_divider()
        disk_rows = []
        for idx, d in enumerate(attached, 1):
            d_name, dev = d["name"], d.get("device_name", "")
            meta = get_disk_meta(d_name, vm)
            info = usage.get(dev, {})
            mp = info.get("mount_point", "")
            status = (
                f"{GREEN}Mounted at {mp}{NC} (Used: {info.get('used', '-')}, Free: {info.get('free', '-')})"
                if mp and mp != "(unmounted)"
                else f"{YELLOW}Not mounted{NC} (Suggested: {meta.get('default_mount') or MOUNT_POINTS['rom']})"
            )
            disk_rows.append([f"{GREEN}{idx}{NC}", f"{BOLD}{d_name}{NC}", f"[{dev}]", status])
        print_table(["#", "DISK", "DEVICE", "STATUS"], disk_rows, indent="   ", right_align=(0,), min_widths={0: 2, 1: 20, 2: 16})
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()
        sel = read_input(f" Select disk 1-{len(attached)} or 0/q [default: 1]: ").strip().lower() or "1"
        if sel == "0" or not sel.isdigit() or not (1 <= int(sel) <= len(attached)):
            return False
        target_disk = attached[int(sel) - 1]["name"]

    default_mp = get_disk_meta(target_disk, vm).get("default_mount") or MOUNT_POINTS["rom"]
    if not mount_point:
        mp_input = read_input(f"\nEnter mount point [default: {default_mp}, q=quit]: ").strip()
        if mp_input.lower() in ("q", "quit", "exit"):
            return False
        mount_point = mp_input or default_mp

    print(f"\n>>> Mounting {BOLD}{target_disk}{NC} to {BOLD}{mount_point}{NC} on VM '{vm['instance']}'...")
    if mount_disk_on_vm(vm, target_disk, mount_point):
        print(f"{GREEN}✔ Successfully mounted {target_disk} at {mount_point}!{NC}")
        return True
    print(f"{RED}✖ Failed to mount {target_disk} at {mount_point}.{NC}")
    return False


def format_disk_action(vm: dict, target_disk: str = "", auto_yes: bool = False) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    if not disk_name:
        disk_name = _select_disk(vm, non_boot_disk_names(vm), "SELECT DISK TO FORMAT (EXT4)", "format")
        if not disk_name:
            return False
    if disk_name in (vm["instance"], *BOOT_DISK_MARKERS):
        print(f">>> Error: '{disk_name}' is the VM boot disk and cannot be formatted.")
        return False
    if not disk_exists(vm, disk_name):
        print(f">>> Error: Disk '{disk_name}' does not exist in GCP.")
        return False
    if not auto_yes:
        print_divider()
        print(f" ⚠️  CONFIRM DISK FORMAT: {disk_name}")
        print_divider()
        print(" PERMANENTLY ERASES all source trees and build artifacts on this disk (keeps VM boot disk intact).")
        if read_input(f"Type 'FORMAT' to confirm formatting {disk_name}: ").strip() != "FORMAT":
            print(">>> Aborted.")
            return False
    return format_disk_gcp(vm, disk_name)


def delete_disk_action(vm: dict, target_disk: str = "") -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    if not disk_name:
        disk_name = _select_disk(vm, non_boot_disk_names(vm), "SELECT DISK TO DELETE PERMANENTLY", "delete")
        if not disk_name:
            return False
    if disk_name in (vm["instance"], *BOOT_DISK_MARKERS):
        print(f">>> Error: '{disk_name}' is the VM boot disk and cannot be deleted.")
        return False
    print_divider()
    print(f" PERMANENTLY DELETE DISK: {disk_name}")
    print_divider()
    if read_input(f"Type DELETE to permanently remove '{disk_name}': ").strip() != "DELETE":
        print(">>> Aborted.")
        return False
    if delete_disk_gcp(vm, disk_name):
        print(f">>> Disk '{disk_name}' deleted successfully.")
        return True
    print(f">>> Failed to delete '{disk_name}'.")
    return False


def submenu_disk_manager(vm: dict) -> None:
    refresh = False
    while True:
        clear_screen()
        print_header("DISK MANAGEMENT (STORAGE)", f"VM: {vm['instance']} ({vm['zone']})")
        print(f" {CYAN}Querying project & VM disks...{NC}\n", flush=True)
        list_disks(vm, refresh=refresh)
        get_attached_disks(vm)
        get_mount_info(vm, refresh=refresh)
        clear_screen()
        print_header("DISK MANAGEMENT (STORAGE)", f"VM: {vm['instance']} ({vm['zone']})")
        print_disk_tables(vm, refresh=False)
        refresh = False
        print()
        rom_p, gen_p = DISK_PRESETS["rom"], DISK_PRESETS["general"]
        rec_p, kern_p = DISK_PRESETS["recovery"], DISK_PRESETS["kernel"]
        lin_p, port_p = DISK_PRESETS["linux"], DISK_PRESETS["port_rom"]
        print(f" {GREEN} 1){NC} Create ROM Build Disk       ({rom_p['name']}, {rom_p['size_gb']}GB -> {rom_p['default_mount']})")
        print(f" {GREEN} 2){NC} Create Shared General Disk  ({gen_p['name']}, {gen_p['size_gb']}GB -> {gen_p['default_mount']})")
        print(f" {GREEN} 3){NC} Create Recovery Build Disk  ({rec_p['name']}, {rec_p['size_gb']}GB -> {rec_p['default_mount']})")
        print(f" {GREEN} 4){NC} Create Kernel Build Disk    ({kern_p['name']}, {kern_p['size_gb']}GB -> {kern_p['default_mount']})")
        print(f" {GREEN} 5){NC} Create Linux OS Build Disk  ({lin_p['name']}, {lin_p['size_gb']}GB -> {lin_p['default_mount']})")
        print(f" {GREEN} 6){NC} Create Port ROM Build Disk  ({port_p['name']}, {port_p['size_gb']}GB -> {port_p['default_mount']})")
        print(f" {GREEN} 7){NC} Create Custom Disk (choose name & size)")
        print(f" {GREEN} 8){NC} Attach Unattached Disk")
        print(f" {GREEN} 9){NC} Detach Attached Disk")
        print(f" {GREEN}10){NC} Mount Attached Disk")
        print(f" {GREEN}11){NC} Format Secondary Disk (ext4)")
        print(f" {RED}12){NC} Delete Data Disk Permanently")
        print_menu_footer(show_reload=True)
        print_divider()

        choice = read_input(" Select option [0-12, r, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            refresh = True
            continue
        if choice == "1":
            create_disk_action(vm, rom_p["name"], rom_p["size_gb"], rom_p["role"])
        elif choice == "2":
            create_disk_action(vm, gen_p["name"], gen_p["size_gb"], gen_p["role"])
        elif choice == "3":
            create_disk_action(vm, rec_p["name"], rec_p["size_gb"], rec_p["role"])
        elif choice == "4":
            create_disk_action(vm, kern_p["name"], kern_p["size_gb"], kern_p["role"])
        elif choice == "5":
            create_disk_action(vm, lin_p["name"], lin_p["size_gb"], lin_p["role"])
        elif choice == "6":
            create_disk_action(vm, port_p["name"], port_p["size_gb"], port_p["role"])
        elif choice == "7":
            d_name = read_input("\nEnter new disk name [q=quit]: ").strip()
            if d_name:
                def_sz = gen_p["size_gb"]
                sz_in = read_input(f"Enter disk size in GB [default: {def_sz}, q=quit]: ").strip()
                sz = int(sz_in) if sz_in.isdigit() and int(sz_in) > 0 else def_sz
                create_disk_action(vm, d_name, sz, f"Custom disk {d_name}")
        elif choice == "8":
            attach_disk_action(vm)
        elif choice == "9":
            detach_disk_action(vm)
        elif choice == "10":
            mount_disk_action(vm)
        elif choice == "11":
            format_disk_action(vm)
        elif choice == "12":
            delete_disk_action(vm)
        else:
            print(f"{RED}Invalid choice.{NC}")
        refresh = True
        pause()


def _prompt_size(default: int) -> int:
    raw = read_input(f" Enter swap size in GB [default: {default}, q=quit]: ").strip()
    if raw.lower() in ("q", "quit", "exit"):
        return -1
    if not raw:
        return default
    try:
        size = int(raw)
        return size if size > 0 else 0
    except ValueError:
        return 0


def submenu_delete_swap(vm: dict) -> None:
    print(f"\n{YELLOW}>>> Searching for existing swapfiles on VM...{NC}")
    swapfiles = find_existing_swapfiles(vm)
    print_divider()
    if swapfiles:
        rows = [[f"{GREEN}{i}{NC}", f"{BOLD}{it['path']}{NC}", it["size"], f"{GREEN}[ACTIVE]{NC}" if it.get("active") else f"{YELLOW}[INACTIVE]{NC}"] for i, it in enumerate(swapfiles, 1)]
        print_table(["#", "SWAPFILE", "SIZE", "STATUS"], rows, indent="  ", right_align=(0,), min_widths={0: 2, 1: 24, 2: 6})
        print(f"\n  {CYAN}c){NC} Enter custom swapfile path")
        print_menu_footer()
        print_divider()
        choice = read_input(f" Select swapfile to DELETE [1-{len(swapfiles)}, c, 0/q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice == "c":
            path = read_input(" Enter full path of swapfile to DELETE [q=quit]: ").strip()
        elif choice.isdigit() and 1 <= int(choice) <= len(swapfiles):
            path = swapfiles[int(choice) - 1]["path"]
        else:
            print(">>> Invalid selection.")
            pause()
            return
    else:
        print(f" {YELLOW}No swapfiles found on VM.{NC}\n  {CYAN}c){NC} Enter custom swapfile path")
        print_menu_footer()
        print_divider()
        if (read_input(" Select option [c, 0/q, default: 0]: ").strip().lower() or "0") != "c":
            return
        path = read_input(" Enter full path of swapfile to DELETE [q=quit]: ").strip()

    if not path or read_input(f" Are you sure you want to delete '{path}'? [y/N, default: N, e=abort]: ").strip().lower() not in ("y", "yes"):
        print(">>> Cancelled.")
        pause()
        return

    print(f"\n>>> Deleting swapfile '{path}'...")
    print(f"{GREEN}>>> Swapfile '{path}' deleted!{NC}" if delete_swapfile_at(vm, path) else f"{RED}>>> Failed to delete '{path}'.{NC}")
    pause()


def submenu_swap_manager(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("SWAP MEMORY MANAGEMENT", f"VM: {vm['instance']}")
        if not is_vm_running(vm):
            print(f"{RED}>>> VM is currently offline. Start the VM first.{NC}")
            pause()
            return

        details = get_swap_details(vm)
        print(f" {BOLD}Memory Overview:{NC}")
        print(f"   RAM  : Total {CYAN}{details['ram_total']}{NC} | Used {YELLOW}{details['ram_used']}{NC} | Free {GREEN}{details['ram_free']}{NC}")
        print(f"   Swap : Total {CYAN}{details['swap_total']}{NC} | Used {YELLOW}{details['swap_used']}{NC} | Free {GREEN}{details['swap_free']}{NC}\n")

        if details["active"]:
            rows = [[f"{GREEN}ACTIVE{NC}", it["path"], it["size"], it["used"], it.get("prio", "")] for it in details["active"]]
            print_table(["STATUS", "SWAPFILE", "SIZE", "USED", "PRIO"], rows, indent="   ")
        else:
            print(f"   {YELLOW}No active swapfile enabled.{NC}")

        print()
        for idx, (mp, default_sz) in enumerate(SWAP_TARGETS, 1):
            print(f" {GREEN}{idx}){NC} Create/Enable Swap on {mp:<12} ({default_sz}GB default)")
        print(f" {GREEN}6){NC} Create/Enable Swap on Boot Disk (/)   (8GB persistent)")
        print(f" {YELLOW}7){NC} Turn OFF all swap (keep files)")
        print(f" {RED}8){NC} Delete Specific Swapfile")
        print(f" {RED}9){NC} Turn OFF & Delete ALL Swapfiles")
        print_menu_footer(show_reload=True)
        print_divider()

        choice = read_input(" Select option [0-9, r, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(SWAP_TARGETS):
            mp, default_sz = SWAP_TARGETS[int(choice) - 1]
            sz = _prompt_size(default_sz)
            if sz > 0:
                print(f">>> Creating {sz}GB swapfile at {mp}/swapfile...")
                print("✔ Swap active!" if create_swap(vm, sz, mp) else "✖ Failed to create swapfile.")
                pause()
        elif choice == "6":
            sz = _prompt_size(8)
            if sz > 0:
                print(f">>> Creating persistent {sz}GB boot swapfile at /swapfile...")
                print("✔ Boot swap active!" if create_boot_swap(vm, sz) else "✖ Failed to create boot swapfile.")
                pause()
        elif choice == "7":
            print("✔ All swap disabled." if disable_all_swap(vm, delete_file=False) else "✖ Failed to disable swap.")
            pause()
        elif choice == "8":
            submenu_delete_swap(vm)
        elif choice == "9":
            if read_input(" Permanently turn off & DELETE all swapfiles? [y/N, default: N]: ").strip().lower() in ("y", "yes"):
                print("✔ All swapfiles removed." if disable_all_swap(vm, delete_file=True) else "✖ Failed.")
                pause()
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

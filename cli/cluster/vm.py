"""
VM Cluster & Selector Screen (cli/cluster.py)
Handles VM discovery, active instance selection, creation with 30GB free HDD boot disk,
and instance deletion.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from cli.base import (
    clear_screen, print_header, print_divider, print_thin_divider,
    CYAN, GREEN, YELLOW, RED, BLUE, MAGENTA, BOLD, NC, pause, read_input, print_table
)
from cli.services.vm import (
    get_active_vm, save_active_vm, discover_instances,
    get_default_project, ensure_gcloud_authenticated,
    create_new_vm, delete_vm_instance, start_vm, stop_vm, restart_vm,
    get_region_from_zone, get_vm_boot_disk, list_disks_in_region
)


def submenu_select_vm(vms: list[dict], project: str) -> dict | None:
    """Submenu 1: List and select a build VM from available instances."""
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}                     SELECT BUILD VM                             {NC}")
        print_divider()

        if not vms:
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}")
            print()
            print(f"   {CYAN}0){NC} Back")
            print(f"   {YELLOW}r){NC} Reload")
            print(f"   {RED}q){NC} Quit")
            print_divider()
            choice = read_input(" Select option [r, 0, q]: ").strip().lower()
            if choice == "0":
                return None
            if choice == "r":
                vms = discover_instances(project, refresh=True)
                continue
            print(f"{RED}Invalid choice.{NC}")
            pause()
            continue

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")

        print(" Choose an instance to manage / build on:\n")
        vm_rows = []
        vm_details = []
        for idx, v in enumerate(all_vms, 1):
            is_active = (v["name"] == current_active)
            status_color = GREEN if v["status"] == "RUNNING" else RED
            ip_str = f"IP: {v.get('ip', 'None')}" if v["status"] == "RUNNING" else ""
            disks_str = f"Disks: {', '.join(v['disks'])}" if v.get('disks') else "Disks: none"
            active_badge = f"{GREEN}{BOLD}ACTIVE{NC}" if is_active else ""
            vm_rows.append([
                f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"],
                v["machine_type"], f"{status_color}{v['status']}{NC}", ip_str, active_badge,
            ])
            vm_details.append(f"{CYAN}{disks_str}{NC}")
        print_table(
            ["#", "INSTANCE", "ZONE", "MACHINE TYPE", "STATUS", "ADDRESS", "ACTIVE"],
            vm_rows,
            indent="   ",
            right_align=(0,),
            min_widths={0: 2, 1: 18, 2: 13, 3: 15, 4: 10},
            details=vm_details,
        )

        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select VM 1-{len(all_vms)}, r or 0/q [default: 1]: ").strip().lower()
        if not choice:
            choice = "1"
        if choice == "0":
            return None
        if choice == "r":
            vms = discover_instances(project, refresh=True)
            continue
        try:
            c_idx = int(choice)
            if 1 <= c_idx <= len(all_vms):
                selected = all_vms[c_idx - 1]
                save_active_vm(selected["name"], selected["zone"], project,
                               selected["general_disk"], selected.get("machine_type", ""))
                print(f"\n{GREEN}>>> Selected VM: {BOLD}{selected['name']}{NC} ({selected['zone']}){NC}")
                time.sleep(1)
                return {
                    "instance": selected["name"],
                    "zone": selected["zone"],
                    "project": project,
                    "general_disk": selected["general_disk"]
                }
        except ValueError:
            c_idx = 0
        if not 1 <= c_idx <= len(all_vms):
            print(f"{RED}Invalid choice.{NC}")
            pause()
            continue


def submenu_create_vm(project: str) -> dict | None:
    """Submenu 2: Provision a new build VM with 30GB free standard HDD boot disk."""
    clear_screen()
    print_divider()
    print(f"{BOLD}                 CREATE NEW GCP BUILD VM                         {NC}")
    print_divider()
    print(f" Specifications:")
    print(f"   - Boot Disk: {GREEN}30GB Free Standard Persistent Disk (pd-standard HDD){NC}")
    print(f"   - OS Image:  {GREEN}Ubuntu 22.04 LTS (x86_64){NC}")
    print(f"   - Machine:   {GREEN}Selectable: up to 32 cores (project quota){NC}")
    print(f"   - Data Disk: {GREEN}Optional (External attachment){NC}")
    print_divider()

    existing_vms = [v["name"] for v in discover_instances(project)]
    if "rom-build-farm" not in existing_vms:
        default_name = "rom-build-farm"
    else:
        idx = 2
        while f"rom-build-farm-{idx}" in existing_vms:
            idx += 1
        default_name = f"rom-build-farm-{idx}"

    in_name = read_input(f"\nEnter VM name [default: {default_name}, q=quit]: ").strip()
    if in_name.lower() in ("q", "quit", "exit"):
        print(">>> Creation cancelled.")
        time.sleep(1)
        return None
    new_vm = in_name or default_name

    print("\n Select Region & Zone (Lowest-cost Tier 1 regions):")
    print(f"   {GREEN}1){NC} us-east1-b    (South Carolina - Co-cheapest)")
    print(f"   {GREEN}2){NC} us-central1-a (Iowa - Co-cheapest)")
    print(f"   {GREEN}3){NC} us-west1-b    (Oregon - Co-cheapest)")
    print(f"   {GREEN}4){NC} Custom zone")
    z_choice = read_input("Choose zone 1-4 [default: 1 (us-east1-b), q=quit]: ").strip()
    if z_choice.lower() in ("q", "quit", "exit"):
        print(">>> Creation cancelled.")
        time.sleep(1)
        return None

    zone_map = {"1": "us-east1-b", "2": "us-central1-a", "3": "us-west1-b"}
    if z_choice == "4":
        cz = read_input("Enter custom GCP zone [default: us-east1-b, q=quit]: ").strip()
        if cz.lower() in ("q", "quit", "exit"):
            print(">>> Creation cancelled.")
            time.sleep(1)
            return None
        new_zone = cz or "us-east1-b"
    else:
        new_zone = zone_map.get(z_choice or "1", "us-east1-b")

    print("\n Machine Type:\n")
    machine_options = [
        ("8-core / 32GB RAM", [
            ("t2d-standard-8", "AMD Milan", "1:1 cores", "32GB", "$0.338/hr"),
            ("n2d-standard-8", "AMD Rome", "balanced", "32GB", "$0.349/hr"),
            ("c2d-standard-8", "AMD Milan", "compute", "32GB", "$0.363/hr"),
        ]),
        ("16-core / 64GB RAM", [
            ("t2d-standard-16", "AMD Milan", "1:1 cores", "64GB", "$0.675/hr"),
            ("n2d-standard-16", "AMD Rome", "balanced", "64GB", "$0.698/hr"),
            ("c2d-standard-16", "AMD Milan", "compute", "64GB", "$0.726/hr"),
            ("n2-standard-16", "Intel IceLake", "balanced", "64GB", "$0.778/hr"),
            ("c2-standard-16", "Intel Cascade", "compute", "64GB", "$0.835/hr"),
        ]),
        ("32-core / 128GB RAM (one VM at a time; global quota 32)", [
            ("c2d-standard-32", "AMD Milan", "compute", "128GB", "$1.452/hr"),
            ("n2-standard-32", "Intel IceLake", "balanced", "128GB", "$1.556/hr"),
        ]),
    ]
    mt_map = {}
    option_index = 1
    for heading, options in machine_options:
        print(f" {BOLD}{heading}:{NC}")
        rows = []
        for machine_type, cpu_arch, profile, ram, cost in options:
            rows.append([f"{GREEN}{option_index}{NC}", machine_type, cpu_arch, profile, ram, f"~{cost}"])
            mt_map[str(option_index)] = machine_type
            option_index += 1
        print_table(
            ["#", "Machine Type", "CPU / Arch", "Profile", "RAM", "Hourly Cost"],
            rows,
            indent="   ",
            right_align=(0, 4, 5),
            min_widths={0: 2, 1: 20, 2: 14, 3: 10, 4: 5, 5: 11},
        )
        print()

    default_mt_choice = "4"
    mt_choice = read_input(f"Choose machine type 1-{option_index - 1} [default: {default_mt_choice} (t2d-standard-16), q=quit]: ").strip()
    if mt_choice.lower() in ("q", "quit", "exit"):
        print(">>> Creation cancelled.")
        time.sleep(1)
        return None
    new_mt = mt_map.get(mt_choice or default_mt_choice, "t2d-standard-16")

    default_disk = "gcp-general-disk"
    att_choice = read_input("\nAttach data disk? [y/N, default: N, e=abort]: ").strip().lower()
    if att_choice in ("q", "quit", "exit"):
        print(">>> Creation cancelled.")
        time.sleep(1)
        return None
    attach_disk = att_choice in ("y", "yes")

    new_disk = ""
    if attach_disk:
        in_disk = read_input(f"Data disk name [default: {default_disk}, q=quit]: ").strip()
        if in_disk.lower() in ("q", "quit", "exit"):
            print(">>> Creation cancelled.")
            time.sleep(1)
            return None
        new_disk = in_disk or default_disk

    print(f"\n{YELLOW}Ready to create VM:{NC}")
    print(f"  Instance Name: {BOLD}{new_vm}{NC}")
    print(f"  Zone:          {BOLD}{new_zone}{NC}")
    print(f"  Machine Type:  {BOLD}{new_mt}{NC}")
    print(f"  Boot Disk:     {BOLD}30GB Free HDD (pd-standard){NC}")
    if attach_disk:
        print(f"  Data Disk:     {BOLD}{new_disk}{NC}")

    conf = read_input("\nProceed with VM creation? [Y/n, default: Y, e=abort]: ").strip().lower()
    if conf in ("n", "no", "q", "quit", "exit"):
        print(">>> Creation cancelled.")
        time.sleep(1)
        return None

    created = create_new_vm(name=new_vm, zone=new_zone, machine_type=new_mt, data_disk=new_disk, project=project)
    if created:
        print(f"\n{GREEN}>>> VM created: {new_vm}{NC}")
        pause()
        return created
    pause()
    return None


def submenu_delete_vm(vms: list[dict], project: str) -> bool:
    """Submenu 3: Delete a selected VM, with option to delete attached secondary data disks."""
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}                     DELETE A GCP BUILD VM                       {NC}")
        print_divider()

        if not vms:
            print(f"\n   {YELLOW}No VMs found to delete.{NC}")
            pause()
            return False

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")
        print(" Available VMs to delete:\n")
        vm_rows = []
        vm_details = []
        for idx, v in enumerate(all_vms, 1):
            is_active = (v["name"] == current_active)
            status_color = GREEN if v["status"] == "RUNNING" else RED
            active_badge = f"{GREEN}{BOLD}ACTIVE{NC}" if is_active else ""
            vm_rows.append([
                f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"],
                f"{status_color}{v['status']}{NC}", active_badge,
            ])
            vm_details.append(f"Attached disks: {CYAN}{', '.join(v['disks'])}{NC}")
        print_table(
            ["#", "INSTANCE", "ZONE", "STATUS", "ACTIVE"],
            vm_rows,
            indent="   ",
            right_align=(0,),
            min_widths={0: 2, 1: 18, 2: 13, 3: 10},
            details=vm_details,
        )

        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select VM 1-{len(all_vms)}, r or 0/q: ").strip().lower()
        if choice == "0":
            return False
        if choice == "r":
            vms = discover_instances(project, refresh=True)
            continue
        try:
            c_idx = int(choice)
            if not (1 <= c_idx <= len(all_vms)):
                return False
        except ValueError:
            return False
        break

    target = all_vms[c_idx - 1]
    target_name = target["name"]
    target_zone = target["zone"]
    target_region = get_region_from_zone(target_zone)

    # 1. Resolve boot disk
    boot_disk_name = get_vm_boot_disk(target_name, target_zone, project) or target_name

    print(f"\nTarget VM:    {RED}{BOLD}{target_name}{NC} in zone {CYAN}{target_zone}{NC} (Region: {CYAN}{target_region}{NC})")
    print(f"Boot Disk:    {RED}{BOLD}{boot_disk_name}{NC} (will be automatically deleted with the VM)")

    # 2. Discover all disks in this region (both attached and unattached)
    print(f"\n{CYAN}>>> Scanning region '{target_region}' for all disks (attached & unattached)...{NC}")
    region_disks = list_disks_in_region(target_region, project)

    # Filter out boot disk from the list of other regional disks
    other_disks = [d for d in region_disks if d.get("name") != boot_disk_name]
    disks_to_delete = []

    if other_disks:
        print(f"\n{BOLD}Found {len(other_disks)} other disk(s) in region '{target_region}':{NC}")
        for d in other_disks:
            d_name = d.get("name", "")
            d_size = d.get("sizeGb", "")
            d_zone = d.get("zone", "")
            users = d.get("users", [])

            if target_name in users:
                status_desc = f"{YELLOW}Attached to this VM ({target_name}){NC}"
            elif users:
                status_desc = f"{YELLOW}Attached to {', '.join(users)}{NC}"
            else:
                status_desc = f"{CYAN}Unattached (standalone){NC}"

            print(f"\n • Disk: {BOLD}{d_name}{NC} ({d_size} GB, Zone: {d_zone}) - {status_desc}")
            ans = read_input(f"   Delete disk '{d_name}'? (y/N, e=abort): ").strip().lower()
            if ans in ("q", "quit", "exit"):
                print(">>> VM deletion cancelled.")
                time.sleep(1)
                return False
            if ans in ("y", "yes"):
                disks_to_delete.append(d)
                print(f"   {RED}✔ Marked '{d_name}' for deletion.{NC}")
            else:
                print(f"   {GREEN}✔ Preserving '{d_name}'.{NC}")
    else:
        print(f"\n{GREEN}ℹ No other secondary or standalone disks found in region '{target_region}'.{NC}")

    # 3. Final summary of actions
    print(f"\n{RED}{'=' * 65}{NC}")
    print(f"{BOLD}{RED}⚠️  SUMMARY OF PERMANENT DELETION:{NC}")
    print(f"{RED}{'=' * 65}{NC}")
    print(f"  • VM Instance: {BOLD}{target_name}{NC} ({target_zone})")
    print(f"  • Boot Disk:   {BOLD}{boot_disk_name}{NC} {RED}(will be permanently deleted){NC}")
    if disks_to_delete:
        print(f"  • Other Disks ({len(disks_to_delete)} to delete in {target_region}):")
        for d in disks_to_delete:
            print(f"    - {RED}{d['name']}{NC} ({d['sizeGb']} GB, Zone: {d['zone']})")
    else:
        print(f"  • Other Disks: None (all other disks in {target_region} will be preserved)")
    print(f"{RED}{'=' * 65}{NC}")

    final_conf = read_input("Type yes to confirm permanent deletion [e=abort]: ").strip().lower()
    if final_conf != "yes":
        print(">>> Deletion cancelled by user.")
        time.sleep(1)
        return False

    deleted = delete_vm_instance(
        name=target_name,
        zone=target_zone,
        boot_disk=boot_disk_name,
        delete_disks=disks_to_delete,
        project=project
    )
    if deleted:
        remaining = [v for v in discover_instances(project) if v["name"] != target_name]
        if remaining:
            save_active_vm(remaining[0]["name"], remaining[0]["zone"], project,
                           remaining[0]["general_disk"], remaining[0].get("machine_type", ""))
        else:
            save_active_vm("", "", project, "gcp-general-disk", "")
            from cli.services.vm import ACTIVE_VM_FILE
            if ACTIVE_VM_FILE.is_file():
                try:
                    ACTIVE_VM_FILE.unlink()
                except OSError:
                    pass
        print(f"\n{GREEN}>>> VM '{target_name}' and selected disks have been permanently deleted.{NC}")
        pause()
        return True
    pause()
    return False


def submenu_toggle_power(vms: list[dict], project: str):
    """Submenu 4: Toggle Start / Stop directly on any VM."""
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}                   START OR STOP A BUILD VM                      {NC}")
        print_divider()
        if not vms:
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}")
            print()
            print(f"   {CYAN}0){NC} Back")
            print(f"   {YELLOW}r){NC} Reload")
            print(f"   {RED}q){NC} Quit")
            print_divider()
            c = read_input(" Select option [r, 0, q]: ").strip().lower()
            if c == "r":
                vms = discover_instances(project, refresh=True)
                continue
            if c == "0":
                return
            print(f"{RED}Invalid choice.{NC}")
            pause()
            continue

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")
        print(" Select VM to toggle power:\n")
        vm_rows = []
        for idx, v in enumerate(all_vms, 1):
            is_active = (v["name"] == current_active)
            active_badge = f"{GREEN}{BOLD}ACTIVE{NC}" if is_active else ""
            status_color = GREEN if v["status"] == "RUNNING" else RED
            action_hint = f"{RED}[Will Stop]{NC}" if v["status"] == "RUNNING" else f"{GREEN}[Will Start]{NC}"
            vm_rows.append([
                f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"],
                f"{status_color}{v['status']}{NC}", action_hint, active_badge,
            ])
        print_table(
            ["#", "INSTANCE", "ZONE", "STATUS", "ACTION", "ACTIVE"],
            vm_rows,
            indent="   ",
            right_align=(0,),
            min_widths={0: 2, 1: 18, 2: 13, 3: 10, 4: 12},
        )

        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()
        pwr_num = read_input(f" Enter VM number 1-{len(all_vms)}, r or 0/q [default: 1]: ").strip().lower()
        if not pwr_num:
            pwr_num = "1"
        if pwr_num == "0":
            return
        if pwr_num == "r":
            vms = discover_instances(project, refresh=True)
            continue
        if pwr_num.isdigit() and 1 <= int(pwr_num) <= len(all_vms):
            target_v = all_vms[int(pwr_num) - 1]
            target_dict = {
                "instance": target_v["name"],
                "zone": target_v["zone"],
                "project": project,
                "general_disk": target_v.get("general_disk", "gcp-general-disk"),
            }
            if target_v["status"] == "RUNNING":
                action = read_input(
                    f" Choose action for '{target_v['name']}':\n"
                    f"   {GREEN}1){NC} Stop\n"
                    f"   {GREEN}2){NC} Restart\n"
                    f"   {CYAN}0){NC} Back  {RED}q){NC} Quit [default: 1]: "
                ).strip().lower() or "1"
                if action == "0":
                    continue
                if action == "2":
                    restart_vm(target_dict)
                elif action == "1":
                    stop_vm(target_dict)
                else:
                    print(f"{RED}Invalid choice.{NC}")
                    pause()
                    continue
            else:
                start_vm(target_dict)
            pause()
            vms = discover_instances(project, refresh=True)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def submenu_billing(project: str) -> None:
    """Show billing linkage, configured budgets, and available cost data."""
    from cli.services.billing import get_billing_overview, budget_amount

    clear_screen()
    print_header("GCP BILLING OVERVIEW", project)
    print(f" {CYAN}Loading billing details...{NC}", flush=True)
    info = get_billing_overview(project)
    clear_screen()
    print_header("GCP BILLING OVERVIEW", project)

    if info["billing_enabled"] is None:
        print(f" {YELLOW}Billing status could not be read. Check billing viewer permissions.{NC}")
    else:
        state = "ENABLED" if info["billing_enabled"] else "DISABLED"
        color = GREEN if info["billing_enabled"] else RED
        print(f" Billing status : {color}{state}{NC}")
    if info["billing_account"]:
        print(f" Billing account: {BOLD}{info['billing_account']}{NC}  {info['billing_account_name'] or ''}")
    else:
        print(f" Billing account: {YELLOW}Unavailable or not linked to this project{NC}")

    print(f"\n{BOLD}WELCOME CREDIT{NC}")
    if info["credits_url"]:
        print(" Live remaining balance and expiry are shown in Google Cloud Console:")
        print(f" {info['credits_url']}")
    else:
        print(f" {YELLOW}Link a billing account to this project to open its Credits page.{NC}")

    print(f"\n{BOLD}Budgets{NC}")
    if info["budgets"]:
        for budget in info["budgets"]:
            name = budget.get("displayName") or budget.get("name", "Budget")
            print(f" - {name}: {budget_amount(budget)}")
            thresholds = budget.get("thresholdRules", [])
            if thresholds:
                levels = ", ".join(
                    f"{float(item.get('thresholdPercent', 0)) * 100:g}%" for item in thresholds
                )
                print(f"   Alert thresholds: {levels}")
    else:
        print(f" {YELLOW}No budgets found, or budget access is unavailable.{NC}")

    print_divider()
    pause()


def run_cluster_menu() -> dict | None:
    """Main VM Selector & Cluster Manager loop (Startup Screen)."""
    ensure_gcloud_authenticated()

    while True:
        clear_screen()
        print_header("GCP BUILD CLUSTER - VM SELECTOR & MANAGER")
        print(f"{CYAN}Loading VM list...{NC}", flush=True)
        vm = get_active_vm()
        project = vm.get("project") or get_default_project()
        vms = discover_instances(project)
        count = len(vms)

        clear_screen()
        print_divider()
        print(f"{BOLD}             GCP BUILD CLUSTER - VM SELECTOR & MANAGER           {NC}")
        print_divider()

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = vm.get("instance", "")

        if count == 0:
            print(f" Build VMs:\n")
            print(f"   {YELLOW}(No VMs currently found in project {project}){NC}\n")
        else:
            print(f" {BOLD}Build VMs ({count}):{NC}")
            vm_rows = []
            vm_details = []
            for v in all_vms:
                is_active = (v["name"] == current_active)
                status_color = GREEN if v["status"] == "RUNNING" else RED
                ip_str = f"IP: {v.get('ip', 'None')}" if v["status"] == "RUNNING" else ""
                disks_str = f"Disks: {', '.join(v['disks'])}" if v.get('disks') else "Disks: none"
                active_badge = f"{GREEN}{BOLD}ACTIVE{NC}" if is_active else ""
                vm_rows.append([
                    f"{BOLD}{v['name']}{NC}", v["zone"], v["machine_type"],
                    f"{status_color}{v['status']}{NC}", ip_str, active_badge,
                ])
                vm_details.append(f"{CYAN}{disks_str}{NC}")
            print_table(
                ["INSTANCE", "ZONE", "MACHINE TYPE", "STATUS", "ADDRESS", "ACTIVE"],
                vm_rows,
                indent="   ",
                min_widths={0: 18, 1: 13, 2: 15, 3: 9},
                details=vm_details,
                details_column=0,
            )
            print()

        print_thin_divider()
        print(f" Actions:")
        print(f" {GREEN}1){NC} Select VM")
        print(f" {GREEN}2){NC} Create VM")
        print(f" {GREEN}3){NC} Delete VM")
        print(f" {GREEN}4){NC} Start, Stop or Restart VM")
        print(f" {GREEN}5){NC} Google Account")
        print(f" {GREEN}6){NC} Billing & Credits")
        print()
        print(f"   {CYAN}0){NC} Back")
        print(f"   {YELLOW}r){NC} Reload")
        print(f"   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select 1-6, 0, r or q [default: 0]: ").strip().lower()

        if choice in ("", "0"):
            if count == 0:
                return None
            # Pick a valid VM from discovered instances
            valid_vm = None
            if vm.get("instance"):
                valid_vm = next((v for v in vms if v["name"] == vm["instance"]), None)
            if not valid_vm:
                valid_vm = next((v for v in vms if v["status"] == "RUNNING"), vms[0])
                save_active_vm(valid_vm["name"], valid_vm["zone"], project,
                               valid_vm["general_disk"], valid_vm.get("machine_type", ""))
            return {
                "instance": valid_vm["name"],
                "zone": valid_vm["zone"],
                "project": project,
                "general_disk": valid_vm["general_disk"],
            }
        elif choice in ("q", "quit", "exit"):
            print("\nGoodbye!")
            sys.exit(0)
        elif choice == "r":
            print(f"{CYAN}Refreshing from GCP...{NC}")
            discover_instances(project, refresh=True)
            time.sleep(0.5)
            continue
        elif choice == "1":
            new_v = submenu_select_vm(vms, project)
            if new_v:
                return new_v
        elif choice == "2":
            new_v = submenu_create_vm(project)
            if new_v:
                return new_v
        elif choice == "3":
            submenu_delete_vm(vms, project)
        elif choice == "4":
            submenu_toggle_power(vms, project)
        elif choice == "5":
            from cli.tools.auth import submenu_gcloud_auth
            submenu_gcloud_auth()
        elif choice == "6":
            submenu_billing(project)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

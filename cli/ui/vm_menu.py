"""VM Cluster Selector, Lifecycle Power Menu, Machine-Type Manager, and Billing Overview."""

from __future__ import annotations

import sys
import time

from cli.infra.billing import budget_amount, get_billing_overview
from cli.infra.gcloud import get_default_project
from cli.infra.vm import (
    ACTIVE_VM_FILE,
    DEFAULT_GENERAL_DISK,
    DEFAULT_MACHINE_TYPE,
    DEFAULT_ZONE,
    MACHINE_TYPE_DETAILS,
    MACHINE_TYPES,
    create_new_vm,
    delete_vm_instance,
    discover_instances,
    get_active_vm,
    get_instance_machine_type,
    get_region_from_zone,
    get_vm_boot_disk,
    get_vm_info,
    list_disks_in_region,
    restart_vm,
    save_active_vm,
    set_machine_type,
    start_vm,
    stop_vm,
)
from cli.ui.ops_menu import submenu_gcloud_auth
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, NC, RED, YELLOW,
    clear_screen, ensure_gcloud_authenticated, pause, print_divider,
    print_header, print_table, print_thin_divider, read_input,
)

MACHINE_SPEC_CATALOG = {
    "t2d-standard-8":  ("AMD Milan",          "1:1 cores", "32GB",  "$0.338/hr", ""),
    "n2d-standard-8":  ("AMD Rome",           "balanced",  "32GB",  "$0.349/hr", ""),
    "c2d-standard-8":  ("AMD Milan",          "compute",   "32GB",  "$0.363/hr", ""),
    "t2d-standard-16": ("AMD Milan",          "1:1 cores", "64GB",  "$0.675/hr", "Cheapest"),
    "n2d-standard-16": ("AMD Rome",           "balanced",  "64GB",  "$0.698/hr", ""),
    "c2d-standard-16": ("AMD Milan",          "compute",   "64GB",  "$0.726/hr", "Fastest 16c"),
    "n2-standard-16":  ("Intel IceLake",      "balanced",  "64GB",  "$0.778/hr", ""),
    "c2-standard-16":  ("Intel Cascade Lake", "compute",   "64GB",  "$0.835/hr", ""),
    "c2d-standard-32": ("AMD Milan",          "compute",   "128GB", "$1.452/hr", "Fastest 32c"),
    "n2-standard-32":  ("Intel IceLake",      "balanced",  "128GB", "$1.556/hr", ""),
}

MACHINE_GROUPS = [
    ("8-Core  /  32GB RAM", "-8"),
    ("16-Core /  64GB RAM", "-16"),
    ("32-Core / 128GB RAM (one VM at a time; global quota 32)", "-32"),
]


def _render_machine_table(current_mt: str = "") -> list[str]:
    ordered: list[str] = []
    idx = 1
    for heading, suffix in MACHINE_GROUPS:
        members = [m for m in MACHINE_TYPES if m.endswith(suffix)]
        if not members:
            continue
        print(f" {BOLD}{heading}:{NC}")
        rows = []
        for mt in members:
            if mt in MACHINE_SPEC_CATALOG:
                arch, profile, ram, cost, note = MACHINE_SPEC_CATALOG[mt]
                cost_col = f"~{cost}"
            else:
                price, detail_note = MACHINE_TYPE_DETAILS.get(mt, ("", ""))
                arch, profile, ram, cost_col, note = "", "", "", price, detail_note
            marker = f"{GREEN}*{NC} " if current_mt and mt == current_mt else ""
            rows.append([f"{marker}{GREEN}{idx:>2}){NC}", mt, arch, profile, ram, cost_col, f"({note})" if note else ""])
            ordered.append(mt)
            idx += 1
        print_table(
            ["#", "Machine Type", "CPU / Arch", "Profile", "RAM", "Hourly Cost", "Notes"],
            rows, indent="   ", right_align=(0, 4, 5),
            min_widths={0: 3, 1: 20, 2: 19, 3: 10, 4: 5, 5: 11},
        )
        print()
    return ordered


def submenu_machine_type(vm: dict) -> None:
    while True:
        clear_screen()
        current_mt = get_instance_machine_type(vm)
        status = ((get_vm_info(vm) or {}).get("status")) or "UNKNOWN"
        st_col = GREEN if status == "RUNNING" else RED
        print_header("MACHINE TYPE & FAILOVER MANAGER")
        print(f" Current Machine: {GREEN}{BOLD}{current_mt}{NC} | Status: {st_col}{BOLD}{status}{NC}\n")

        ordered = _render_machine_table(current_mt=current_mt)
        print(f"   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f"Select machine type [1-{len(ordered)}, r, 0]: ").strip().lower()
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if not choice.isdigit() or not (1 <= int(choice) <= len(ordered)):
            print(f"{RED}Invalid selection.{NC}")
            pause()
            continue
        target_mt = ordered[int(choice) - 1]
        if target_mt == current_mt:
            print(f"{YELLOW}VM is already using {target_mt}.{NC}")
            pause()
            continue
        set_machine_type(vm, target_mt)
        pause()


def submenu_select_vm(vms: list[dict], project: str) -> dict | None:
    while True:
        clear_screen()
        print_header("SELECT BUILD VM")
        if not vms:
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}\n\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
            print_divider()
            choice = read_input(" Select option [r, 0, q]: ").strip().lower()
            if choice == "0":
                return None
            if choice == "r":
                vms = discover_instances(project, refresh=True)
            continue

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")
        print(" Choose an instance to manage / build on:\n")
        rows, details = [], []
        for idx, v in enumerate(all_vms, 1):
            is_active = v["name"] == current_active
            st_col = GREEN if v["status"] == "RUNNING" else RED
            ip_str = f"IP: {v.get('ip', 'None')}" if v["status"] == "RUNNING" else ""
            rows.append([
                f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"], v["machine_type"],
                f"{st_col}{v['status']}{NC}", ip_str, f"{GREEN}{BOLD}ACTIVE{NC}" if is_active else "",
            ])
            details.append(f"{CYAN}{'Disks: ' + ', '.join(v['disks']) if v.get('disks') else 'Disks: none'}{NC}")
        print_table(
            ["#", "INSTANCE", "ZONE", "MACHINE TYPE", "STATUS", "ADDRESS", "ACTIVE"],
            rows, indent="   ", right_align=(0,), min_widths={0: 2, 1: 18, 2: 13, 3: 15, 4: 10}, details=details,
        )
        print(f"\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select VM 1-{len(all_vms)}, r or 0/q [default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return None
        if choice == "r":
            vms = discover_instances(project, refresh=True)
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(all_vms):
            selected = all_vms[int(choice) - 1]
            save_active_vm(selected["name"], selected["zone"], project, selected["general_disk"], selected.get("machine_type", ""))
            print(f"\n{GREEN}>>> Selected VM: {BOLD}{selected['name']}{NC} ({selected['zone']})")
            time.sleep(1)
            return {"instance": selected["name"], "zone": selected["zone"], "project": project, "general_disk": selected["general_disk"]}
        print(f"{RED}Invalid choice.{NC}")
        pause()


def submenu_create_vm(project: str) -> dict | None:
    clear_screen()
    print_header("CREATE NEW GCP BUILD VM")
    print(f" Specifications:\n   - Boot Disk: {GREEN}30GB Free Standard Persistent Disk (pd-standard HDD){NC}")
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

    new_vm = read_input(f"\nEnter VM name [default: {default_name}, q=quit]: ").strip() or default_name

    print("\n Select Region & Zone (Lowest-cost Tier 1 regions):")
    zone_choices = ["us-east1-b", "us-central1-a", "us-west1-b"]
    if DEFAULT_ZONE not in zone_choices:
        zone_choices.insert(0, DEFAULT_ZONE)
    zone_desc = {"us-east1-b": "South Carolina", "us-central1-a": "Iowa", "us-west1-b": "Oregon"}
    zone_map: dict[str, str] = {}
    default_z_idx = "1"
    for zi, zn in enumerate(zone_choices, 1):
        zone_map[str(zi)] = zn
        if zn == DEFAULT_ZONE:
            default_z_idx = str(zi)
        desc_str = f"({zone_desc[zn]})" if zn in zone_desc else "(Configured default)"
        print(f"   {GREEN}{zi}){NC} {zn:<15} {desc_str}")
    custom_z_idx = str(len(zone_choices) + 1)
    print(f"   {GREEN}{custom_z_idx}){NC} Custom zone")
    z_choice = read_input(f"Choose zone 1-{custom_z_idx} [default: {default_z_idx} ({DEFAULT_ZONE}), q=quit]: ").strip() or default_z_idx
    new_zone = (read_input(f"Enter custom GCP zone [default: {DEFAULT_ZONE}]: ").strip() or DEFAULT_ZONE) if z_choice == custom_z_idx else zone_map.get(z_choice, DEFAULT_ZONE)

    print("\n Machine Type:\n")
    ordered = _render_machine_table()
    default_mt_idx = str(ordered.index(DEFAULT_MACHINE_TYPE) + 1) if DEFAULT_MACHINE_TYPE in ordered else "1"
    mt_choice = read_input(f"Choose machine type 1-{len(ordered)} [default: {default_mt_idx} ({DEFAULT_MACHINE_TYPE}), q=quit]: ").strip() or default_mt_idx
    new_mt = ordered[int(mt_choice) - 1] if mt_choice.isdigit() and 1 <= int(mt_choice) <= len(ordered) else DEFAULT_MACHINE_TYPE

    attach_disk = read_input("\nAttach data disk? [y/N, default: N, e=abort]: ").strip().lower() in ("y", "yes")
    new_disk = ""
    if attach_disk:
        new_disk = read_input(f"Data disk name [default: {DEFAULT_GENERAL_DISK}, q=quit]: ").strip() or DEFAULT_GENERAL_DISK

    print(f"\n{YELLOW}Ready to create VM:{NC}\n  Instance: {BOLD}{new_vm}{NC} | Zone: {BOLD}{new_zone}{NC} | Type: {BOLD}{new_mt}{NC}")
    if attach_disk:
        print(f"  Data Disk: {BOLD}{new_disk}{NC}")
    if read_input("\nProceed with VM creation? [Y/n, default: Y, e=abort]: ").strip().lower() in ("n", "no", "q"):
        return None

    created = create_new_vm(name=new_vm, zone=new_zone, machine_type=new_mt, data_disk=new_disk, project=project)
    if created:
        print(f"\n{GREEN}>>> VM created: {new_vm}{NC}")
    pause()
    return created


def submenu_delete_vm(vms: list[dict], project: str) -> bool:
    while True:
        clear_screen()
        print_header("DELETE A GCP BUILD VM")
        if not vms:
            print(f"\n   {YELLOW}No VMs found to delete.{NC}")
            pause()
            return False

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")
        rows, details = [], []
        for idx, v in enumerate(all_vms, 1):
            st_col = GREEN if v["status"] == "RUNNING" else RED
            rows.append([f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"], f"{st_col}{v['status']}{NC}", f"{GREEN}{BOLD}ACTIVE{NC}" if v["name"] == current_active else ""])
            details.append(f"Attached disks: {CYAN}{', '.join(v['disks'])}{NC}")
        print_table(["#", "INSTANCE", "ZONE", "STATUS", "ACTIVE"], rows, indent="   ", right_align=(0,), min_widths={0: 2, 1: 18, 2: 13, 3: 10}, details=details)
        print(f"\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select VM 1-{len(all_vms)}, r or 0/q: ").strip().lower()
        if choice == "0":
            return False
        if choice == "r":
            vms = discover_instances(project, refresh=True)
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(all_vms):
            c_idx = int(choice)
            break
        return False

    target = all_vms[c_idx - 1]
    target_name, target_zone = target["name"], target["zone"]
    target_region = get_region_from_zone(target_zone)
    boot_disk_name = get_vm_boot_disk(target_name, target_zone, project) or target_name

    print(f"\nTarget VM: {RED}{BOLD}{target_name}{NC} ({target_zone}) | Boot Disk: {RED}{BOLD}{boot_disk_name}{NC}")
    other_disks = [d for d in list_disks_in_region(target_region, project) if d.get("name") != boot_disk_name]
    disks_to_delete = []
    for d in other_disks:
        users = d.get("users", [])
        desc = f"Attached to {', '.join(users)}" if users else "Unattached"
        ans = read_input(f" • Delete disk '{d['name']}' ({d.get('sizeGb')}GB, {desc})? (y/N, e=abort): ").strip().lower()
        if ans == "q":
            return False
        if ans in ("y", "yes"):
            disks_to_delete.append(d)

    if read_input("Type yes to confirm permanent deletion [e=abort]: ").strip().lower() != "yes":
        return False

    if delete_vm_instance(name=target_name, zone=target_zone, boot_disk=boot_disk_name, delete_disks=disks_to_delete, project=project):
        remaining = [v for v in discover_instances(project) if v["name"] != target_name]
        if remaining:
            save_active_vm(remaining[0]["name"], remaining[0]["zone"], project, remaining[0]["general_disk"], remaining[0].get("machine_type", ""))
        else:
            save_active_vm("", "", project, "gcp-general-disk", "")
            ACTIVE_VM_FILE.unlink(missing_ok=True)
        print(f"\n{GREEN}>>> VM '{target_name}' deleted.{NC}")
        pause()
        return True
    pause()
    return False


def submenu_toggle_power(vms: list[dict], project: str) -> None:
    while True:
        clear_screen()
        print_header("START OR STOP A BUILD VM")
        if not vms:
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
            c = read_input(" Select option [r, 0, q]: ").strip().lower()
            if c == "0":
                return
            if c == "r":
                vms = discover_instances(project, refresh=True)
            continue

        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = get_active_vm().get("instance", "")
        rows = []
        for idx, v in enumerate(all_vms, 1):
            st_col = GREEN if v["status"] == "RUNNING" else RED
            hint = f"{RED}[Will Stop]{NC}" if v["status"] == "RUNNING" else f"{GREEN}[Will Start]{NC}"
            rows.append([f"{GREEN}{idx}{NC}", f"{BOLD}{v['name']}{NC}", v["zone"], f"{st_col}{v['status']}{NC}", hint, f"{GREEN}{BOLD}ACTIVE{NC}" if v["name"] == current_active else ""])
        print_table(["#", "INSTANCE", "ZONE", "STATUS", "ACTION", "ACTIVE"], rows, indent="   ", right_align=(0,), min_widths={0: 2, 1: 18, 2: 13, 3: 10, 4: 12})
        print(f"\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
        print_divider()

        pwr_num = read_input(f" Enter VM number 1-{len(all_vms)}, r or 0/q [default: 1]: ").strip().lower() or "1"
        if pwr_num == "0":
            return
        if pwr_num == "r":
            vms = discover_instances(project, refresh=True)
            continue
        if pwr_num.isdigit() and 1 <= int(pwr_num) <= len(all_vms):
            tv = all_vms[int(pwr_num) - 1]
            t_dict = {"instance": tv["name"], "zone": tv["zone"], "project": project, "general_disk": tv.get("general_disk", "gcp-general-disk")}
            if tv["status"] == "RUNNING":
                action = read_input(f" Action for '{tv['name']}': {GREEN}1){NC} Stop  {GREEN}2){NC} Restart  {CYAN}0){NC} Back [1]: ").strip() or "1"
                if action == "1":
                    clear_screen()
                    stop_vm(t_dict)
                elif action == "2":
                    clear_screen()
                    restart_vm(t_dict)
                else:
                    continue
            else:
                clear_screen()
                start_vm(t_dict)
            pause()
            vms = discover_instances(project, refresh=True)


def submenu_billing(project: str) -> None:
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
    print(f" {info['credits_url'] or f'{YELLOW}Link a billing account to view Credits.{NC}'}")

    print(f"\n{BOLD}Budgets{NC}")
    for budget in info["budgets"] or []:
        name = budget.get("displayName") or budget.get("name", "Budget")
        print(f" - {name}: {budget_amount(budget)}")
    if not info["budgets"]:
        print(f" {YELLOW}No budgets found, or budget access is unavailable.{NC}")
    print_divider()
    pause()


def run_cluster_menu() -> dict | None:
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
        print_header("GCP BUILD CLUSTER - VM SELECTOR & MANAGER")
        all_vms = sorted(vms, key=lambda v: v["name"])
        current_active = vm.get("instance", "")

        if count == 0:
            print(f" Build VMs:\n   {YELLOW}(No VMs currently found in project {project}){NC}\n")
        else:
            print(f" {BOLD}Build VMs ({count}):{NC}")
            rows, details = [], []
            for v in all_vms:
                st_col = GREEN if v["status"] == "RUNNING" else RED
                ip_str = f"IP: {v.get('ip', 'None')}" if v["status"] == "RUNNING" else ""
                rows.append([f"{BOLD}{v['name']}{NC}", v["zone"], v["machine_type"], f"{st_col}{v['status']}{NC}", ip_str, f"{GREEN}{BOLD}ACTIVE{NC}" if v["name"] == current_active else ""])
                details.append(f"{CYAN}{'Disks: ' + ', '.join(v['disks']) if v.get('disks') else 'Disks: none'}{NC}")
            print_table(["INSTANCE", "ZONE", "MACHINE TYPE", "STATUS", "ADDRESS", "ACTIVE"], rows, indent="   ", min_widths={0: 18, 1: 13, 2: 15, 3: 9}, details=details, details_column=0)
            print()

        print_thin_divider()
        print(f" Actions:\n {GREEN}1){NC} Select VM\n {GREEN}2){NC} Create VM\n {GREEN}3){NC} Delete VM\n {GREEN}4){NC} Start, Stop or Restart VM\n {GREEN}5){NC} Google Account\n {GREEN}6){NC} Billing & Credits")
        print(f"\n   {CYAN}0){NC} Back   {YELLOW}r){NC} Reload   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(" Select 1-6, 0, r or q [default: 0]: ").strip().lower()
        if choice in ("", "0"):
            if count == 0:
                return None
            valid_vm = next((v for v in vms if v["name"] == vm.get("instance")), None) or next((v for v in vms if v["status"] == "RUNNING"), vms[0])
            if valid_vm["name"] != vm.get("instance"):
                save_active_vm(valid_vm["name"], valid_vm["zone"], project, valid_vm["general_disk"], valid_vm.get("machine_type", ""))
            return {"instance": valid_vm["name"], "zone": valid_vm["zone"], "project": project, "general_disk": valid_vm["general_disk"]}
        if choice in ("q", "quit", "exit"):
            sys.exit(0)
        if choice == "r":
            discover_instances(project, refresh=True)
        elif choice == "1":
            if nv := submenu_select_vm(vms, project):
                return nv
        elif choice == "2":
            if nv := submenu_create_vm(project):
                return nv
        elif choice == "3":
            submenu_delete_vm(vms, project)
        elif choice == "4":
            submenu_toggle_power(vms, project)
        elif choice == "5":
            submenu_gcloud_auth()
        elif choice == "6":
            submenu_billing(project)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

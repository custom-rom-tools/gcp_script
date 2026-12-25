"""VM Cluster Selector, Lifecycle Power Menu, Machine-Type Manager, and Billing Overview."""

from __future__ import annotations

import sys
import time

from cli.infra.billing import budget_amount, get_billing_overview
from cli.infra.gcloud import get_default_project, load_vm_preset
from cli.infra.vm import (
    ACTIVE_VM_FILE,
    DEFAULT_GENERAL_DISK,
    DEFAULT_MACHINE_TYPE,
    DEFAULT_MACHINE_TYPES,
    DEFAULT_ZONE,
    MACHINE_TYPE_DETAILS,
    MACHINE_TYPES,
    check_vm_create_quotas,
    create_new_vm,
    delete_vm_instance,
    discover_instances,
    ensure_compute_api,
    get_active_vm,
    get_instance_machine_type,
    get_os_images,
    get_region_from_zone,
    get_vm_boot_disk,
    get_vm_info,
    get_zone_presets,
    get_zone_quotas,
    list_disks_in_region,
    machine_quota_issue,
    machine_type_core_count,
    machine_type_tier,
    restart_vm,
    save_active_vm,
    set_machine_type,
    start_vm,
    stop_vm,
)
from cli.ui.ops_menu import submenu_gcloud_auth
from cli.ui.tg_post import submenu_tg_post
from cli.ui.prompts import (
    BOLD, CYAN, GREEN, NC, RED, YELLOW,
    clear_screen, ensure_gcloud_authenticated, pause, print_divider,
    print_header, print_menu_footer, print_table, print_thin_divider, read_input,
)

def _machine_spec_catalog() -> dict[str, tuple[str, str, str, str, str]]:
    """Read machine CPU/RAM/cost metadata directly from configs/vm_preset.json."""
    return {
        entry["type"]: (
            entry.get("arch", ""),
            entry.get("profile", ""),
            entry.get("ram", ""),
            entry.get("cost", ""),
            entry.get("note", ""),
        )
        for entry in load_vm_preset()["machine_types"]
    }


MACHINE_GROUPS = [
    ("8-Core  /  32GB RAM", "8-core"),
    ("12-Core / 48-64GB RAM", "12-core"),
    ("16-Core /  64GB RAM", "16-core"),
    ("32-Core / 128GB RAM", "32-core"),
]


def _max_quota_fit_cores(quotas: dict) -> int:
    return max(
        (
            machine_type_core_count(mt) or 0
            for mt in MACHINE_TYPES
            if not machine_quota_issue(mt, quotas)
        ),
        default=0,
    )


def _render_machine_table(current_mt: str = "", quotas: dict | None = None) -> list[str]:
    catalog = _machine_spec_catalog()
    ordered: list[str] = []
    available_cores = _max_quota_fit_cores(quotas or {})
    idx = 1
    for heading, tier in MACHINE_GROUPS:
        members = [m for m in MACHINE_TYPES if machine_type_tier(m) == tier]
        if not members:
            continue
        print(f" {BOLD}{heading}:{NC}")
        rows = []
        for mt in members:
            if mt in catalog:
                arch, profile, ram, cost, note = catalog[mt]
                cost_col = f"~{cost}"
            else:
                price, detail_note = MACHINE_TYPE_DETAILS.get(mt, ("", ""))
                arch, profile, ram, cost_col, note = "", "", "", price, detail_note
            issue = machine_quota_issue(mt, quotas) if quotas else ""
            note_col = (
                f"{RED}[NOT AVAILABLE: max listed {available_cores} vCPU; {issue}]{NC}"
                if issue
                else (f"({note})" if note else "")
            )
            marker = f"{GREEN}*{NC} " if current_mt and mt == current_mt else ""
            number_color = RED if issue else GREEN
            type_color = RED if issue else ""
            rows.append([
                f"{marker}{number_color}{idx:>2}){NC}",
                f"{type_color}{mt}{NC}" if issue else mt,
                arch, profile, ram, cost_col, note_col,
            ])
            ordered.append(mt)
            idx += 1
        print_table(
            ["#", "Machine Type", "CPU / Arch", "Profile", "RAM", "Hourly Cost", "Notes"],
            rows, indent="   ", right_align=(0, 4, 5),
            min_widths={0: 3, 1: 20, 2: 19, 3: 10, 4: 5, 5: 11},
        )
        print()
    return ordered


def _machine_switch_quotas(quotas: dict, current_mt: str, status: str) -> dict:
    """Account for the current VM's quota being released before a machine-type change."""
    adjusted = dict(quotas)
    adjusted["family_cpus"] = dict(quotas.get("family_cpus") or {})
    credit = machine_type_core_count(current_mt) if status == "RUNNING" else None
    if not credit:
        return adjusted

    for metric in ("cpus_avail", "global_cpus_avail"):
        if adjusted.get(metric) is not None:
            adjusted[metric] += credit

    family_metric = f"{current_mt.split('-', 1)[0].upper()}_CPUS"
    if family_metric in adjusted["family_cpus"]:
        adjusted["family_cpus"][family_metric] += credit
    return adjusted


def submenu_machine_type(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("MACHINE TYPE & FAILOVER MANAGER")
        print(f" {CYAN}Loading VM machine details...{NC}", flush=True)
        current_mt = get_instance_machine_type(vm)
        status = ((get_vm_info(vm) or {}).get("status")) or "UNKNOWN"
        st_col = GREEN if status == "RUNNING" else RED
        clear_screen()
        print_header("MACHINE TYPE & FAILOVER MANAGER")
        print(f" Current Machine: {GREEN}{BOLD}{current_mt}{NC} | Status: {st_col}{BOLD}{status}{NC}\n")

        quotas = get_zone_quotas(vm.get("zone", ""), vm.get("project", ""))
        quotas = _machine_switch_quotas(quotas, current_mt, status)
        cpu_quotas = [
            f"{label} {int(quotas[key])}"
            for key, label in (("cpus_avail", "regional"), ("global_cpus_avail", "global"))
            if quotas.get(key) is not None
        ]
        if cpu_quotas:
            max_available = _max_quota_fit_cores(quotas)
            print(
                f" {RED}{BOLD}Max listed CPU allowed by quota: {max_available} vCPU"
                f" ({', '.join(cpu_quotas)} vCPU available){NC}\n"
            )
        else:
            print(f" {YELLOW}CPU quota data unavailable; machine availability cannot be verified.{NC}\n")

        ordered = _render_machine_table(current_mt=current_mt, quotas=quotas)
        print_menu_footer(show_reload=True, leading_newline=False)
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
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}")
            print_menu_footer(show_reload=True)
            print_divider()
            choice = read_input(" Select option [r, 0, q, default: r]: ").strip().lower() or "r"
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
        print_menu_footer(show_reload=True)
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


def _format_quota_summary(quotas: dict, *, req_cpus: int, req_ssd_gb: int) -> str:
    parts = []
    if quotas.get("cpus_avail") is not None:
        val = int(quotas["cpus_avail"])
        txt = f"Regional vCPUs avail: {val}"
        parts.append(f"{RED}{txt}{NC}" if val < req_cpus else txt)
    if quotas.get("global_cpus_avail") is not None:
        val = int(quotas["global_cpus_avail"])
        txt = f"Global vCPUs avail: {val}"
        parts.append(f"{RED}{txt}{NC}" if val < req_cpus else txt)
    if quotas.get("ssd_avail_gb") is not None:
        val = int(quotas["ssd_avail_gb"])
        txt = f"SSD (pd-balanced) avail: {val}GB"
        parts.append(f"{RED}{txt} (< {req_ssd_gb}GB default){NC}" if val < req_ssd_gb else txt)
    if quotas.get("disks_avail_gb") is not None:
        parts.append(f"Standard Disk avail: {int(quotas['disks_avail_gb'])}GB")
    return " | ".join(parts)


def submenu_create_vm(project: str) -> dict | None:
    preset = load_vm_preset()
    boot_cfg = preset["disks"]["boot"]
    preset_gen = preset["disks"]["general"]
    boot_size_gb = int(boot_cfg["size_gb"])

    clear_screen()
    print_header("CREATE NEW GCP BUILD VM")
    print(f" Specifications:\n   - Boot Disk: {GREEN}{boot_size_gb}GB {boot_cfg['type']} ({boot_cfg['role']}){NC}")
    print(f"   - OS Image:  {GREEN}Selectable: Ubuntu 22.04 / 24.04 / 26.04 / Debian 12-13 (x86_64){NC}")
    print(f"   - Machine:   {GREEN}Selectable: up to 32 cores (checked vs project quota){NC}")
    print(f"   - Data Disk: {GREEN}Optional (External attachment){NC}")
    print_divider()

    if not ensure_compute_api(project, auto_enable=True):
        pause()
        return None

    existing_vms = [v["name"] for v in discover_instances(project)]
    base_name = str(preset.get("default_instance_name") or "rom-build-farm")
    if base_name not in existing_vms:
        default_name = base_name
    else:
        idx = 2
        while f"{base_name}-{idx}" in existing_vms:
            idx += 1
        default_name = f"{base_name}-{idx}"

    new_vm = read_input(f"\nEnter VM name [default: {default_name}, q=quit]: ").strip() or default_name

    os_images = get_os_images()
    img_family = os_images[0]["family"]
    img_project = os_images[0]["project"]
    img_label = os_images[0]["name"]
    if os_images:
        print("\n Select OS Image (x86_64):")
        for oi, ocfg in enumerate(os_images, 1):
            print(f"   {GREEN}{oi}){NC} {ocfg['name']}  {CYAN}[{ocfg['family']}]{NC}")
        custom_os_idx = str(len(os_images) + 1)
        print(f"   {GREEN}{custom_os_idx}){NC} Custom image family & project")
        while True:
            os_choice = read_input(f"Choose OS 1-{custom_os_idx} [default: 1 ({os_images[0]['family']}), q=quit]: ").strip() or "1"
            if os_choice == custom_os_idx:
                img_family = read_input(f"Enter image family [default: {os_images[0]['family']}]: ").strip() or os_images[0]["family"]
                img_project = read_input(f"Enter image project [default: {os_images[0]['project']}]: ").strip() or os_images[0]["project"]
                img_label = f"{img_family} ({img_project})"
                break
            if os_choice.isdigit() and 1 <= int(os_choice) <= len(os_images):
                sel_os = os_images[int(os_choice) - 1]
                img_family, img_project, img_label = sel_os["family"], sel_os["project"], sel_os["name"]
                break
            print(f"{RED}Invalid OS choice.{NC}")

    print("\n Select Region & Zone (Lowest-cost Tier 1 regions):")
    zone_entries = get_zone_presets()
    zone_map: dict[str, str] = {}
    default_z_idx = "1"
    for zi, zcfg in enumerate(zone_entries, 1):
        zn = zcfg["zone"]
        zone_map[str(zi)] = zn
        if zn == DEFAULT_ZONE:
            default_z_idx = str(zi)
        print(f"   {GREEN}{zi}){NC} {zn:<15} ({zcfg['name']})")
    custom_z_idx = str(len(zone_entries) + 1)
    print(f"   {GREEN}{custom_z_idx}){NC} Custom zone")
    while True:
        z_choice = read_input(f"Choose zone 1-{custom_z_idx} [default: {default_z_idx} ({DEFAULT_ZONE}), q=quit]: ").strip() or default_z_idx
        if z_choice == custom_z_idx:
            new_zone = read_input(f"Enter custom GCP zone [default: {DEFAULT_ZONE}]: ").strip() or DEFAULT_ZONE
            break
        if z_choice in zone_map:
            new_zone = zone_map[z_choice]
            break
        print(f"{RED}Invalid zone choice.{NC}")

    print(f"\n>>> Checking project & Free Trial quotas in {new_zone}...", flush=True)
    quotas = get_zone_quotas(new_zone, project)
    req_cpus = machine_type_core_count(DEFAULT_MACHINE_TYPE) or 16
    req_ssd = int(preset_gen["size_gb"])
    q_line = _format_quota_summary(quotas, req_cpus=req_cpus, req_ssd_gb=req_ssd)
    if q_line:
        print(f" {CYAN}Quotas ({quotas['region']}):{NC} {q_line}")

    print("\n Machine Type:\n")
    ordered = _render_machine_table(quotas=quotas)
    fitting = [m for m in ordered if not machine_quota_issue(m, quotas)]
    if DEFAULT_MACHINE_TYPE in fitting:
        rec_mt = DEFAULT_MACHINE_TYPE
    elif fitting:
        max_fit_cores = max(machine_type_core_count(m) or 0 for m in fitting)
        best_tier = [m for m in fitting if (machine_type_core_count(m) or 0) == max_fit_cores]
        tier_default = DEFAULT_MACHINE_TYPES.get(f"{max_fit_cores}-core", "")
        if tier_default in best_tier:
            rec_mt = tier_default
        else:
            def_family = DEFAULT_MACHINE_TYPE.split("-", 1)[0]
            rec_mt = next((m for m in best_tier if m.startswith(f"{def_family}-")), best_tier[-1])
    else:
        rec_mt = DEFAULT_MACHINE_TYPE
    default_mt_idx = str(ordered.index(rec_mt) + 1) if rec_mt in ordered else "1"
    if rec_mt != DEFAULT_MACHINE_TYPE:
        print(f" {YELLOW}Free Trial / quota note:{NC} Auto-selected {BOLD}{rec_mt}{NC} (fits current vCPU quota).")

    while True:
        mt_choice = read_input(f"Choose machine type 1-{len(ordered)} [default: {default_mt_idx} ({rec_mt}), q=quit]: ").strip() or default_mt_idx
        if not mt_choice.isdigit() or not (1 <= int(mt_choice) <= len(ordered)):
            print(f"{RED}Invalid machine type choice.{NC}")
            continue
        new_mt = ordered[int(mt_choice) - 1]
        cpu_issue = machine_quota_issue(new_mt, quotas)
        if not cpu_issue:
            break
        print(f" {RED}[QUOTA WARNING]{NC} {new_mt} exceeds quota ({cpu_issue}).")
        if read_input(" Continue with this machine anyway? [y/N, default: N]: ").strip().lower() in ("y", "yes"):
            break

    disk_size_gb = int(preset_gen["size_gb"])
    disk_type = str(preset_gen["type"])

    attach_disk = read_input("\nAttach data disk? [y/N, default: N, e=abort]: ").strip().lower() in ("y", "yes")
    new_disk = ""
    if attach_disk:
        new_disk = read_input(f"Data disk name [default: {DEFAULT_GENERAL_DISK}, q=quit]: ").strip() or DEFAULT_GENERAL_DISK
        ssd_avail = quotas.get("ssd_avail_gb")
        if disk_type in ("pd-balanced", "pd-ssd") and ssd_avail is not None and disk_size_gb > int(ssd_avail):
            max_ssd = max(0, int(ssd_avail))
            hdd_avail = quotas.get("disks_avail_gb")
            max_hdd = max(0, int(hdd_avail) - boot_size_gb) if hdd_avail is not None else disk_size_gb
            print(f"\n {RED}[OVER QUOTA]{NC} Default {disk_size_gb}GB {disk_type} exceeds available SSD quota ({RED}{max_ssd}GB{NC}).")
            if max_ssd >= 50:
                print(f"   {GREEN}1){NC} Resize to {max_ssd}GB {disk_type} (fits remaining SSD quota)")
            print(f"   {GREEN}2){NC} Switch data disk to pd-standard HDD (up to {max_hdd}GB free)")
            print(f"   {GREEN}3){NC} Custom size in GB")
            print(f"   {GREEN}4){NC} Skip data disk")
            d_opt = read_input(f" Choose option [1-4, default: {'1' if max_ssd >= 50 else '4'}]: ").strip() or ("1" if max_ssd >= 50 else "4")
            if d_opt == "1" and max_ssd >= 50:
                disk_size_gb = max_ssd
            elif d_opt == "2":
                disk_type = "pd-standard"
                disk_size_gb = min(disk_size_gb, max_hdd) if hdd_avail is not None else disk_size_gb
            elif d_opt == "3":
                raw_sz = read_input(f" Enter disk size in GB [default: {max_ssd or disk_size_gb}]: ").strip()
                disk_size_gb = int(raw_sz) if raw_sz.isdigit() and int(raw_sz) > 0 else (max_ssd or disk_size_gb)
            else:
                attach_disk = False
                new_disk = ""

    issues, _ = check_vm_create_quotas(new_zone, new_mt, disk_size_gb if attach_disk else 0, disk_type, project=project)
    print(f"\n{YELLOW}Ready to create VM:{NC}\n  Instance: {BOLD}{new_vm}{NC} | OS: {BOLD}{img_family}{NC} | Zone: {BOLD}{new_zone}{NC} | Type: {BOLD}{new_mt}{NC}")
    if attach_disk:
        print(f"  Data Disk: {BOLD}{new_disk}{NC} ({disk_size_gb}GB {disk_type})")
    if issues:
        print(f"  {RED}Quota Warnings:{NC}")
        for iss in issues:
            print(f"    - {iss}")
    if read_input("\nProceed with VM creation? [Y/n, default: Y, e=abort]: ").strip().lower() in ("n", "no", "q"):
        return None

    created = create_new_vm(
        name=new_vm, zone=new_zone, machine_type=new_mt,
        data_disk=new_disk, project=project,
        data_disk_size_gb=disk_size_gb if attach_disk else 0,
        data_disk_type=disk_type if attach_disk else "",
        image_family=img_family,
        image_project=img_project,
    )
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
        print_menu_footer(show_reload=True)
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
        print(f"{RED}Invalid selection.{NC}")
        pause()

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
        print(f"\n{YELLOW}>>> Deletion aborted.{NC}")
        pause()
        return False

    if delete_vm_instance(name=target_name, zone=target_zone, boot_disk=boot_disk_name, delete_disks=disks_to_delete, project=project):
        remaining = [v for v in discover_instances(project) if v["name"] != target_name]
        if remaining:
            save_active_vm(remaining[0]["name"], remaining[0]["zone"], project, remaining[0]["general_disk"], remaining[0].get("machine_type", ""))
        else:
            save_active_vm("", "", project, DEFAULT_GENERAL_DISK, "")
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
            print(f"\n   {YELLOW}No VMs found in project {project}.{NC}")
            print_menu_footer(show_reload=True)
            print_divider()
            c = read_input(" Select option [r, 0, q, default: r]: ").strip().lower() or "r"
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
        print_menu_footer(show_reload=True)
        print_divider()

        pwr_num = read_input(f" Enter VM number 1-{len(all_vms)}, r or 0/q [default: 1]: ").strip().lower() or "1"
        if pwr_num == "0":
            return
        if pwr_num == "r":
            vms = discover_instances(project, refresh=True)
            continue
        if pwr_num.isdigit() and 1 <= int(pwr_num) <= len(all_vms):
            tv = all_vms[int(pwr_num) - 1]
            t_dict = {"instance": tv["name"], "zone": tv["zone"], "project": project, "general_disk": tv.get("general_disk", DEFAULT_GENERAL_DISK)}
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
        print(f" Actions:\n {GREEN}1){NC} Select VM\n {GREEN}2){NC} Create VM\n {GREEN}3){NC} Delete VM\n {GREEN}4){NC} Start, Stop or Restart VM\n {GREEN}5){NC} Google Account\n {GREEN}6){NC} Billing & Credits\n {GREEN}7){NC} Post Release to Telegram")
        print_menu_footer(show_reload=True)
        print_divider()

        choice = read_input(" Select 1-7, 0, r or q [default: 0]: ").strip().lower()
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
        elif choice == "7":
            submenu_tg_post()
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()

"""Monitoring, Downloads, Upload Links, Auth, and SSH Console Menus."""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from cli.infra.disk import MOUNT_POINTS, resolve_build_disk
from cli.infra.download import (
    ARTIFACT_NAMES,
    download_log_smart,
    download_single_log,
    find_remote_artifacts,
    parse_selection,
    pull_one_artifact,
)
from cli.infra.gcloud import REPO_ROOT, check_gcloud_auth, load_vm_preset, login_gcloud
from cli.infra.link import UploadLink, parse_upload_link, sync_links_from_vm
from cli.infra.monitor import (
    collect_build_status,
    follow_live_logs,
    get_running_build_processes,
    list_active_jobs,
    list_available_build_logs,
    read_metadata_state,
    scan_log_for_errors,
    stop_active_build,
    view_log_snapshot,
)
from cli.infra.runner import (
    attach_tmux_session,
    check_build_slot,
    deploy_watchdog,
    dispatch_build,
    net_speed_setup_cmd,
)
from cli.infra.ssh import is_vm_running, vm_exec, vm_exec_tty
from cli.infra.vm import ensure_running, get_vm_info, get_vm_ip, machine_type_core_count, start_vm, stop_vm
from cli.ui.prompts import (
    BOLD, CYAN, DIM, GREEN, NC, RED, YELLOW,
    clear_screen, pause, print_divider, print_header, print_kv, print_menu_footer, print_thin_divider,
    prompt_auto_shutdown, prompt_reupload_options, read_input, wait_keypress_timeout,
)
from shared.config import env_truthy, load_config


def require_vm_running(vm: dict, action: str = "continue") -> bool:
    if is_vm_running(vm):
        return True
    print(f"\n>>> VM '{vm['instance']}' is currently powered OFF.")
    print(f">>> Please start the VM first to {action}.")
    return False


def _ensure_vm_online(vm: dict, action: str) -> bool:
    if is_vm_running(vm):
        return True
    clear_screen()
    print_header("VM OFFLINE")
    print(f" {YELLOW}>>> VM '{vm['instance']}' is currently powered OFF.{NC}")
    answer = read_input(f"\n Power on VM now to {action}? [Y/n, default: Y, e=abort]: ").strip().lower()
    if answer in ("n", "no", "q", "quit", "exit"):
        return False
    print(f"\n>>> Powering on VM '{vm['instance']}'...")
    return start_vm(vm) and is_vm_running(vm)


def _keep_vm_online_after_download(vm: dict, reason: str) -> None:
    """Activate idle watchdog + pending marker and notify ONLINE when download stays alive."""
    deploy_watchdog(vm)
    vm_exec(
        vm,
        "sudo rm -f /run/gcp-build-poweroff 2>/dev/null || true; "
        "date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true",
        check=False,
        timeout=10,
    )
    try:
        from shared.notify import notify_vm_status

        notify_vm_status("ONLINE", reason=reason, host=vm.get("instance", ""))
    except Exception:
        pass


def run_download_with_lifecycle(
    vm: dict,
    download_fn: Callable[[], bool],
    *,
    auto_shutdown: bool,
) -> bool:
    """Execute download with ROM-matching success/error/cancel VM shutdown behavior."""
    cancelled = False
    ok = False
    try:
        ok = bool(download_fn())
    except KeyboardInterrupt:
        cancelled = True

    if cancelled:
        print(f"\n{YELLOW}>>> [CANCELLED] Download was cancelled before completion.{NC}")
        print(f"{YELLOW}>>> Download cancelled. Keeping VM online for inspection (powers off after 30 minutes of idle).{NC}")
        _keep_vm_online_after_download(
            vm,
            "Download cancelled. Keeping VM online for inspection; will auto-shutdown after 30 minutes of idle.",
        )
        return False

    if not ok:
        print(f"\n{YELLOW}>>> Download failed. Keeping VM online for inspection (powers off after 30 minutes of idle).{NC}")
        _keep_vm_online_after_download(
            vm,
            "Download failed. Keeping VM online for inspection; will auto-shutdown after 30 minutes of idle.",
        )
        return False

    print(f"\n{GREEN}>>> [SUCCESS] Download completed successfully!{NC}")
    if not auto_shutdown:
        print(f"{CYAN}>>> VM will remain alive and automatically power off after 30 minutes of idle.{NC}")
        _keep_vm_online_after_download(
            vm,
            "Auto-shutdown disabled for this download. VM stays online and powers off after 30 minutes of idle.",
        )
        return True

    active_res = vm_exec(vm, "[ -e /run/gcp-build-active ] && echo ACTIVE || true", check=False, timeout=10)
    if "ACTIVE" in (active_res.stdout or ""):
        print(f"\n{YELLOW}>>> An active build/upload is still running on '{vm['instance']}'; skipping download auto-shutdown.{NC}")
        return True

    print(f"\n{YELLOW}>>> Download succeeded. Auto-shutdown requested in 10 seconds.{NC}")
    print(f"{YELLOW}>>> Press any key to cancel shutdown and keep the VM online for inspection...{NC}")
    if wait_keypress_timeout(10.0):
        print(f"\n{GREEN}>>> Auto-shutdown cancelled by user. Keeping VM online.{NC}")
        _keep_vm_online_after_download(
            vm,
            "Auto-shutdown cancelled by user after: Download succeeded. VM stays online (30-min idle watchdog active).",
        )
        return True

    print(f"\n{GREEN}>>> Powering off VM...{NC}")
    stop_vm(vm, reason="Download finished; powering off VM.")
    return True


def download_artifacts(
    vm: dict,
    artifact_type: str,
    target_path: str = "",
    selection: str | None = None,
    *,
    prompt_shutdown: bool = False,
) -> bool:
    if not require_vm_running(vm, f"download {ARTIFACT_NAMES.get(artifact_type, artifact_type)}"):
        return False

    from cli.infra.tool import sync_env_to_vm

    if not sync_env_to_vm(vm):
        print(">>> Error: Could not sync the local environment to the VM; download cancelled.")
        return False

    local_dir = REPO_ROOT / "downloads" / artifact_type
    if artifact_type == "log":
        auto_shutdown = False
        if prompt_shutdown:
            ans = prompt_auto_shutdown("download ends")
            if ans is None:
                return False
            auto_shutdown = ans
            return run_download_with_lifecycle(
                vm,
                lambda: download_log_smart(vm, target_path, local_dir),
                auto_shutdown=auto_shutdown,
            )
        return download_log_smart(vm, target_path, local_dir)

    artifacts = find_remote_artifacts(vm, artifact_type)
    if not artifacts:
        print(f">>> No {ARTIFACT_NAMES.get(artifact_type, artifact_type)} found on {vm['instance']}.")
        return False

    if selection is None:
        print(f"\nAvailable {ARTIFACT_NAMES.get(artifact_type, artifact_type)} on VM:")
        for idx, (size, path) in enumerate(artifacts, 1):
            print(f"  {idx}) [{size}] {path}")
        print_menu_footer(extra_items=(("a", "All", GREEN),))
        selection = read_input(f"\nSelect files [1-{len(artifacts)}, comma-separated, or 'a' for ALL, default: 1]: ").strip() or "1"
        if selection == "0":
            return False

    indices = parse_selection(selection, len(artifacts))
    if not indices:
        print(">>> No matching selection.")
        return False

    auto_shutdown = False
    if prompt_shutdown:
        ans = prompt_auto_shutdown("download ends")
        if ans is None:
            return False
        auto_shutdown = ans

    def _pull_selected() -> bool:
        ok = True
        for idx in indices:
            _sz, path = artifacts[idx]
            if not pull_one_artifact(vm, path, local_dir, label=ARTIFACT_NAMES.get(artifact_type, "Artifact")):
                ok = False
        return ok

    if prompt_shutdown:
        return run_download_with_lifecycle(vm, _pull_selected, auto_shutdown=auto_shutdown)
    return _pull_selected()


def _download_with_pause(vm: dict, artifact_type: str, label: str) -> None:
    if _ensure_vm_online(vm, f"download {label}"):
        download_artifacts(vm, artifact_type, prompt_shutdown=True)
    pause()


def run_existing_artifact_action(
    vm: dict,
    artifact_type: str,
    action: str,
    artifact_label: str,
    device_selector: Callable[[], str],
) -> None:
    """Mount build disks, select an existing artifact, then download or re-upload it."""
    if action not in ("download", "reupload"):
        raise ValueError(f"Unsupported existing-artifact action: {action}")
    action_label = "Download" if action == "download" else "Re-upload"
    target_type = "linux" if artifact_type.startswith("linux-") else artifact_type
    device = device_selector()
    if not device:
        return
    if not check_build_slot(vm):
        pause()
        return
    if action == "download":
        from cli.infra.tool import sync_env_to_vm

        if not sync_env_to_vm(vm):
            print(">>> Error: Could not sync the local environment to the VM; download cancelled.")
            pause()
            return

    resolved = resolve_build_disk(vm, target_type)
    mount_point = resolved["mount_point"]
    print(f"\n>>> Preparing {artifact_label} storage at {mount_point} for {action_label.lower()}...", flush=True)
    if not ensure_running(vm, resolved["disk"], mount_point):
        print(f"{RED}>>> Could not start the VM or mount {artifact_label} storage. {action_label} cancelled.{NC}")
        pause()
        return

    artifacts = find_remote_artifacts(vm, artifact_type, search_roots=(mount_point,))
    if device != "all":
        device_path = f"/out/target/product/{device}/"
        artifacts = [
            artifact
            for artifact in artifacts
            if device_path in artifact[1]
            or (artifact_type == "kernel" and "/out/kernel/" in artifact[1])
        ]
    clear_screen()
    print_header(f"{action_label.upper()} EXISTING {artifact_label.upper()} ({device})", vm["instance"])
    if not artifacts:
        print(f"{RED}>>> No existing {artifact_label} artifacts found on the VM.{NC}")
        pause()
        return

    print(f" Select an existing {artifact_label} artifact:\n")
    for idx, (size, path) in enumerate(artifacts, 1):
        print(f"   {GREEN}{idx}){NC} [{size}] {Path(path).name}")
        print(f"      {DIM}{path}{NC}")
    print_menu_footer()
    if action == "reupload":
        print(f"{DIM}Tip: select multiple files with commas (e.g. 1,2). The ROM zip is always uploaded first.{NC}")
        prompt_text = f"\n Select file(s) to {action_label.lower()} [0-{len(artifacts)}, e.g. 1 or 1,2, default: 0]: "
    else:
        prompt_text = f"\n Select file to {action_label.lower()} [0-{len(artifacts)}, default: 0]: "
    choice = read_input(prompt_text).strip() or "0"
    if choice == "0":
        return
    if action == "reupload":
        selected_indices: list[int] = []
        for token in re.split(r"[\s,]+", choice):
            if not token:
                continue
            try:
                selected_idx = int(token) - 1
            except ValueError:
                selected_idx = -1
            if not 0 <= selected_idx < len(artifacts):
                print(f"{RED}Invalid choice.{NC}")
                pause()
                return
            if selected_idx not in selected_indices:
                selected_indices.append(selected_idx)
        if not selected_indices:
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return
        from cli.targets.android import is_main_upload_zip

        selected_items = [artifacts[idx] for idx in selected_indices]
        primary = next((item for item in selected_items if is_main_upload_zip(item[1])), selected_items[0])
        extra_artifacts = [item for item in selected_items if item is not primary]
        size, remote_path = primary
    else:
        try:
            selected_idx = int(choice) - 1
            if not 0 <= selected_idx < len(artifacts):
                raise ValueError
        except ValueError:
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return
        size, remote_path = artifacts[selected_idx]
        extra_artifacts = []
    if action == "download":
        print(f"\n Artifact : {Path(remote_path).name} ({size})")
        auto_shutdown = prompt_auto_shutdown("download ends")
        if auto_shutdown is None:
            return
        run_download_with_lifecycle(
            vm,
            lambda: pull_one_artifact(
                vm,
                remote_path,
                REPO_ROOT / "downloads" / "artifacts",
                label=artifact_label,
            ),
            auto_shutdown=auto_shutdown,
        )
        pause()
        return

    from cli.targets.android import _reupload_remote_subdir

    remote_subdir = _reupload_remote_subdir(remote_path, device)
    print(f"\n Artifact    : {Path(remote_path).name}")
    if extra_artifacts:
        print(f" Additional  : {', '.join(Path(item[1]).name for item in extra_artifacts)}")
    print(f" Device      : {device}")
    print(f" Destination : {remote_subdir}")
    destination = read_input(f" Destination folder [default: {remote_subdir}]: ").strip()
    if destination:
        remote_subdir = destination.strip("/")

    opts = prompt_reupload_options(f"{Path(remote_path).name} ({size})")
    if not opts:
        pause()
        return

    target_configs = load_config(target_type)
    variant = next(
        (str(config["default_variant"]) for config in target_configs.values() if config.get("default_variant")),
        "",
    )
    if not variant:
        raise ValueError(f"No default build variant configured for {target_type}.")

    ok = dispatch_build(
        vm,
        target_type=target_type,
        name="",
        version="",
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        reupload_path=remote_path,
        reupload_remote_subdir=remote_subdir,
        reupload_extra_paths=[item[1] for item in extra_artifacts],
    )
    if not ok:
        print(f"{RED}>>> Re-upload did not complete successfully.{NC}")
    pause()


def submenu_download_rom(vm: dict) -> None:
    _download_with_pause(vm, "rom", "cooked ROMs")


def submenu_download_recovery(vm: dict) -> None:
    _download_with_pause(vm, "recovery", "recovery builds")


def submenu_download_kernel(vm: dict) -> None:
    _download_with_pause(vm, "kernel", "kernel builds")


def submenu_download_port_rom(vm: dict) -> None:
    _download_with_pause(vm, "port_rom", "Port ROM builds")


def submenu_download_linux(vm: dict) -> None:
    from cli.targets.linux import submenu_download_linux as _linux_dl
    _linux_dl(vm, _download_with_pause)


submenu_download_port = submenu_download_linux


def submenu_download_log(vm: dict) -> None:
    _download_with_pause(vm, "log", "build logs")


def submenu_live_tmux(vm: dict) -> None:
    if not require_vm_running(vm, "attach to the build session"):
        pause()
        return
    clear_screen()
    print_header("LIVE BUILD SESSION (TMUX)")
    jobs = list_active_jobs(vm)["jobs"]
    if not jobs:
        print(">>> No active tmux build session found.")
        pause()
        return
    if len(jobs) == 1:
        chosen = jobs[0]
    else:
        print(f" {BOLD}{len(jobs)} active build session(s):{NC}\n")
        for idx, job in enumerate(jobs, 1):
            phase = job.get("phase") or "RUNNING"
            loc = f"{job.get('disk')}@{job.get('mount_point')}" if job.get("disk") else (job.get("mount_point") or "")
            print(f"   {GREEN}{idx}){NC} {job.get('label') or job.get('job_id')}  [{YELLOW}{phase}{NC}]")
            if loc:
                print(f"      {DIM}{job.get('tmux_session')} | {loc}{NC}")
        print_menu_footer()
        print_divider()
        sel = read_input(f" Select session [1-{len(jobs)}, 0/q, default: 1]: ").strip().lower() or "1"
        if sel == "0":
            return
        if not sel.isdigit() or not (1 <= int(sel) <= len(jobs)):
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return
        chosen = jobs[int(sel) - 1]
    sess = str(chosen.get("tmux_session") or "rom-build")
    print(f">>> Attaching to '{sess}'... (Detach: Ctrl+B then D)\n")
    if attach_tmux_session(vm, session_name=sess) != 0:
        pause()


def run_downloads_menu(vm: dict) -> None:
    recovery_names = " / ".join(
        str(cfg["name"]) for cfg in load_config("recovery").values()
    )
    linux_names = " / ".join(
        str(cfg["name"]) for cfg in load_config("linux").values()
    )
    while True:
        clear_screen()
        print_header("DOWNLOAD ARTIFACTS & LOGS TO LOCAL")
        print(" Download built ROMs, recoveries, kernels, or build logs from VM:\n")
        print(f"   {GREEN}1){NC} Download Cooked ROMs (.zip)")
        print(f"   {GREEN}2){NC} Download Port ROMs (.zip)")
        print(f"   {GREEN}3){NC} Download Recoveries ({recovery_names} .zip/.img)")
        print(f"   {GREEN}4){NC} Download Standalone Kernels (AnyKernel3 / boot / dtbo)")
        print(f"   {GREEN}5){NC} Download Linux OS ({linux_names})")
        print(f"   {GREEN}6){NC} Download Build Logs (.log)")
        print_menu_footer()
        print_divider()

        choice = read_input(" Select option [0-6, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice == "1" and _ensure_vm_online(vm, "download cooked ROMs"):
            download_artifacts(vm, "rom", prompt_shutdown=True)
            pause()
        elif choice == "2" and _ensure_vm_online(vm, "download Port ROMs"):
            download_artifacts(vm, "port_rom", prompt_shutdown=True)
            pause()
        elif choice == "3" and _ensure_vm_online(vm, "download recovery builds"):
            download_artifacts(vm, "recovery", prompt_shutdown=True)
            pause()
        elif choice == "4" and _ensure_vm_online(vm, "download kernel builds"):
            download_artifacts(vm, "kernel", prompt_shutdown=True)
            pause()
        elif choice == "5":
            submenu_download_linux(vm)
        elif choice == "6" and _ensure_vm_online(vm, "download build logs"):
            logs = list_available_build_logs(vm)
            if not logs:
                download_artifacts(vm, "log", prompt_shutdown=True)
                pause()
                continue
            print("\nAvailable build logs on VM:")
            for idx, entry in enumerate(logs, 1):
                sz = f"{entry['size'] / 1024:.1f}KB" if entry["size"] < 1024 * 1024 else f"{entry['size'] / (1024 * 1024):.1f}MB"
                print(f"  {idx}) [{sz}] {entry['path']}")
            print_menu_footer(extra_items=(("a", "All", GREEN),))
            sel = read_input(f"\nSelect logs [1-{len(logs)}, comma-separated, 'a' for ALL, default: 1]: ").strip() or "1"
            if sel != "0":
                picked = parse_selection(sel, len(logs))
                if not picked:
                    print(">>> No matching selection.")
                else:
                    auto_shutdown = prompt_auto_shutdown("download ends")
                    if auto_shutdown is not None:
                        run_download_with_lifecycle(
                            vm,
                            lambda: all(download_single_log(vm, logs[i]["path"]) for i in picked),
                            auto_shutdown=auto_shutdown,
                        )
            pause()
        elif choice not in ("1", "2", "3", "4", "5", "6"):
            print(f"{RED}Invalid choice.{NC}")
            pause()


def _print_upload_history(links: list[str]) -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    provider_order = {"gofile": 0, "sourceforge": 1, "filebin": 2}
    batches: dict[tuple[datetime, str], list[UploadLink]] = {}
    older_records: list[str] = []
    for line in links:
        if entry := parse_upload_link(line):
            batches.setdefault((entry.timestamp, entry.target), []).append(entry)
        else:
            older_records.append(line)

    previous_day = None
    ordered_batches = sorted(batches.items(), key=lambda item: (-item[0][0].timestamp(), item[0][1]))
    for (stamp, target), entries in ordered_batches:
        local_stamp = stamp.astimezone(ist)
        if local_stamp.date() != previous_day:
            print(f"\n {BOLD}{local_stamp:%d %b %Y} · IST{NC}")
            previous_day = local_stamp.date()

        target_label = " / ".join(target.split("/")) or "Build artifacts"
        entries.sort(key=lambda entry: (provider_order.get(entry.provider.casefold(), 3), entry.provider, entry.url))
        artifact = next((entry.artifact for entry in entries if entry.artifact and entry.artifact != target), "")
        print(f"  {DIM}{local_stamp:%H:%M:%S}{NC}  {BOLD}{target_label}{NC}")
        if artifact:
            print(f"            {artifact}")
        for entry in entries:
            print(f"            {entry.provider:<11}  {CYAN}{entry.url}{NC}")
            if entry.artifact and entry.artifact not in (target, artifact):
                print(f"                         {DIM}{entry.artifact}{NC}")
        print()

    if older_records:
        print(f"\n {BOLD}Other saved links{NC}")
        for line in older_records:
            print(f"  {line}")


def submenu_upload_links(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("DOWNLOAD LINKS", vm["instance"])
        print(" Refreshing download links…", flush=True)
        links = sync_links_from_vm(vm)
        clear_screen()
        print_header("DOWNLOAD LINKS", vm["instance"])
        if not links:
            print(f" {YELLOW}No upload links recorded yet.{NC}")
        else:
            _print_upload_history(links)
        print_menu_footer(show_reload=True)
        print_divider()
        choice = read_input(" Select [r, 0/q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return


def show_farm_specs(vm: dict) -> None:
    info = get_vm_info(vm)
    machine = ((info.get("machineType", "") or "").rstrip("/").split("/")[-1]) if info else "unknown"
    vcpus = machine_type_core_count(machine)
    custom_mem = re.search(r"-custom-\d+-(\d+)$", machine)
    if custom_mem:
        memory_gb = int(custom_mem.group(1)) // 1024
    elif vcpus:
        mult = 8 if "highmem" in machine else (1 if "highcpu" in machine else 4)
        memory_gb = vcpus * mult
    else:
        memory_gb = None
    boot_size = load_vm_preset()["disks"]["boot"]["size_gb"]
    print_divider()
    print(f"{BOLD} GCP Build Farm Specifications & Architecture{NC}")
    print_divider()
    print(f" Instance          : {BOLD}{vm['instance']}{NC}")
    print(f" Zone              : {vm.get('zone', 'unknown')}")
    print(f" Machine Type      : {BOLD}{machine}{NC}")
    print(f" Allocated CPU     : {GREEN}{f'{vcpus} vCPU' if vcpus else 'Unavailable'}{NC}")
    print(f" Allocated Memory  : {GREEN}{f'{memory_gb} GB RAM' if memory_gb else 'Unavailable'}{NC}")
    print(f" Boot Disk         : {boot_size} GB (OS + ccache)")
    print(f" General Disk      : {vm.get('general_disk') or 'not configured'} -> {', '.join(MOUNT_POINTS.values())}")
    print_divider()


def _print_build_dashboard(vm: dict) -> dict:
    clear_screen()
    print_header("VM BUILD STATUS & TELEMETRY DASHBOARD", vm["instance"])
    print(f" {CYAN}Querying remote build status & progress...{NC}", flush=True)
    data = collect_build_status(vm)
    clear_screen()
    print_header("VM BUILD STATUS & TELEMETRY DASHBOARD", vm["instance"])

    status = data.get("status", "UNKNOWN")
    active_jobs = data.get("active_jobs") or []
    soong_holder = data.get("soong_holder") or {}
    is_active = bool(active_jobs) or ("RUNNING" in status.upper() and data.get("proc_count", 0) > 0) or ("RUNNING" in status.upper() and "ACTIVE" in data.get("watchdog", "").upper())
    data["active"] = is_active
    st_color = GREEN if "SUCCESS" in status.upper() else (RED if ("FAIL" in status.upper() or "STOPPED" in status.upper()) else (YELLOW if "RUNNING" in status.upper() else CYAN))
    print_kv("Build Status", status, st_color, width=16)
    if active_jobs:
        print(f"\n {BOLD}Active Jobs ({len(active_jobs)}):{NC}")
        print_thin_divider()
        for idx, job in enumerate(active_jobs, 1):
            phase = str(job.get("phase") or "RUNNING")
            ph_col = GREEN if phase == "BUILDING" else (YELLOW if "WAIT" in phase else CYAN)
            loc = f"{job.get('disk')}@{job.get('mount_point')}" if job.get("disk") else ""
            print(f"   {idx}) {BOLD}{job.get('label') or job.get('job_id')}{NC}  [{ph_col}{phase}{NC}]  {DIM}{loc}{NC}")
        if soong_holder.get("label"):
            print(f"   {DIM}Soong Lock: {soong_holder['label']}{NC}")
        print_thin_divider()
    if data.get("target"):
        print_kv("Target Build", data["target"], BOLD, width=16)
    print_kv("Watchdog", data.get("watchdog", "INACTIVE"), GREEN if "BUSY" in data.get("watchdog", "") else YELLOW, width=16)
    print_kv("Net Speed", data.get("net_speed", "N/A"), CYAN, width=16)
    print_kv("Log Path", f"{data.get('log_path') or 'none'} ({data.get('log_size', 'N/A')})", CYAN, width=16)
    if data.get("progress") and data["progress"] != "N/A":
        print_kv("Progress", data["progress"], GREEN, width=16)

    if data.get("errors"):
        print(f"\n {RED}{BOLD}>>> Detected Errors:{NC}")
        for err in data["errors"]:
            print(f"   {err}")

    if data.get("tail"):
        print(f"\n {BOLD}Recent Log Lines:{NC}")
        print_thin_divider()
        for line in data["tail"][-12:]:
            print(f"   {line}")
        print_thin_divider()
    return data


def _submenu_alternate_logs(vm: dict) -> None:
    logs = [entry["path"] for entry in list_available_build_logs(vm)]
    if not logs:
        clear_screen()
        print_header("CHOOSE ALTERNATE BUILD LOG")
        print(">>> No build logs found on VM.")
        pause()
        return

    while True:
        clear_screen()
        print_header("CHOOSE ALTERNATE BUILD LOG")
        for idx, p in enumerate(logs, 1):
            name = os.path.basename(p)
            tag = ""
            if name == "build.log":
                tag = f" {GREEN}[Current / Active]{NC}"
            elif name == "build.log.failed":
                tag = f" {RED}[Last Failed Build Log]{NC}"
            elif name == "build.log.prev":
                tag = f" {YELLOW}[Previous Run Before Restart]{NC}"
            elif "failed" in name:
                tag = f" {RED}[Archived Failure]{NC}"
            print(f"  {GREEN}{idx}){NC} {p}{tag}")
        print_menu_footer()
        print_divider()
        choice = read_input(f"Select log [1-{len(logs)}, 0/q]: ").strip().lower()
        if choice == "0":
            return
        if not choice.isdigit() or not (1 <= int(choice) <= len(logs)):
            continue
        chosen = logs[int(choice) - 1]
        print(f"\n Actions for: {chosen}")
        print(f"  {GREEN}1){NC} View in Pager (less)")
        print(f"  {GREEN}2){NC} Scan for Errors")
        print(f"  {GREEN}3){NC} Download (.log)")
        sub = read_input(" Select action [0-3, default: 1]: ").strip() or "1"
        if sub == "1":
            view_log_snapshot(vm, chosen)
            return
        if sub == "2":
            clear_screen()
            print_header("SCANNING BUILD LOG FOR COMPILATION ERRORS")
            scan_log_for_errors(vm, chosen)
            pause()
            return
        if sub == "3":
            download_artifacts(vm, "log", chosen)
            pause()
            return


def submenu_build_status(vm: dict) -> None:
    if not is_vm_running(vm):
        clear_screen()
        print_header("BUILD STATUS & ERROR LOGS (OFFLINE)")
        print(f" {YELLOW}>>> VM '{vm['instance']}' is currently powered OFF (Compute billing paused).{NC}\n")
        meta = read_metadata_state(vm)
        status = meta.get("last-build-status") or "NO_BUILD_RECORDED"
        stamp = meta.get("last-build-timestamp") or ""
        error = meta.get("last-build-error") or ""
        st_col = RED if "FAIL" in status.upper() else (GREEN if "SUCCESS" in status.upper() else YELLOW)
        print(f" {BOLD}LAST RECORDED STATUS :{NC} {st_col}{status}{NC}")
        if stamp:
            print(f" {BOLD}TIMESTAMP            :{NC} {CYAN}{stamp}{NC}")
        if error:
            print(f"\n {RED}{BOLD}>>> LAST DETECTED COMPILATION ERROR:{NC}")
            print_thin_divider()
            for line in error.splitlines():
                print(f"   {line}")
            print_thin_divider()

        local_logs = sorted(
            [*REPO_ROOT.glob("downloads/logs/*.log"), *Path.home().glob("Downloads/build_*.log")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        print(f"\n {GREEN}1){NC} Power on VM to view full interactive dashboard & live logs")
        if local_logs:
            print(f" {GREEN}2){NC} View most recent local build log ({local_logs[0].name})")
        print_menu_footer()
        print_divider()
        choice = read_input(" Select option [default: 1]: ").strip().lower()
        if choice == "0":
            return
        if choice == "2" and local_logs:
            subprocess.run(["less", "-R", str(local_logs[0])])
            return
        if choice in ("1", ""):
            if not start_vm(vm) or not is_vm_running(vm):
                pause()
                return
        else:
            return

    while True:
        data = _print_build_dashboard(vm)
        active = data.get("active", False)
        print()
        print(f" {GREEN}1){NC} {'Follow Live Build Log (Ctrl+C to stop)' if active else 'View Full Build Log (less)'}")
        print(f" {GREEN}2){NC} Download Build Log (.log)")
        print(f" {GREEN}3){NC} Scan Log for Errors (grep FAILED)")
        print(f" {GREEN}4){NC} Choose / View Alternate Build Log")
        print(f" {GREEN}5){NC} Stop Active Build")
        print_menu_footer(show_reload=True)
        print_divider()

        choice = read_input(" Select option [0-5, r, q, default: r]: ").strip().lower() or "r"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice == "1":
            follow_live_logs(vm, 400, data.get("log_path", "")) if active else view_log_snapshot(vm, data.get("log_path", ""))
        elif choice == "2":
            download_artifacts(vm, "log", data.get("log_path", ""))
            pause()
        elif choice == "3":
            clear_screen()
            print_header("SCANNING BUILD LOG FOR COMPILATION ERRORS")
            scan_log_for_errors(vm, data.get("log_path", ""))
            pause()
        elif choice == "4":
            _submenu_alternate_logs(vm)
        elif choice == "5":
            submenu_stop_build(vm)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def _net_speed_cmd() -> str:
    return (
        net_speed_setup_cmd()
        + "\nwhile true; do clear; "
        "echo '====================================================='; "
        "echo '       LIVE VM NETWORK SPEED (1s refresh)            '; "
        "echo '====================================================='; "
        "printf '  Speed : %s\\n' \"$(/usr/local/bin/vm_net_speed.sh 2>/dev/null || echo 'DL -- | UL --')\"; "
        "awk '/:/ { gsub(/:/, \" \"); if ($1 != \"lo\" && $1 !~ /^(veth|docker|br-|virbr)/) "
        "{ printf \"  %-8s RX: %.2f GB | TX: %.2f GB\\n\", $1, $2/1073741824, $10/1073741824 } }' /proc/net/dev; "
        "echo '-----------------------------------------------------'; echo 'Press Ctrl+C to return...'; sleep 1; done"
    )


def submenu_live_monitor(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("LIVE SYSTEM MONITOR")
        print(f" {GREEN}1){NC} {GREEN}htop{NC}      - Interactive colour CPU & RAM monitor")
        print(f" {GREEN}2){NC} {CYAN}top{NC}       - Standard UNIX process monitor")
        print(f" {GREEN}3){NC} {YELLOW}net speed{NC} - Live VM Download / Upload speed (MB/s)")
        print_menu_footer(show_reload=True)
        print_divider()

        choice = read_input(" Select monitor [0-3, r, q, default: 0]: ").strip().lower() or "0"
        if choice == "0":
            return
        if choice in ("r", "reload", "refresh"):
            continue
        if choice in ("1", "2", "3") and require_vm_running(vm, "monitor processes"):
            if choice == "1":
                vm_exec_tty(vm, "htop")
            elif choice == "2":
                vm_exec_tty(vm, "top")
            else:
                vm_exec_tty(vm, _net_speed_cmd())
        elif choice in ("1", "2", "3"):
            pause()


def submenu_stop_build(vm: dict) -> None:
    clear_screen()
    print_header("STOP / CANCEL RUNNING BUILD", vm["instance"])
    if not require_vm_running(vm, "stop build"):
        pause()
        return
    jobs = list_active_jobs(vm)["jobs"]
    if len(jobs) > 1:
        print(f"{YELLOW}>>> {len(jobs)} active jobs running:{NC}\n")
        for idx, job in enumerate(jobs, 1):
            print(f"   {GREEN}{idx}){NC} {job.get('label') or job.get('job_id')} [{job.get('phase') or 'RUNNING'}] ({job.get('tmux_session')})")
        print_menu_footer(extra_items=(("a", "Stop ALL jobs", RED),))
        sel = read_input(f"\nSelect job to stop [1-{len(jobs)}, a=ALL, 0=abort, default: 0]: ").strip().lower() or "0"
        if sel == "0":
            print(">>> Aborted. Jobs continue running.")
            pause()
            return
        if sel == "a":
            if read_input("Confirm STOP ALL active jobs? [y/N]: ").strip().lower() in ("y", "yes"):
                stop_active_build(vm, job_id="all")
            pause()
            return
        if not sel.isdigit() or not (1 <= int(sel) <= len(jobs)):
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return
        target_job = jobs[int(sel) - 1]
        if read_input(f"Confirm STOP '{target_job.get('label') or target_job.get('job_id')}'? [y/N]: ").strip().lower() in ("y", "yes"):
            stop_active_build(vm, job_id=str(target_job.get("job_id") or ""))
        pause()
        return

    print(f"{YELLOW}>>> Active build & compilation processes:{NC}")
    print("\n".join(get_running_build_processes(vm)) or "None (No active compiler processes).")
    if read_input("\nAre you sure you want to STOP and cancel the current build? [y/N, default: N, e=abort]: ").strip().lower() not in ("y", "yes"):
        print(">>> Aborted. Build continues running.")
        pause()
        return
    target_id = str(jobs[0].get("job_id") or "") if len(jobs) == 1 and not jobs[0].get("legacy") else ""
    if stop_active_build(vm, job_id=target_id):
        print(f"{GREEN}>>> Build has been terminated.{NC}")
    pause()


def submenu_vm_info(vm: dict) -> None:
    while True:
        clear_screen()
        print_header("VM STATUS & INFO", vm["instance"])
        info = get_vm_info(vm, refresh=True)
        ip = get_vm_ip(vm)
        if info:
            machine = (info.get("machineType", "") or "").rstrip("/").split("/")[-1]
            zone = (info.get("zone", "") or "").rstrip("/").split("/")[-1]
            print_kv("Name", info.get("name", vm["instance"]))
            print_kv("Status", info.get("status", "UNKNOWN"), GREEN if info.get("status") == "RUNNING" else RED)
            print_kv("External IP", ip or "none")
            print_kv("Machine Type", machine)
            print_kv("Zone", zone)
            print_kv("CPU Platform", info.get("cpuPlatform", "Unknown"))
        else:
            print(" Unable to retrieve instance information from GCP.")
        print()
        show_farm_specs(vm)
        print_menu_footer(show_reload=True)
        print_divider()
        if (read_input(" Select [r, 0/q, default: 0]: ").strip().lower() or "0") == "0":
            return


def submenu_gcloud_auth() -> None:
    clear_screen()
    print_header("GOOGLE CLOUD ACCOUNT AUTHENTICATION")
    current = check_gcloud_auth()
    print(f" Currently signed in as: {GREEN if current else YELLOW}{current or '(none)'}{NC}\n")
    login_gcloud()
    pause()


def submenu_ssh_console(vm: dict) -> None:
    clear_screen()
    print_header("INTERACTIVE SSH CONSOLE", vm["instance"])
    if not require_vm_running(vm, "open an SSH console"):
        pause()
        return
    print(">>> Connecting via interactive SSH... (Type 'exit' or Ctrl+D to return)\n")
    vm_exec_tty(vm, "bash -l")
    pause()

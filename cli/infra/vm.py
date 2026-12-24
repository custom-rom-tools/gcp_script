"""GCE instance discovery, active-VM persistence, power lifecycle, and creation/deletion."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from cli.infra.gcloud import (
    _DISCOVER_CACHE,
    _VM_INFO_CACHE,
    gcloud_scope,
    get_default_project,
    invalidate_vm_cache,
    load_local_env,
    load_vm_preset,
    parse_gcloud_error,
    run_gcloud,
)
from cli.infra.ssh import get_vm_ip, get_vm_state, is_vm_running, vm_exec, wait_for_ssh
from shared.config import get_build_defaults

ACTIVE_VM_FILE = Path.home() / ".gcp_active_vm"
_COMPUTE_API_CACHE: dict[str, bool] = {}
_MACHINE_FAMILY_QUOTA_METRIC = {
    "t2d": "T2D_CPUS",
    "n2d": "N2D_CPUS",
    "c2d": "C2D_CPUS",
    "n2": "N2_CPUS",
    "c2": "C2_CPUS",
}


def _normalize_machine_tier(value: str) -> str:
    """Normalize a core tier key such as `12`, `12c`, or `12-core` to `12-core`."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    match = re.match(r"^(\d+)(?:\s*[-_ ]?\s*(?:cores?|c|v?cpus?))?$", text)
    return f"{int(match.group(1))}-core" if match else text


def _load_vm_defaults() -> tuple[list[str], dict[str, tuple[str, str]], str, dict[str, str], str, str]:
    load_local_env()
    preset = load_vm_preset()
    machines: list[str] = []
    details: dict[str, tuple[str, str]] = {}
    tier_defaults: dict[str, str] = {}
    for entry in preset.get("machine_types", []):
        mtype = str(entry.get("type", "")).strip()
        desc = str(entry.get("desc", "")).strip()
        if not mtype:
            continue
        machines.append(mtype)
        price_m = re.search(r"(~\$[\d.]+/hr)", desc)
        price = price_m.group(1) if price_m else ""
        note = re.sub(r"\s*~\$[\d.]+/hr", "", desc).strip(" ()")
        details[mtype] = (price, note)
        match = re.search(r"-custom-(\d+)-", mtype) or re.search(r"-(\d+)$", mtype)
        if match and bool(entry.get("default")):
            tier_defaults.setdefault(f"{int(match.group(1))}-core", mtype)
    for mtype in machines:
        match = re.search(r"-custom-(\d+)-", mtype) or re.search(r"-(\d+)$", mtype)
        if match:
            tier_defaults.setdefault(f"{int(match.group(1))}-core", mtype)

    def_mt = preset["default_machine_type"]
    def_zone = preset["default_zone"]
    def_disk = get_build_defaults("linux")["disk_name"]
    return machines, details, def_mt, tier_defaults, def_zone, def_disk


MACHINE_TYPES, MACHINE_TYPE_DETAILS, DEFAULT_MACHINE_TYPE, DEFAULT_MACHINE_TYPES, DEFAULT_ZONE, DEFAULT_GENERAL_DISK = _load_vm_defaults()


def machine_type_core_count(machine_type: str) -> int | None:
    match = re.search(r"-custom-(\d+)-", machine_type) or re.search(r"-(\d+)$", machine_type)
    return int(match.group(1)) if match else None


def machine_type_tier(machine_type: str) -> str | None:
    cores = machine_type_core_count(machine_type)
    if cores is None:
        return None
    return f"{cores}-core"


def default_machine_type_for(value: str) -> str:
    """Return the configured default machine type for a machine type or core tier."""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_MACHINE_TYPE
    tier = machine_type_tier(text) if text in MACHINE_TYPES else _normalize_machine_tier(text)
    return DEFAULT_MACHINE_TYPES.get(tier or "", DEFAULT_MACHINE_TYPE)


def discover_instances(project: str = "", refresh: bool = False) -> list[dict]:
    """List all compute instances across zones (cached 60s)."""
    target_project = project or get_default_project()
    now = time.time()
    cached = _DISCOVER_CACHE.get(target_project)
    if not refresh and cached and now - cached[0] < 60:
        return cached[1]

    args = [
        "compute", "instances", "list",
        "--format=json(name,zone.basename(),status,machineType.basename(),"
        "networkInterfaces[0].accessConfigs[0].natIP,disks[].source.basename())",
    ]
    if target_project:
        args.append(f"--project={target_project}")
    try:
        res = run_gcloud(args, check=False, timeout=30)
        if res.returncode != 0:
            err = res.stderr or res.stdout or ""
            if "SERVICE_DISABLED" in err or "Compute Engine API has not been used" in err:
                if ensure_compute_api(target_project, auto_enable=True):
                    res = run_gcloud(args, check=False, timeout=30)
            if res.returncode != 0:
                print(">>> Could not load the GCP VM list; showing cached results if available.", flush=True)
                return cached[1] if cached else []
        raw = json.loads(res.stdout) if res.stdout.strip() else []
    except subprocess.TimeoutExpired:
        print(">>> GCP VM discovery timed out after 30 seconds; showing cached results if available.", flush=True)
        return cached[1] if cached else []
    except (OSError, json.JSONDecodeError):
        print(">>> Could not read the GCP VM list; showing cached results if available.", flush=True)
        return cached[1] if cached else []

    discovered: list[dict] = []
    for item in raw:
        name = item.get("name", "")
        zone = (item.get("zone", "") or "").rstrip("/").split("/")[-1]
        machine_type = (item.get("machineType", "") or "").rstrip("/").split("/")[-1]
        ip = "None"
        for iface in item.get("networkInterfaces", []) or []:
            for access in iface.get("accessConfigs", []) or []:
                if access.get("natIP"):
                    ip = access["natIP"]
                    break
            if ip != "None":
                break
        disks = []
        for disk in item.get("disks", []) or []:
            src = disk.get("source", "") if isinstance(disk, dict) else str(disk)
            if src:
                disks.append(src.rstrip("/").split("/")[-1])
        general = next((d for d in disks if "general" in d.lower()), DEFAULT_GENERAL_DISK)
        discovered.append({
            "name": name,
            "instance": name,
            "zone": zone,
            "status": item.get("status", ""),
            "machine_type": machine_type,
            "ip": ip,
            "disks": disks,
            "general_disk": general,
            "project": target_project,
        })

    discovered.sort(key=lambda item: item["name"])
    _DISCOVER_CACHE[target_project] = (now, discovered)
    return discovered


def save_active_vm(instance: str, zone: str, project: str,
                   general_disk: str = DEFAULT_GENERAL_DISK, machine_type: str = "") -> None:
    """Persist the active target VM to ~/.gcp_active_vm."""
    if not instance:
        try:
            ACTIVE_VM_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        return

    lines = [
        f"INSTANCE='{instance}'",
        f"ZONE='{zone}'",
        f"PROJECT='{project}'",
        f"GENERAL_DISK='{general_disk}'",
    ]
    if machine_type:
        lines.append(f"MACHINE_TYPE='{machine_type}'")
    try:
        ACTIVE_VM_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f">>> Warning: could not save active VM: {exc}")


def get_active_vm(refresh: bool = False) -> dict:
    """Resolve the active VM, preferring the configured environment project."""
    load_local_env()
    saved: dict[str, str] = {}
    if ACTIVE_VM_FILE.is_file():
        try:
            for line in ACTIVE_VM_FILE.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip().lower()
                    v = v.strip().strip("'\"")
                    if k in ("instance", "zone", "project", "general_disk", "machine_type") and v:
                        saved[k] = v
        except OSError:
            pass

    project = get_default_project() or saved.get("project", "")
    saved_project = saved.get("project", "")
    if (
        not refresh and saved.get("instance") and saved.get("zone")
        and (not project or not saved_project or saved_project == project)
    ):
        return {
            "instance": saved["instance"],
            "zone": saved["zone"],
            "project": project or saved_project,
            "general_disk": saved.get("general_disk") or DEFAULT_GENERAL_DISK,
            "machine_type": saved.get("machine_type", ""),
        }

    instances = discover_instances(project, refresh=refresh)
    if instances and saved.get("instance"):
        match = next((v for v in instances if v["name"] == saved["instance"]), None)
        if match:
            return {
                "instance": match["name"],
                "zone": match["zone"],
                "project": match.get("project") or project,
                "general_disk": match.get("general_disk") or DEFAULT_GENERAL_DISK,
                "machine_type": match.get("machine_type", ""),
            }

    if instances:
        chosen = next((v for v in instances if v["status"] == "RUNNING"), instances[0])
        save_active_vm(
            chosen["name"], chosen["zone"], chosen["project"],
            chosen["general_disk"], chosen.get("machine_type", ""),
        )
        return {
            "instance": chosen["name"],
            "zone": chosen["zone"],
            "project": chosen["project"],
            "general_disk": chosen["general_disk"],
            "machine_type": chosen.get("machine_type", ""),
        }

    try:
        ACTIVE_VM_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return {
        "instance": "",
        "zone": DEFAULT_ZONE,
        "project": project,
        "general_disk": DEFAULT_GENERAL_DISK,
        "machine_type": DEFAULT_MACHINE_TYPE,
    }


def get_vm_info(vm: dict, refresh: bool = False) -> dict | None:
    """Fetch the JSON description of an instance (cached 90s)."""
    key = f"{vm.get('project', '')}:{vm.get('zone', '')}:{vm.get('instance', '')}"
    now = time.time()
    cached = _VM_INFO_CACHE.get(key)
    if not refresh and cached and now - cached[0] < 90:
        return cached[1]
    args = ["compute", "instances", "describe", vm["instance"], f"--zone={vm['zone']}", "--format=json"] + gcloud_scope(vm)
    info = None
    try:
        res = run_gcloud(args, check=False, timeout=45)
        if res.returncode == 0 and res.stdout:
            info = json.loads(res.stdout)
    except Exception:
        info = None
    _VM_INFO_CACHE[key] = (now, info)
    return info


def get_attached_disk_names(vm: dict) -> list[str]:
    info = get_vm_info(vm)
    if not info:
        return []
    return [d["source"].rstrip("/").split("/")[-1] for d in (info.get("disks") or []) if d.get("source")]


def get_instance_machine_type(vm: dict) -> str:
    info = get_vm_info(vm)
    return ((info.get("machineType", "") or "").rstrip("/").split("/")[-1]) if info else "UNKNOWN"


def _notify_vm_started(vm: dict, machine_type: str) -> None:
    try:
        from shared.notify import notify_vm_status

        notify_vm_status(
            "STARTED",
            reason=f"VM '{vm['instance']}' started successfully with machine type {machine_type}.",
            host=vm.get("instance", ""),
        )
    except Exception as exc:
        print(f"⚠ VM started, but its notification could not be sent: {exc}", flush=True)


def start_vm_with_failover(vm: dict, preferred_machine_type: str | None = None) -> bool:
    """Start in the configured size tier, with cheapest-first capacity failover."""
    if is_vm_running(vm):
        return True

    info = get_vm_info(vm, refresh=True)
    status = (info or {}).get("status", "UNKNOWN")
    current_mt = (((info or {}).get("machineType", "") or "").rstrip("/").split("/")[-1]) or DEFAULT_MACHINE_TYPE
    if status == "RUNNING":
        print(f" ✔ VM {vm['instance']} is already RUNNING in {vm['zone']}.")
        return True

    print(f">>> VM '{vm['instance']}' is currently {status} (current machine: {current_mt}).")
    tier = machine_type_tier(preferred_machine_type) if preferred_machine_type else None
    if preferred_machine_type:
        tier_types = [mt for mt in MACHINE_TYPES if tier is None or machine_type_tier(mt) == tier]
        candidates = [preferred_machine_type] + [mt for mt in tier_types if mt != preferred_machine_type]
        print(f">>> Trying selected machine type first: {preferred_machine_type}.")
    else:
        startup_tier = machine_type_tier(current_mt) or "16-core"
        tier_types = [mt for mt in MACHINE_TYPES if machine_type_tier(mt) == startup_tier]
        tier_default = default_machine_type_for(startup_tier)
        if tier_default in tier_types:
            candidates = [tier_default] + [mt for mt in tier_types if mt != tier_default]
        else:
            candidates = tier_types or [current_mt]
        print(f">>> Cost optimization active: trying {startup_tier} default {candidates[0]} first, then fallbacks...\n")

    active_mt = current_mt
    for idx, candidate in enumerate(candidates, 1):
        price_tag, desc = MACHINE_TYPE_DETAILS.get(candidate, ("", ""))
        detail_str = f" ({price_tag} - {desc})" if price_tag else ""

        if active_mt != candidate:
            print(f">>> [{idx}/{len(candidates)}] Switching machine type to {candidate}{detail_str}...")
            res_set = run_gcloud(
                ["compute", "instances", "set-machine-type", vm["instance"],
                 f"--machine-type={candidate}", f"--zone={vm['zone']}", *gcloud_scope(vm), "--quiet"],
                check=False,
            )
            if res_set.returncode != 0:
                clean_set_err = parse_gcloud_error(f"{res_set.stdout}\n{res_set.stderr}", vm.get("zone", ""))
                print(f"    ⚠ Notice: Could not set machine type to {candidate}: {clean_set_err}")
                continue
            active_mt = candidate
        else:
            print(f">>> [{idx}/{len(candidates)}] Candidate: {candidate}{detail_str}")

        print(f">>> [{idx}/{len(candidates)}] Attempting to power on with {candidate}...")
        start_res = run_gcloud(
            ["compute", "instances", "start", vm["instance"], f"--zone={vm['zone']}", *gcloud_scope(vm)],
            check=False,
        )
        if start_res.returncode == 0:
            print(f"\n ✔ Resources acquired! VM {vm['instance']} is RUNNING with {candidate}!")
            invalidate_vm_cache(vm)
            _notify_vm_started(vm, candidate)
            return wait_for_ssh(vm)

        err = f"{start_res.stdout}\n{start_res.stderr}".strip()
        clean_err = parse_gcloud_error(err, vm.get("zone", ""))
        exhausted = any(tok in err.lower() for tok in (
            "resource_pool_exhausted", "zone_resource_pool_exhausted",
            "not have enough resources", "does not have enough resources", "quota", "exceeded",
        ))
        if exhausted:
            print(f"    ✖ Start failed: {clean_err}")
        else:
            print(f"    ⚠ Non-capacity error: {clean_err}")
            print(f">>> Retrying start on {candidate} once...")
            retry = run_gcloud(
                ["compute", "instances", "start", vm["instance"], f"--zone={vm['zone']}", *gcloud_scope(vm)],
                check=False,
            )
            if retry.returncode == 0:
                print(f"\n ✔ Resources acquired! VM {vm['instance']} is RUNNING with {candidate}!")
                invalidate_vm_cache(vm)
                _notify_vm_started(vm, candidate)
                return wait_for_ssh(vm)
            err_text = f"{retry.stdout}\n{retry.stderr}"
            print(f"    ✖ Retry failed: {parse_gcloud_error(err_text, vm.get('zone', ''))}")
        if idx < len(candidates):
            print("    ➔ Trying the next machine type...\n")

    if active_mt != current_mt:
        print(f">>> Restoring configured machine type {current_mt} because no candidate booted.")
        restore = run_gcloud(
            ["compute", "instances", "set-machine-type", vm["instance"],
             f"--machine-type={current_mt}", f"--zone={vm['zone']}", *gcloud_scope(vm), "--quiet"],
            check=False,
        )
        if restore.returncode == 0:
            invalidate_vm_cache(vm)
        else:
            print(f"⚠ Could not restore {current_mt}: {(restore.stderr or restore.stdout).strip()}")

    scope = f"{tier} " if preferred_machine_type and tier else ""
    print(f"\n✖ Error: All {scope}machine types failed to power on in {vm['zone']}.")
    return False


def ensure_vm_online(vm: dict) -> bool:
    state, _ = get_vm_state(vm)
    if state == "RUNNING":
        try:
            if vm_exec(vm, "true", check=False, timeout=10).returncode == 0:
                return True
        except Exception:
            pass
        state, _ = get_vm_state(vm, refresh=True)
        if state == "RUNNING":
            print(
                f">>> VM '{vm['instance']}' is RUNNING but SSH is not ready yet; waiting for SSH...",
                flush=True,
            )
            return wait_for_ssh(vm)
    return start_vm_with_failover(vm)


def ensure_running(
    vm: dict,
    target_disk: str,
    mount_point: str,
    *,
    active_jobs: list[dict] | None = None,
) -> bool:
    """Make sure the VM is online and the requested build disk is mounted safely."""
    from cli.infra.disk import ensure_disk_attached, get_attached_device_name, get_disk_meta, mount_disk_on_vm, normalize_disk_name

    norm_target = normalize_disk_name(target_disk, vm)
    for job in (active_jobs or []):
        job_mp = str(job.get("mount_point") or "").rstrip("/")
        job_disk = normalize_disk_name(str(job.get("disk") or ""), vm)
        if job_mp == mount_point.rstrip("/") and job_disk and job_disk != norm_target:
            print(
                f">>> [ERROR] Refusing to mount '{target_disk}' at '{mount_point}': "
                f"active job '{job.get('label') or job.get('job_id')}' is using '{job_disk}' there."
            )
            return False

    meta = get_disk_meta(target_disk, vm)
    if is_vm_running(vm):
        actual_dev = get_attached_device_name(vm, target_disk, meta["device_name"])
        check_cmd = (
            f"DEV=''\n"
            f"for c in '/dev/disk/by-id/google-{actual_dev}' "
            f"'/dev/disk/by-id/google-{meta['device_name']}' '/dev/disk/by-id/google-{target_disk}'; do\n"
            f"  if [ -b \"$c\" ]; then DEV=\"$c\"; break; fi\n"
            f"done\n"
            f"[ -z \"$DEV\" ] && echo 'NO_DEV' && exit 0\n"
            f"REAL_DEV=$(readlink -f \"$DEV\")\n"
            f"CUR_MPS=$(findmnt -rn -S \"$REAL_DEV\" -o TARGET 2>/dev/null || true)\n"
            f"if [ \"$CUR_MPS\" = '{mount_point}' ]; then echo 'MOUNTED_EXACT'; else echo 'NEEDS_REMOUNT'; fi"
        )
        try:
            state = (vm_exec(vm, check_cmd, check=False, timeout=30).stdout or "").strip()
        except subprocess.TimeoutExpired:
            state = "NEED_FULL"
        if state == "MOUNTED_EXACT":
            sw_cmd = (
                f"( for sw in {shlex.quote(mount_point)}/swapfile /swapfile; do "
                "if [ -f \"$sw\" ] && ! grep -q \"$sw\" /proc/swaps 2>/dev/null; then "
                "sudo chmod 600 \"$sw\" 2>/dev/null || true; "
                "sudo swapon \"$sw\" 2>/dev/null || { sudo mkswap \"$sw\" 2>/dev/null && sudo swapon \"$sw\" 2>/dev/null; } || true; "
                "fi; done ) >/dev/null 2>&1 &"
            )
            vm_exec(vm, sw_cmd, check=False, timeout=10)
            return True
        if state == "NEEDS_REMOUNT":
            print(f">>> Mounting {target_disk} at {mount_point} (unmounting previous mount if any)...")
            return mount_disk_on_vm(vm, target_disk, mount_point)

    print(">>> Initializing VM and storage for build...")
    if not ensure_disk_attached(vm, target_disk):
        return False
    if not start_vm_with_failover(vm):
        return False
    return mount_disk_on_vm(vm, target_disk, mount_point)


def start_vm(vm: dict) -> bool:
    """Start instance with capacity failover and print disk/SSH summary."""
    print("=" * 60)
    print("             GCP INSTANCE & DISK STARTUP")
    print("=" * 60)
    print(">>> Step 1/3: Checking GCP Instance State...")
    status, ip = get_vm_state(vm)
    if status == "RUNNING":
        print(f" ✔ VM '{vm['instance']}' is already powered ON.")
        if ip:
            print(f"    External IP: {ip}")
    else:
        if not start_vm_with_failover(vm):
            print(f" ✖ Could not power on VM '{vm['instance']}' (no capacity in {vm['zone']}).")
            return False

    print("\n>>> Step 2/3: Inspecting Attached Secondary Disks...")
    from cli.infra.disk import secondary_disks
    secondary = [d["name"] for d in secondary_disks(vm)]
    if secondary:
        print(f" ✔ Attached secondary disk(s): {', '.join(secondary)}")
    else:
        print(" ℹ No secondary disk currently attached (use Disk Manager or start a build).")

    print("\n>>> Step 3/3: Verifying SSH access, boot mounts & RAM on VM...")
    if not wait_for_ssh(vm):
        ip = get_vm_ip(vm)
        print("=" * 60)
        print(f" ✖ VM '{vm['instance']}' is RUNNING but SSH is NOT ready!")
        print(f"    External IP: {ip or 'unknown'} | Status: RUNNING | SSH: FAILED")
        print(f"    gcloud compute ssh {vm['instance']} --zone={vm['zone']}")
        print("=" * 60)
        return False

    ip = get_vm_ip(vm)
    mount_dirs = tuple(
        get_build_defaults(target)["disk_mount"]
        for target in ("rom", "recovery", "kernel", "linux", "port_rom")
    )
    quoted_mounts = " ".join(shlex.quote(mount) for mount in mount_dirs)
    res = vm_exec(vm, f'for d in {quoted_mounts}; do mountpoint -q "$d" && echo "$d"; done', check=False, timeout=15)
    mounts = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
    print("")
    print("=" * 60)
    print(f" ✅ VM '{vm['instance']}' is ONLINE and READY!")
    print(f"    External IP: {ip} | Status: RUNNING | SSH: OK")
    if mounts:
        print(f"    Mounted build storage: {' '.join(mounts)}")
    else:
        print("    ℹ No build disk mounted yet.")
    print("=" * 60)
    print("")
    quoted_mounts = " ".join(shlex.quote(mount) for mount in mount_dirs)
    res = vm_exec(vm, f"df -h / {quoted_mounts} 2>/dev/null; free -h", check=False, timeout=15)
    if res.stdout:
        print(res.stdout)
    return True


def stop_vm(vm: dict, *, reason: str = "") -> bool:
    """Stop the instance to pause compute billing."""
    print("=" * 60)
    print("                 STOPPING GCP INSTANCE")
    print("=" * 60)
    status, _ = get_vm_state(vm)
    if status != "RUNNING":
        print(f" ✔ VM '{vm['instance']}' is already STOPPED ({status}).")
        return True

    print(f">>> Stopping VM '{vm['instance']}' to pause compute charges (~$0.726/hr)...")
    res = run_gcloud(["compute", "instances", "stop", vm["instance"], f"--zone={vm['zone']}", *gcloud_scope(vm)], check=False)
    invalidate_vm_cache(vm)
    if res.returncode == 0:
        print("=" * 60)
        print(f" ✅ VM '{vm['instance']}' has been STOPPED successfully!")
        print("    Compute billing has been PAUSED immediately.")
        print("=" * 60)
        try:
            from shared.notify import notify_vm_status
            notify_vm_status(
                "POWERING_OFF",
                reason=reason or f"VM '{vm['instance']}' was stopped manually from the CLI.",
                host=vm.get("instance", ""),
            )
        except Exception:
            pass
        return True
    print(f" ✖ Failed to stop VM: {(res.stderr or res.stdout).strip()}")
    return False


def restart_vm(vm: dict) -> bool:
    """Restart the GCP instance (graceful OS reboot with gcloud reset fallback)."""
    print("=" * 60)
    print("                 RESTARTING GCP INSTANCE")
    print("=" * 60)
    status, ip = get_vm_state(vm)
    if status != "RUNNING":
        print(f">>> VM '{vm['instance']}' is currently powered OFF ({status}).")
        return start_vm(vm)

    print(f">>> VM '{vm['instance']}' is currently RUNNING (IP: {ip}).")
    print(">>> Sending reboot signal to VM...")
    rebooted = False
    try:
        if vm_exec(vm, "sudo systemctl reboot || sudo reboot", check=False, timeout=10).returncode == 0:
            rebooted = True
    except Exception:
        pass

    if not rebooted:
        print(">>> SSH reboot did not respond; performing GCP instance reset...")
        reset = run_gcloud(["compute", "instances", "reset", vm["instance"], f"--zone={vm['zone']}", *gcloud_scope(vm)], check=False)
        if reset.returncode != 0:
            print(f" ✖ Failed to reset VM: {(reset.stderr or reset.stdout).strip() or 'gcloud error'}")
            return False

    invalidate_vm_cache(vm)
    print(">>> Reboot triggered. Waiting for SSH...")
    time.sleep(6)
    if not wait_for_ssh(vm, timeout=120):
        print("=" * 60)
        print(f" ✖ VM '{vm['instance']}' rebooted but SSH is not reachable yet.")
        print("=" * 60)
        return False

    new_ip = get_vm_ip(vm)
    print("=" * 60)
    print(f" ✅ VM '{vm['instance']}' has been RESTARTED successfully!")
    print(f"    External IP: {new_ip} | Status: RUNNING | SSH: OK")
    print("=" * 60)
    return True


def set_machine_type(vm: dict, new_type: str) -> bool:
    """Change the instance machine type, preserving its power state."""
    print(f"\n>>> Switching {vm['instance']} to machine type: {new_type}...")
    current_type = get_instance_machine_type(vm)
    if current_type == new_type:
        print(f">>> VM is already using {new_type}.")
        return True
    was_running = is_vm_running(vm)
    if was_running:
        print(">>> Stopping VM before changing machine type...")
        res = run_gcloud(["compute", "instances", "stop", vm["instance"], f"--zone={vm['zone']}", *gcloud_scope(vm)], check=False)
        if res.returncode != 0:
            print(f">>> Error: failed to stop VM: {(res.stderr or res.stdout).strip()}")
            return False
        invalidate_vm_cache(vm)

    res = run_gcloud(
        ["compute", "instances", "set-machine-type", vm["instance"], f"--machine-type={new_type}", f"--zone={vm['zone']}", *gcloud_scope(vm), "--quiet"],
        check=False,
    )
    if res.returncode != 0:
        print(f">>> Error: Failed to set machine type: {(res.stderr or res.stdout).strip()}")
        if was_running:
            start_vm_with_failover(vm, preferred_machine_type=current_type)
        return False
    print(">>> Machine type updated.")
    invalidate_vm_cache(vm)
    if was_running:
        print(">>> Restarting VM...")
        if start_vm_with_failover(vm, preferred_machine_type=new_type):
            return True
        print(f">>> No {machine_type_tier(new_type) or 'matching'} machine type booted; restoring {current_type}.")
        restore = run_gcloud(
            ["compute", "instances", "set-machine-type", vm["instance"], f"--machine-type={current_type}", f"--zone={vm['zone']}", *gcloud_scope(vm), "--quiet"],
            check=False,
        )
        if restore.returncode != 0:
            return False
        invalidate_vm_cache(vm)
        start_vm_with_failover(vm, preferred_machine_type=current_type)
        return False
    return True


def ensure_compute_api(project: str = "", *, auto_enable: bool = True) -> bool:
    """Verify Compute Engine API is enabled for project, enabling it automatically when possible."""
    target_project = project or get_default_project()
    cache_key = target_project or "__default__"
    if _COMPUTE_API_CACHE.get(cache_key):
        return True

    proj_args = [f"--project={target_project}"] if target_project else []
    chk = run_gcloud(
        ["services", "list", "--enabled", "--filter=config.name:compute.googleapis.com", "--format=value(config.name)", *proj_args],
        check=False, timeout=20,
    )
    if chk.returncode == 0 and "compute.googleapis.com" in (chk.stdout or ""):
        _COMPUTE_API_CACHE[cache_key] = True
        return True

    if not auto_enable:
        return False

    label = target_project or "active project"
    print(f"\n>>> Compute Engine API is disabled in '{label}'. Enabling compute.googleapis.com...", flush=True)
    if target_project:
        bill = run_gcloud(["billing", "projects", "describe", target_project, "--format=value(billingEnabled)"], check=False, timeout=20)
        if bill.returncode == 0 and (bill.stdout or "").strip().lower() == "false":
            print(f">>> [ERROR] Billing is disabled on '{target_project}'. Link a Free Trial / billing account first:")
            print(f"    https://console.cloud.google.com/billing/linkedaccount?project={target_project}")
            return False

    en = run_gcloud(["services", "enable", "compute.googleapis.com", "--quiet", *proj_args], check=False, timeout=120)
    if en.returncode != 0:
        print(f">>> [ERROR] Could not enable Compute Engine API: {parse_gcloud_error((en.stderr or en.stdout or '').strip())}")
        if target_project:
            print(f"    Enable manually: https://console.developers.google.com/apis/api/compute.googleapis.com/overview?project={target_project}")
        return False

    print(" ✔ Compute Engine API enabled!")
    _COMPUTE_API_CACHE[cache_key] = True
    _DISCOVER_CACHE.pop(target_project, None)
    return True


def _extract_quota_avail(raw_quotas: list[dict]) -> dict[str, float]:
    avail: dict[str, float] = {}
    for q in raw_quotas or []:
        metric = q.get("metric", "")
        if not metric:
            continue
        try:
            avail[metric] = max(0.0, float(q.get("limit", 0.0)) - float(q.get("usage", 0.0)))
        except (TypeError, ValueError):
            pass
    return avail


def get_zone_quotas(zone: str, project: str = "") -> dict:
    """Query regional and global Compute Engine remaining quotas for zone."""
    target_project = project or get_default_project()
    region = get_region_from_zone(zone)
    proj_args = [f"--project={target_project}"] if target_project else []

    reg_avail: dict[str, float] = {}
    glob_avail: dict[str, float] = {}
    res_reg = run_gcloud(["compute", "regions", "describe", region, "--format=json(quotas)", *proj_args], check=False, timeout=20)
    if res_reg.returncode == 0 and (res_reg.stdout or "").strip():
        try:
            reg_avail = _extract_quota_avail(json.loads(res_reg.stdout).get("quotas", []))
        except Exception:
            pass

    res_proj = run_gcloud(["compute", "project-info", "describe", "--format=json(quotas)", *proj_args], check=False, timeout=20)
    if res_proj.returncode == 0 and (res_proj.stdout or "").strip():
        try:
            glob_avail = _extract_quota_avail(json.loads(res_proj.stdout).get("quotas", []))
        except Exception:
            pass

    return {
        "region": region,
        "cpus_avail": reg_avail.get("CPUS"),
        "global_cpus_avail": glob_avail.get("CPUS_ALL_REGIONS"),
        "ssd_avail_gb": reg_avail.get("SSD_TOTAL_GB"),
        "disks_avail_gb": reg_avail.get("DISKS_TOTAL_GB"),
        "family_cpus": {m: reg_avail[m] for m in _MACHINE_FAMILY_QUOTA_METRIC.values() if m in reg_avail},
    }


def machine_quota_issue(machine_type: str, quotas: dict) -> str:
    """Return a concise quota warning if machine_type exceeds available CPU quotas, else empty string."""
    cores = machine_type_core_count(machine_type)
    if not cores or not quotas:
        return ""
    checks = []
    if quotas.get("cpus_avail") is not None and cores > quotas["cpus_avail"]:
        checks.append(f"needs {cores} vCPU, regional avail {int(quotas['cpus_avail'])}")
    if quotas.get("global_cpus_avail") is not None and cores > quotas["global_cpus_avail"]:
        checks.append(f"needs {cores} vCPU, global avail {int(quotas['global_cpus_avail'])}")
    family = machine_type.split("-", 1)[0].lower()
    metric = _MACHINE_FAMILY_QUOTA_METRIC.get(family)
    fam_avail = (quotas.get("family_cpus") or {}).get(metric) if metric else None
    if fam_avail is not None and cores > fam_avail:
        checks.append(f"{family.upper()} avail {int(fam_avail)}")
    return "; ".join(checks)


def check_vm_create_quotas(
    zone: str,
    machine_type: str,
    data_disk_gb: int = 0,
    data_disk_type: str = "pd-balanced",
    boot_size_gb: int = 30,
    boot_disk_type: str = "pd-standard",
    project: str = "",
) -> tuple[list[str], dict]:
    """Validate requested VM vCPUs and disk storage against live GCP region/project quotas."""
    quotas = get_zone_quotas(zone, project)
    issues: list[str] = []

    cpu_issue = machine_quota_issue(machine_type, quotas)
    if cpu_issue:
        issues.append(f"Machine '{machine_type}' exceeds vCPU quota ({cpu_issue}).")

    ssd_needed = (boot_size_gb if boot_disk_type in ("pd-balanced", "pd-ssd") else 0) + (
        data_disk_gb if (data_disk_gb and data_disk_type in ("pd-balanced", "pd-ssd")) else 0
    )
    hdd_needed = (boot_size_gb if boot_disk_type == "pd-standard" else 0) + (
        data_disk_gb if (data_disk_gb and data_disk_type == "pd-standard") else 0
    )

    ssd_avail = quotas.get("ssd_avail_gb")
    if ssd_needed and ssd_avail is not None and ssd_needed > ssd_avail:
        issues.append(f"{ssd_needed}GB {data_disk_type} exceeds remaining SSD quota ({int(ssd_avail)}GB avail in {quotas['region']}).")

    hdd_avail = quotas.get("disks_avail_gb")
    if hdd_needed and hdd_avail is not None and hdd_needed > hdd_avail:
        issues.append(f"{hdd_needed}GB pd-standard exceeds remaining DISKS_TOTAL_GB quota ({int(hdd_avail)}GB avail in {quotas['region']}).")

    return issues, quotas


def get_os_images() -> list[dict]:
    """Return available x86_64 OS image families from configs/vm_preset.json."""
    return list(load_vm_preset()["os_images"])


def get_zone_presets() -> list[dict]:
    """Return available GCP zone choices from configs/vm_preset.json."""
    return list(load_vm_preset()["zones"])


def create_new_vm(
    name: str,
    zone: str = "",
    machine_type: str = "",
    data_disk: str = "",
    project: str = "",
    data_disk_size_gb: int = 0,
    data_disk_type: str = "",
    image_family: str = "",
    image_project: str = "",
) -> dict | None:
    """Create a VM with Compute API & quota preflight checks from configs/vm_preset.json."""
    target_project = project or get_default_project()
    if not ensure_compute_api(target_project, auto_enable=True):
        return None

    zone = zone or DEFAULT_ZONE
    machine_type = machine_type or DEFAULT_MACHINE_TYPE
    preset = load_vm_preset()
    boot_cfg = preset["disks"]["boot"]
    gen_cfg = preset["disks"]["general"]
    os_default = preset["os_images"][0]
    img_family = image_family or os_default["family"]
    img_project = image_project or os_default["project"]
    boot_size = int(boot_cfg["size_gb"])
    boot_type = boot_cfg["type"]
    desired_boot_name = boot_cfg.get("name") or "gcp-boot-disk"
    gen_size = data_disk_size_gb or int(gen_cfg["size_gb"])
    gen_type = data_disk_type or gen_cfg["type"]
    gen_dev = gen_cfg["device_name"]
    proj_args = [f"--project={target_project}"] if target_project else []

    boot_disk_name = desired_boot_name
    boot_exists = run_gcloud(["compute", "disks", "describe", boot_disk_name, f"--zone={zone}", *proj_args], check=False)
    if boot_exists.returncode == 0:
        boot_disk_name = f"{name}-boot-disk"

    if data_disk:
        existing = run_gcloud(["compute", "disks", "describe", data_disk, f"--zone={zone}", *proj_args], check=False)
        if existing.returncode != 0:
            print(f"\n>>> Creating {gen_size}GB {gen_type} data disk '{data_disk}' in {zone}...")
            created = run_gcloud([
                "compute", "disks", "create", data_disk, f"--zone={zone}",
                f"--size={gen_size}GB", f"--type={gen_type}", f"--description=Build storage disk for {name}", "--quiet", *proj_args,
            ], check=False)
            if created.returncode != 0:
                print(f"\n>>> [ERROR] Failed to create data disk '{data_disk}': {parse_gcloud_error((created.stderr or created.stdout).strip(), zone)}")
                return None

    print(f"\n>>> Creating VM '{name}' ({img_family}) in {zone} with {boot_size}GB {boot_type} boot disk '{boot_disk_name}'...")
    boot_disk_spec = (
        f"name={boot_disk_name},device-name={boot_disk_name},boot=yes,auto-delete=yes,"
        f"size={boot_size}GB,type={boot_type},image-family={img_family},image-project={img_project}"
    )
    create_args = [
        "compute", "instances", "create", name, f"--zone={zone}", f"--machine-type={machine_type}",
        f"--create-disk={boot_disk_spec}",
        "--metadata=enable-oslogin=TRUE", "--scopes=cloud-platform", "--tags=rom-builder", "--quiet", *proj_args,
    ]
    if data_disk:
        create_args.extend(["--disk", f"name={data_disk},device-name={gen_dev},mode=rw,boot=no"])

    res = run_gcloud(create_args, check=False)
    if res.returncode != 0:
        print(f"\n>>> Error: Failed to create VM: {parse_gcloud_error((res.stderr or res.stdout).strip(), zone)}")
        return None

    general_disk = data_disk or DEFAULT_GENERAL_DISK
    save_active_vm(name, zone, target_project, general_disk, machine_type)
    discover_instances(target_project, refresh=True)
    return {
        "instance": name, "zone": zone, "project": target_project,
        "general_disk": general_disk, "machine_type": machine_type,
    }


def get_region_from_zone(zone: str) -> str:
    z = zone.rstrip("/").split("/")[-1] if "/" in zone else zone
    return z.rsplit("-", 1)[0] if "-" in z else z


def get_vm_boot_disk(name: str, zone: str, project: str = "") -> str:
    target_project = project or get_default_project()
    args = ["compute", "instances", "describe", name, f"--zone={zone}", "--format=json(disks)"]
    if target_project:
        args.append(f"--project={target_project}")
    try:
        res = run_gcloud(args, check=False, timeout=30)
        if res.returncode == 0 and res.stdout.strip():
            for d in json.loads(res.stdout).get("disks", []):
                if d.get("boot") and d.get("source"):
                    return d["source"].rstrip("/").split("/")[-1]
    except Exception:
        pass
    return name


def list_disks_in_region(region: str, project: str = "") -> list[dict]:
    target_project = project or get_default_project()
    args = ["compute", "disks", "list", "--format=json(name,zone.basename(),region.basename(),sizeGb,type.basename(),users[].basename().list(),status)"]
    if target_project:
        args.append(f"--project={target_project}")
    try:
        res = run_gcloud(args, check=False, timeout=60)
        if res.returncode == 0 and res.stdout.strip():
            result = []
            for d in json.loads(res.stdout):
                d_zone = (d.get("zone", "") or "").rstrip("/").split("/")[-1]
                d_reg = (d.get("region", "") or "").rstrip("/").split("/")[-1]
                calc_reg = get_region_from_zone(d_zone) if d_zone else d_reg
                if calc_reg == region or d_reg == region:
                    users = [u.rstrip("/").split("/")[-1] for u in (d.get("users", []) or []) if u]
                    result.append({
                        "name": d.get("name", ""), "zone": d_zone, "region": d_reg or calc_reg,
                        "sizeGb": d.get("sizeGb", ""), "type": (d.get("type", "") or "").rstrip("/").split("/")[-1],
                        "users": users, "status": d.get("status", ""),
                    })
            return result
    except Exception:
        pass
    return []


def delete_vm_instance(name: str, zone: str, boot_disk: str = "",
                       delete_disks: list[dict | str] | None = None, project: str = "") -> bool:
    """Delete an instance, its boot disk, and optionally secondary data/regional disks."""
    target_project = project or get_default_project()
    proj_args = [f"--project={target_project}"] if target_project else []

    print(f"\n>>> Deleting instance '{name}' in zone '{zone}' (along with boot disk)...")
    res = run_gcloud(["compute", "instances", "delete", name, f"--zone={zone}", "--delete-disks=boot", "--quiet", *proj_args], check=False)
    if res.returncode != 0:
        print(f">>> Error: Failed to delete VM: {(res.stderr or res.stdout).strip()}")
        return False
    print(f" ✔ VM instance '{name}' deleted.")

    target_boot = boot_disk or name
    chk_boot = run_gcloud(["compute", "disks", "describe", target_boot, f"--zone={zone}", *proj_args], check=False)
    if chk_boot.returncode == 0:
        res_b = run_gcloud(["compute", "disks", "delete", target_boot, f"--zone={zone}", "--quiet", *proj_args], check=False)
        print(f" ✔ Boot disk '{target_boot}' deleted." if res_b.returncode == 0 else f" ✖ Could not delete boot disk '{target_boot}': {(res_b.stderr or res_b.stdout).strip()}")

    for item in delete_disks or []:
        if isinstance(item, dict):
            d_name, d_zone, d_region, users = item.get("name", ""), item.get("zone") or zone, item.get("region", ""), item.get("users", [])
        else:
            d_name, d_zone, d_region, users = str(item), zone, "", []
        if not d_name or d_name == target_boot:
            continue
        for u in users:
            if u != name:
                run_gcloud(["compute", "instances", "detach-disk", u, f"--disk={d_name}", f"--zone={d_zone}", "--quiet", *proj_args], check=False)
        del_args = ["compute", "disks", "delete", d_name, "--quiet", *proj_args]
        del_args.append(f"--zone={d_zone}" if d_zone else f"--region={d_region}")
        res_d = run_gcloud(del_args, check=False)
        print(f" ✔ Disk '{d_name}' deleted." if res_d.returncode == 0 else f" ✖ Could not delete disk '{d_name}': {(res_d.stderr or res_d.stdout).strip()}")

    _VM_INFO_CACHE.clear()
    discover_instances(target_project, refresh=True)
    return True

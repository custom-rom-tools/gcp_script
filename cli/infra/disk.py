"""GCP Disk Backend Service (pure infra: discovery, creation, attach/detach, mount, format)."""

from __future__ import annotations

import json
import re
import shlex
import time
from typing import Callable

from cli.infra.gcloud import REPO_ROOT, invalidate_vm_cache, run_gcloud
from cli.infra.ssh import is_vm_running, vm_exec
from cli.infra.vm import ensure_vm_online, get_vm_info, start_vm_with_failover
from shared.config import load_config

GENERAL_DISK = "gcp-general-disk"
GENERAL_DEV_NAME = "rom-general"
BOOT_DISK_MARKERS = ("gcp-boot-ccache-disk",)

DISK_ROLES = {
    "rom": ("gcp-rom-disk", "rom-disk", "/mnt/rom", 500),
    "a16": ("gcp-rom-a16-disk", "rom-a16", "/mnt/rom", 500),
    "a17": ("gcp-rom-a17-disk", "rom-a17", "/mnt/rom", 500),
    "recovery": ("gcp-recovery-disk", "rom-recovery", "/mnt/recovery", 300),
    "rec": ("gcp-recovery-disk", "rom-recovery", "/mnt/recovery", 300),
    "kernel": ("gcp-kernel-disk", "rom-kernel", "/mnt/kernel", 100),
    "kern": ("gcp-kernel-disk", "rom-kernel", "/mnt/kernel", 100),
    "port": ("gcp-port-disk", "rom-port", "/mnt/port", 350),
    "halium": ("gcp-port-disk", "rom-port", "/mnt/port", 350),
    "hybris": ("gcp-port-disk", "rom-port", "/mnt/port", 350),
    "port-rom": ("gcp-port-rom-disk", "rom-port-rom", "/mnt/port-rom", 350),
    "port_rom": ("gcp-port-rom-disk", "rom-port-rom", "/mnt/port-rom", 350),
    "oem-port": ("gcp-port-rom-disk", "rom-port-rom", "/mnt/port-rom", 350),
    "general": (GENERAL_DISK, GENERAL_DEV_NAME, "/mnt/rom", 500),
    "shared": (GENERAL_DISK, GENERAL_DEV_NAME, "/mnt/rom", 500),
}

_DISKS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_MOUNT_CACHE: dict[str, tuple[float, dict]] = {}


def load_disk_presets() -> dict:
    fallback = {
        "general": {"name": GENERAL_DISK, "size_gb": 500, "type": "pd-balanced", "device_name": GENERAL_DEV_NAME, "default_mount": "/mnt/rom", "is_general": True},
        "rom": {"name": "gcp-rom-disk", "size_gb": 500, "type": "pd-balanced", "device_name": "rom-disk", "default_mount": "/mnt/rom", "is_general": False},
        "a16": {"name": "gcp-rom-a16-disk", "size_gb": 500, "type": "pd-balanced", "device_name": "rom-a16", "default_mount": "/mnt/rom", "is_general": False},
        "a17": {"name": "gcp-rom-a17-disk", "size_gb": 500, "type": "pd-balanced", "device_name": "rom-a17", "default_mount": "/mnt/rom", "is_general": False},
        "recovery": {"name": "gcp-recovery-disk", "size_gb": 300, "type": "pd-balanced", "device_name": "rom-recovery", "default_mount": "/mnt/recovery", "is_general": False},
        "kernel": {"name": "gcp-kernel-disk", "size_gb": 100, "type": "pd-balanced", "device_name": "rom-kernel", "default_mount": "/mnt/kernel", "is_general": False},
        "port": {"name": "gcp-port-disk", "size_gb": 350, "type": "pd-balanced", "device_name": "rom-port", "default_mount": "/mnt/port", "is_general": False},
        "port_rom": {"name": "gcp-port-rom-disk", "size_gb": 350, "type": "pd-balanced", "device_name": "rom-port-rom", "default_mount": "/mnt/port-rom", "is_general": False},
    }
    try:
        disks = load_config("vm_preset").get("disks", {})
        presets = {}
        for key, role_key, default_dev, default_mp, default_size in (
            ("general", "general", GENERAL_DEV_NAME, "/mnt/rom", 500),
            ("rom", "rom", "rom-disk", "/mnt/rom", 500),
            ("a16", "rom_a16", "rom-a16", "/mnt/rom", 500),
            ("a17", "rom_a17", "rom-a17", "/mnt/rom", 500),
            ("recovery", "recovery", "rom-recovery", "/mnt/recovery", 300),
            ("kernel", "kernel", "rom-kernel", "/mnt/kernel", 100),
            ("port", "port", "rom-port", "/mnt/port", 350),
            ("port_rom", "port_rom", "rom-port-rom", "/mnt/port-rom", 350),
        ):
            cfg = disks.get(role_key, {})
            presets[key] = {
                "name": cfg.get("name", fallback[key]["name"]),
                "size_gb": int(cfg.get("size_gb", default_size)),
                "type": cfg.get("type", "pd-balanced"),
                "device_name": cfg.get("device_name", default_dev),
                "default_mount": cfg.get("default_mount", default_mp),
                "is_general": key == "general",
            }
        return presets
    except Exception:
        return fallback


DISK_PRESETS = load_disk_presets()


def normalize_disk_name(target_disk: str, vm: dict | None = None) -> str:
    target = (target_disk or "").strip()
    lower = target.lower()
    if lower in ("a16", "16", "aosp-16"):
        return DISK_PRESETS["a16"]["name"]
    if lower in ("a17", "17", "aosp-17"):
        return DISK_PRESETS["a17"]["name"]
    if lower in ("recovery", "rec", "ofrp", "twrp"):
        return DISK_PRESETS["recovery"]["name"]
    if lower in ("kernel", "kern", "atoll"):
        return DISK_PRESETS["kernel"]["name"]
    if lower in ("port-rom", "port_rom", "oem-port", "oem_port", "oos", "cos", "rui", "oxygenos", "coloros", "realmeui", "hyperos", "oneui"):
        return DISK_PRESETS["port_rom"]["name"]
    if lower in ("port", "halium", "hybris", "ubuntu", "sailfish", "ut", "sfos", "linux"):
        return DISK_PRESETS["port"]["name"]
    if lower in ("general", "shared", "gcp-general"):
        return (vm or {}).get("general_disk") or GENERAL_DISK
    return target


def get_disk_meta(target_disk: str, vm: dict | None = None) -> dict:
    disk_name = normalize_disk_name(target_disk, vm)
    general_name = (vm or {}).get("general_disk") or GENERAL_DISK
    lower = disk_name.lower()

    kern_preset = DISK_PRESETS.get("kernel", {})
    if lower == kern_preset.get("name", "gcp-kernel-disk").lower() or "kernel" in lower or lower in ("kern", "atoll"):
        return {
            "name": disk_name, "device_name": kern_preset.get("device_name", "rom-kernel"),
            "default_mount": "/mnt/kernel", "size_gb": kern_preset.get("size_gb", 100),
            "disk_type": kern_preset.get("type", "pd-balanced"),
            "description": "Dedicated 100GB storage for Standalone Kernel builds (/mnt/kernel)",
            "is_general": False, "role": "kernel",
        }

    rec_preset = DISK_PRESETS.get("recovery", {})
    if lower == rec_preset.get("name", "gcp-recovery-disk").lower() or "recovery" in lower or lower in ("rec", "ofrp", "twrp"):
        return {
            "name": disk_name, "device_name": rec_preset.get("device_name", "rom-recovery"),
            "default_mount": "/mnt/recovery", "size_gb": rec_preset.get("size_gb", 300),
            "disk_type": rec_preset.get("type", "pd-balanced"),
            "description": "Dedicated 300GB storage for Recovery builds (/mnt/recovery)",
            "is_general": False, "role": "recovery",
        }

    port_rom_preset = DISK_PRESETS.get("port_rom", {})
    if lower == port_rom_preset.get("name", "gcp-port-rom-disk").lower() or any(
        k in lower for k in ("port-rom", "port_rom", "oem-port", "oxygenos", "coloros", "realmeui", "hyperos", "oneui")
    ):
        return {
            "name": disk_name, "device_name": port_rom_preset.get("device_name", "rom-port-rom"),
            "default_mount": "/mnt/port-rom", "size_gb": port_rom_preset.get("size_gb", 350),
            "disk_type": port_rom_preset.get("type", "pd-balanced"),
            "description": "Dedicated 350GB storage for Port ROM Kitchen (/mnt/port-rom)",
            "is_general": False, "role": "port_rom",
        }

    port_preset = DISK_PRESETS.get("port", {})
    if lower == port_preset.get("name", "gcp-port-disk").lower() or any(k in lower for k in ("port", "halium", "hybris", "ubuntu", "sailfish", "linux")):
        return {
            "name": disk_name, "device_name": port_preset.get("device_name", "rom-port"),
            "default_mount": "/mnt/port", "size_gb": port_preset.get("size_gb", 350),
            "disk_type": port_preset.get("type", "pd-balanced"),
            "description": "Dedicated 350GB storage for Linux OS builds (/mnt/port)",
            "is_general": False, "role": "port",
        }

    gen_preset = DISK_PRESETS.get("general", {})
    if lower in ("gcp-general-disk", "gcp-rom-disk", "general", "rom", "shared", general_name.lower()) or "rom" in lower:
        return {
            "name": disk_name, "device_name": gen_preset.get("device_name", GENERAL_DEV_NAME),
            "default_mount": "/mnt/rom", "size_gb": gen_preset.get("size_gb", 500),
            "disk_type": gen_preset.get("type", "pd-balanced"),
            "description": "Dedicated 500GB storage for ROM builds (/mnt/rom)",
            "is_general": True, "role": "rom",
        }

    device_name = re.sub(r"[^a-z0-9-]+", "-", disk_name.lower()).strip("-") or disk_name
    return {
        "name": disk_name, "device_name": device_name, "default_mount": "",
        "size_gb": 100, "disk_type": "pd-balanced",
        "description": f"Custom secondary storage disk {disk_name}",
        "is_general": False, "role": "custom",
    }


def get_disk_role_label(target_disk: str, vm: dict | None = None) -> str:
    meta = get_disk_meta(target_disk, vm)
    role, mp = meta.get("role"), meta.get("default_mount")
    if role == "kernel" or mp == "/mnt/kernel":
        return "Kernel Storage -> /mnt/kernel"
    if role == "recovery" or mp == "/mnt/recovery":
        return "Recovery Storage -> /mnt/recovery"
    if role == "port_rom" or mp == "/mnt/port-rom":
        return "Port ROM Kitchen -> /mnt/port-rom"
    if role == "port" or mp == "/mnt/port":
        return "Linux OS Storage -> /mnt/port"
    if role == "rom" or mp == "/mnt/rom":
        return "ROM Storage -> /mnt/rom"
    return "Custom Secondary Disk"


def invalidate_disk_cache(vm: dict | None = None) -> None:
    _DISKS_CACHE.clear()
    _MOUNT_CACHE.clear()


def _project_arg(vm: dict) -> list[str]:
    return [f"--project={vm['project']}"] if vm.get("project") else []


def list_disks(vm: dict, refresh: bool = False) -> list[dict]:
    zone = vm.get("zone", "")
    key = f"{vm.get('project', '')}:{zone}"
    now = time.time()
    if not refresh and key in _DISKS_CACHE:
        ts, cached = _DISKS_CACHE[key]
        if now - ts < 60.0:
            return cached
    args = ["compute", "disks", "list", f"--zones={zone}", "--format=json", *_project_arg(vm)]
    try:
        res = run_gcloud(args, check=False, timeout=60)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            _DISKS_CACHE[key] = (now, data)
            return data
    except Exception:
        pass
    return _DISKS_CACHE[key][1] if key in _DISKS_CACHE else []


def disk_exists(vm: dict, disk_name: str) -> bool:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + _project_arg(vm)
    try:
        return run_gcloud(args, check=False, timeout=30).returncode == 0
    except Exception:
        return False


def get_disk_size(vm: dict, disk_name: str) -> int | None:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + ["--format=value(sizeGb)", *_project_arg(vm)]
    try:
        val = (run_gcloud(args, check=False, timeout=30).stdout or "").strip()
        return int(float(val)) if val else None
    except Exception:
        return None


def get_disk_users(vm: dict, disk_name: str) -> list[str]:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + ["--format=value(users[].basename().list())", *_project_arg(vm)]
    try:
        res = run_gcloud(args, check=False, timeout=30)
        return [u.strip() for u in (res.stdout or "").split(",") if u.strip()]
    except Exception:
        return []


def get_attached_disks(vm: dict) -> list[dict]:
    info = get_vm_info(vm)
    if not info:
        return []
    return [
        {"name": d["source"].rstrip("/").split("/")[-1], "device_name": d.get("deviceName", ""), "boot": bool(d.get("boot", False))}
        for d in (info.get("disks") or [])
        if d.get("source")
    ]


def get_attached_device_name(vm: dict, target_disk: str, fallback_dev: str = "") -> str:
    for disk in get_attached_disks(vm):
        if disk["name"] == target_disk and disk.get("device_name"):
            return disk["device_name"]
    return fallback_dev or get_disk_meta(target_disk, vm)["device_name"]


def secondary_disks(vm: dict) -> list[dict]:
    boot = {vm["instance"], *BOOT_DISK_MARKERS}
    return [d for d in get_attached_disks(vm) if d["name"] not in boot]


def non_boot_disk_names(vm: dict) -> list[str]:
    boot = {vm["instance"], *BOOT_DISK_MARKERS}
    return [d["name"] for d in list_disks(vm) if d.get("name") and d["name"] not in boot]


def resolve_build_disk(vm: dict, target_category: str) -> dict:
    """Resolve which disk a ROM, recovery, or standalone kernel build should use."""
    cat = (target_category or "").lower()
    if cat in ("kernel", "kern", "atoll", "standalone-kernel"):
        specific, mount_point, mode = DISK_PRESETS["kernel"]["name"], "/mnt/kernel", "specific"
    elif cat in ("recovery", "rec", "ofrp", "twrp"):
        specific, mount_point, mode = DISK_PRESETS["recovery"]["name"], "/mnt/recovery", "specific"
    elif cat in ("port-rom", "port_rom", "oem-port", "oem_port", "oxygenos", "coloros", "realmeui", "hyperos", "oneui"):
        specific, mount_point, mode = DISK_PRESETS["port_rom"]["name"], "/mnt/port-rom", "specific"
    elif cat in ("port", "halium", "hybris", "ubuntu", "sailfish", "ut", "sfos", "linux"):
        specific, mount_point, mode = DISK_PRESETS["port"]["name"], "/mnt/port", "specific"
    else:
        mount_point = "/mnt/rom"
        specific, mode = DISK_PRESETS.get("rom", {}).get("name", "gcp-rom-disk"), "rom"

    existing = {d.get("name") for d in list_disks(vm)}
    general = vm.get("general_disk") or GENERAL_DISK
    if specific in existing:
        return {"disk": specific, "mount_point": mount_point, "mode": mode}
    if general in existing:
        return {"disk": general, "mount_point": mount_point, "mode": "general"}
    for r_name in ("gcp-rom-disk", "gcp-rom-a16-disk", "gcp-rom-a17-disk"):
        if r_name in existing:
            return {"disk": r_name, "mount_point": mount_point, "mode": "rom"}

    if cat in ("kernel", "kern", "atoll", "standalone-kernel"):
        attached = [d["name"] for d in secondary_disks(vm)]
        for r_name in ("gcp-rom-disk", GENERAL_DISK, "gcp-rom-a16-disk", "gcp-rom-a17-disk"):
            if r_name in attached:
                return {"disk": r_name, "mount_point": "/mnt/kernel", "mode": "shared-kernel"}

    if cat in ("recovery", "rec", "ofrp", "twrp"):
        attached = [d["name"] for d in secondary_disks(vm)]
        for r_name in ("gcp-rom-disk", GENERAL_DISK, "gcp-rom-a16-disk", "gcp-rom-a17-disk"):
            if r_name in attached:
                return {"disk": r_name, "mount_point": "/mnt/recovery", "mode": "shared-recovery"}

    if cat in ("port-rom", "port_rom", "oem-port", "oem_port", "oxygenos", "coloros", "realmeui", "hyperos", "oneui"):
        attached = [d["name"] for d in secondary_disks(vm)]
        for r_name in ("gcp-rom-disk", GENERAL_DISK, "gcp-rom-a16-disk", "gcp-rom-a17-disk"):
            if r_name in attached:
                return {"disk": r_name, "mount_point": "/mnt/port-rom", "mode": "shared-port-rom"}

    if cat in ("port", "halium", "hybris", "ubuntu", "sailfish", "ut", "sfos", "linux"):
        attached = [d["name"] for d in secondary_disks(vm)]
        for r_name in ("gcp-rom-disk", GENERAL_DISK, "gcp-rom-a16-disk", "gcp-rom-a17-disk"):
            if r_name in attached:
                return {"disk": r_name, "mount_point": "/mnt/port", "mode": "shared-port"}

    return {"disk": general, "mount_point": mount_point, "mode": "general"}


def build_vm_resolve_dev_cmd(target_disk: str, fallback_dev: str, actual_dev: str) -> str:
    return (
        "DEV=''; "
        f"for c in '/dev/disk/by-id/google-{actual_dev}' '/dev/disk/by-id/google-{fallback_dev}' '/dev/disk/by-id/google-{target_disk}'; do "
        "if [ -b \"$c\" ]; then DEV=\"$c\"; break; fi; done; "
        f"if [ -z \"$DEV\" ]; then echo 'Error: Block device for {target_disk} not detected on VM!'; exit 1; fi; "
        "REAL_DEV=$(readlink -f \"$DEV\")"
    )


def attach_disk(vm: dict, disk_name: str, device_name: str = "") -> bool:
    meta = get_disk_meta(disk_name, vm)
    dev_name = device_name or meta["device_name"]
    res = run_gcloud([
        "compute", "instances", "attach-disk", vm["instance"],
        f"--disk={meta['name']}", f"--device-name={dev_name}", f"--zone={vm['zone']}",
        "--mode=rw", "--quiet", *_project_arg(vm),
    ], check=False, timeout=120)
    if res.returncode == 0:
        invalidate_vm_cache(vm)
        return True
    print(f">>> Error: Failed to attach {meta['name']}: {(res.stderr or res.stdout).strip()}")
    return False


def detach_disk(vm: dict, disk_name: str) -> bool:
    res = run_gcloud([
        "compute", "instances", "detach-disk", vm["instance"],
        f"--disk={normalize_disk_name(disk_name, vm)}", f"--zone={vm['zone']}", "--quiet", *_project_arg(vm),
    ], check=False, timeout=120)
    if res.returncode == 0:
        invalidate_vm_cache(vm)
        return True
    print(f">>> Error: Failed to detach {disk_name}: {(res.stderr or res.stdout).strip()}")
    return False


def ensure_disk_attached(vm: dict, target_disk: str, size_gb: int | None = None,
                         on_hdd_fallback: Callable[[], bool] | None = None) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    if is_vm_running(vm):
        probe = vm_exec(
            vm,
            f"test -b '/dev/disk/by-id/google-{meta['device_name']}' || test -b '/dev/disk/by-id/google-{disk_name}'",
            check=False, timeout=15,
        )
        if probe.returncode == 0:
            print(f">>> Disk '{disk_name}' is attached and recognized.")
            return True

    if not disk_exists(vm, disk_name):
        print(f">>> Target disk '{disk_name}' does not exist in GCP.")
        print(f">>> Auto-creating and initializing {size_gb or meta['size_gb']}GB disk...")
        return create_and_attach_disk(vm, disk_name, size_gb, meta["description"], on_hdd_fallback=on_hdd_fallback)

    if disk_name not in {d["name"] for d in secondary_disks(vm)}:
        print(f">>> Attaching {disk_name} to {vm['instance']}...")
        return attach_disk(vm, disk_name)
    print(f">>> Disk '{disk_name}' is attached to {vm['instance']}.")
    return True


def mount_disk_on_vm(vm: dict, target_disk: str, mount_point: str) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    resolve_cmd = build_vm_resolve_dev_cmd(disk_name, meta["device_name"], actual_dev)
    mp = shlex.quote(mount_point)
    cmd = f"""{resolve_cmd}
if ! sudo blkid "$REAL_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
    sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
fi
for omp in $(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); do
    if [ -n "$omp" ] && [ "$omp" != {mp} ]; then
        sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
        sudo umount "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
    fi
done
if [ -L {mp} ]; then sudo rm -f {mp}; fi
sudo mkdir -p {mp}
if mountpoint -q {mp}; then
    CUR_SRC=$(findmnt -rn -T {mp} -o SOURCE 2>/dev/null || true)
    CUR_REAL=$(readlink -f "$CUR_SRC" 2>/dev/null || echo "$CUR_SRC")
    if [ "$CUR_REAL" != "$REAL_DEV" ]; then
        sudo swapoff {mp}/swapfile 2>/dev/null || true
        sudo umount {mp} 2>/dev/null || sudo umount -l {mp} 2>/dev/null || true
    fi
fi
if ! mountpoint -q {mp}; then
    sudo mount -o discard,defaults,noatime,nofail "$REAL_DEV" {mp}
fi
sudo resize2fs "$REAL_DEV" 2>/dev/null || true
sudo chown $USER:$USER {mp} 2>/dev/null || true
if [ -f {mp}/swapfile ] && ! grep -q "{mp}/swapfile" /proc/swaps 2>/dev/null; then
    sudo chmod 600 {mp}/swapfile 2>/dev/null || true
    sudo swapon {mp}/swapfile 2>/dev/null || {{ sudo mkswap {mp}/swapfile 2>/dev/null && sudo swapon {mp}/swapfile 2>/dev/null; }} || true
fi
[ -L {mp}/source ] && rm -f {mp}/source 2>/dev/null || true
"""
    res = vm_exec(vm, cmd, check=False, timeout=180)
    if res.returncode != 0:
        print(f">>> Error mounting {disk_name} at {mount_point}:")
        print((res.stderr or res.stdout or "").strip()[-800:])
        return False
    return True


def unmount_disk_on_vm(vm: dict, target_disk: str) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    fallback_mp = meta["default_mount"] or "/mnt/rom"
    cmd = f"""DEV=''
for c in '/dev/disk/by-id/google-{actual_dev}' '/dev/disk/by-id/google-{meta['device_name']}' '/dev/disk/by-id/google-{disk_name}'; do
    if [ -b "$c" ]; then DEV="$c"; break; fi
done
if [ -n "$DEV" ]; then
    REAL_DEV=$(readlink -f "$DEV")
    for omp in $(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); do
        [ -z "$omp" ] && continue
        sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
        sudo umount "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
        sudo sed -i "\\|$omp|d" /etc/fstab 2>/dev/null || true
    done
elif mountpoint -q '{fallback_mp}' 2>/dev/null; then
    sudo swapoff '{fallback_mp}/swapfile' 2>/dev/null || true
    sudo umount -l '{fallback_mp}' 2>/dev/null || true
fi
"""
    return vm_exec(vm, cmd, check=False, timeout=120).returncode == 0


def is_mounted(vm: dict, mount_point: str) -> bool:
    return vm_exec(vm, f"mountpoint -q {shlex.quote(mount_point)}", check=False, timeout=15).returncode == 0


def create_and_attach_disk(
    vm: dict,
    target_disk: str,
    size_gb: int | None = None,
    description: str = "",
    on_hdd_fallback: Callable[[], bool] | None = None,
) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    size_gb = int(size_gb or meta["size_gb"])
    description = description or meta["description"]
    dev_name = meta["device_name"]

    print("=" * 60)
    print(f" Creating & Auto-Linking Disk: {disk_name} ({size_gb}GB)")
    print("=" * 60)

    if disk_exists(vm, disk_name):
        current = get_disk_size(vm, disk_name)
        print(f" ✔ Disk '{disk_name}' already exists in GCP ({current or '?'}GB).")
        if current and current < size_gb:
            print(f">>> Growing '{disk_name}' from {current}GB to {size_gb}GB...")
            res = run_gcloud(["compute", "disks", "resize", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB", "--quiet", *_project_arg(vm)], check=False, timeout=300)
            print(" ✔ Disk resized." if res.returncode == 0 else f">>> Resize failed: {(res.stderr or res.stdout).strip()}")
    else:
        res = run_gcloud([
            "compute", "disks", "create", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB",
            f"--type={meta['disk_type']}", f"--description={description}", "--quiet", *_project_arg(vm),
        ], check=False, timeout=300)
        if res.returncode != 0:
            if on_hdd_fallback and not on_hdd_fallback():
                print(">>> Aborting disk creation.")
                return False
            res = run_gcloud([
                "compute", "disks", "create", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB",
                "--type=pd-standard", f"--description={description}", "--quiet", *_project_arg(vm),
            ], check=False, timeout=300)
            if res.returncode != 0:
                print(f">>> Failed to create disk {disk_name}: {(res.stderr or res.stdout).strip()}")
                return False

    if disk_name not in {d["name"] for d in secondary_disks(vm)}:
        print(f">>> Attaching {disk_name} to {vm['instance']} (device-name: {dev_name})...")
        if not attach_disk(vm, disk_name, dev_name):
            return False
    else:
        print(f" ✔ Disk '{disk_name}' is already attached to {vm['instance']}.")

    if not is_vm_running(vm):
        print(">>> Starting VM to initialize the filesystem...")
        if not start_vm_with_failover(vm):
            return False

    if meta["is_general"]:
        actual_dev = get_attached_device_name(vm, disk_name, dev_name)
        resolve_cmd = build_vm_resolve_dev_cmd(disk_name, dev_name, actual_dev)
        vm_exec(vm, f"""{resolve_cmd}
if ! sudo blkid "$REAL_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
    sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
    TMP_MP=$(mktemp -d /tmp/gcp_init.XXXXXX)
    sudo mount "$REAL_DEV" "$TMP_MP" && sudo chown $USER:$USER "$TMP_MP" && sudo umount "$TMP_MP"
    rmdir "$TMP_MP" 2>/dev/null || true
fi
""", check=False, timeout=240)
        print(f">>> General disk '{disk_name}' is initialized and ready!")
        return True

    mp = meta["default_mount"] or "/mnt/rom"
    if not mount_disk_on_vm(vm, disk_name, mp):
        return False
    print(f">>> Disk {disk_name} is formatted and ready at {mp}!")
    return True


def delete_disk_gcp(vm: dict, disk_name: str) -> bool:
    disk_name = normalize_disk_name(disk_name, vm)
    if disk_name in (vm["instance"], *BOOT_DISK_MARKERS):
        print(f">>> Error: '{disk_name}' is the VM boot disk and cannot be deleted.")
        return False
    if is_vm_running(vm):
        unmount_disk_on_vm(vm, disk_name)
    if get_disk_users(vm, disk_name):
        detach_disk(vm, disk_name)
    res = run_gcloud(["compute", "disks", "delete", disk_name, f"--zone={vm['zone']}", "--quiet", *_project_arg(vm)], check=False, timeout=180)
    return res.returncode == 0


def format_disk_gcp(vm: dict, disk_name: str) -> bool:
    disk_name = normalize_disk_name(disk_name, vm)
    meta = get_disk_meta(disk_name, vm)
    if not ensure_disk_attached(vm, disk_name):
        return False
    if not is_vm_running(vm) and not start_vm_with_failover(vm):
        return False

    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    resolve_cmd = build_vm_resolve_dev_cmd(disk_name, meta["device_name"], actual_dev)
    cmd = f"""{resolve_cmd}
set -e
tmux kill-session -t rom-build 2>/dev/null || true
ALL_MOUNTS=$(lsblk -rn -o MOUNTPOINT "$REAL_DEV" 2>/dev/null | grep -v '^$' || true)
if [ -z "$ALL_MOUNTS" ]; then ALL_MOUNTS=$(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); fi
for omp in $ALL_MOUNTS; do
    [ -z "$omp" ] && continue
    sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
    sudo fuser -km "$omp" 2>/dev/null || true
    sudo umount -f "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
done
sudo fuser -km "$REAL_DEV" 2>/dev/null || true
sleep 1
sudo wipefs -af "$REAL_DEV" 2>/dev/null || true
sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
TMP_MP=$(mktemp -d /tmp/gcp_fmt.XXXXXX)
sudo mount "$REAL_DEV" "$TMP_MP"
sudo chown $USER:$USER "$TMP_MP"
sudo chmod 755 "$TMP_MP"
rm -f "$TMP_MP/.gcp_build_target" "$TMP_MP/build.status" "$TMP_MP/build.log" 2>/dev/null || true
sudo umount "$TMP_MP"
rmdir "$TMP_MP" 2>/dev/null || true
sudo blkid "$REAL_DEV" | grep -q 'TYPE="ext4"'
"""
    res = vm_exec(vm, cmd, check=False, timeout=600)
    if res.returncode != 0:
        print(f">>> Error: Failed to format {disk_name}:")
        print((res.stderr or res.stdout or "").strip()[-1000:])
        return False
    if meta.get("default_mount"):
        if not mount_disk_on_vm(vm, disk_name, meta["default_mount"]):
            return False
        print(f">>> Disk {disk_name} formatted cleanly (ext4) and mounted at {meta['default_mount']}.")
    else:
        print(f">>> Disk {disk_name} formatted cleanly (ext4)!")
    return True


def get_mount_info(vm: dict, refresh: bool = False) -> dict:
    if not is_vm_running(vm):
        return {}
    key = f"{vm.get('instance', '')}:{vm.get('zone', '')}"
    now = time.time()
    if not refresh and key in _MOUNT_CACHE:
        ts, data = _MOUNT_CACHE[key]
        if now - ts < 30.0:
            return data
    cmd = r"""
for link in /dev/disk/by-id/google-*; do
  [ -e "$link" ] || continue
  case "$link" in *-part*) continue ;; esac
  devname="${link##*/google-}"
  blk=$(readlink -f "$link" 2>/dev/null || true)
  [ -b "$blk" ] || continue
  mp=$(lsblk -rn -o MOUNTPOINT "$blk" 2>/dev/null | grep -v "^$" | grep -v "^\[SWAP\]$" | awk '$0 !~ /^\/boot/ { print; found=1; exit } END { if (!found) exit 0 }')
  if [ -n "$mp" ]; then
    df -hP "$mp" 2>/dev/null | awk -v d="$devname" -v m="$mp" 'NR==2{ printf "%s|%s|%s|%s|%s\n", d, $3, $4, $5, m }'
    continue
  fi
  fs=$(lsblk -rn -o FSTYPE "$blk" 2>/dev/null | head -n 1)
  if [ "$fs" = "ext4" ] || [ "$fs" = "ext3" ] || [ "$fs" = "ext2" ]; then
    out=$(sudo -n dumpe2fs -h "$blk" 2>/dev/null | awk -v d="$devname" '
      function h(bytes) {
        if (bytes >= 1073741824) return sprintf("%.0fG", bytes / 1073741824);
        if (bytes >= 1048576) return sprintf("%.0fM", bytes / 1048576);
        return sprintf("%.0fK", bytes / 1024);
      }
      /^Block count:/ { bc = $NF + 0 }
      /^Free blocks:/ { fb = $NF + 0 }
      /^Block size:/ { bs = $NF + 0 }
      END {
        if (bc > 0 && bs > 0) {
          used = (bc - fb) * bs; free = fb * bs;
          pct = (bc > 0) ? sprintf("%.0f%%", ((bc - fb) * 100.0) / bc) : "-";
          printf "%s|%s|%s|%s|(unmounted)\n", d, h(used), h(free), pct;
        }
      }')
    [ -n "$out" ] && echo "$out" && continue
  fi
  echo "${devname}|-|-|-|(unmounted)"
done
"""
    res = vm_exec(vm, cmd, check=False, timeout=60)
    mounts: dict[str, dict] = {}
    for line in (res.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) == 5:
            mounts[parts[0]] = {"used": parts[1], "free": parts[2], "pct": parts[3], "mount_point": parts[4]}
    _MOUNT_CACHE[key] = (now, mounts)
    return mounts

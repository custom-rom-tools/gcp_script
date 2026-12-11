"""VM Swap Management Service (pure backend operations)."""

from __future__ import annotations

import shlex

from cli.infra.ssh import is_vm_running, vm_exec, vm_exec_stream
from shared.config import get_build_defaults

SWAP_PATHS = tuple(
    f"{get_build_defaults(target)['disk_mount'].rstrip('/')}/swapfile"
    for target in ("rom", "recovery", "kernel", "linux", "port_rom")
) + ("/swapfile",)


def get_swap_status(vm: dict) -> str:
    if not is_vm_running(vm):
        return "VM is offline."
    res = vm_exec(vm, "swapon --show; echo '---'; free -h", check=False, timeout=15)
    return (res.stdout or "").replace("\r", "").strip()


def get_swap_details(vm: dict) -> dict:
    if not is_vm_running(vm):
        return {"online": False, "active": [], "files": [], "ram_total": "", "ram_used": "", "ram_free": "", "swap_total": "", "swap_used": "", "swap_free": ""}
    cmd = (
        "free -h | awk '/^Mem:/{printf \"MEM|%s|%s|%s\\n\",$2,$3,$4} /^Swap:/{printf \"SWP|%s|%s|%s\\n\",$2,$3,$4}'; "
        "swapon --show=NAME,SIZE,USED,PRIO --noheadings 2>/dev/null | awk '{printf \"ACT|%s|%s|%s|%s\\n\",$1,$2,$3,$4}'; "
        f"for p in {' '.join(SWAP_PATHS)}; do "
        "[ -f \"$p\" ] && stat -c 'FIL|%n|%s' \"$p\" 2>/dev/null || true; "
        "done"
    )
    res = vm_exec(vm, cmd, check=False, timeout=15)
    info: dict = {"online": True, "active": [], "files": [], "ram_total": "-", "ram_used": "-", "ram_free": "-", "swap_total": "0B", "swap_used": "0B", "swap_free": "0B"}
    for line in (res.stdout or "").replace("\r", "").splitlines():
        parts = line.strip().split("|")
        if parts[0] == "MEM" and len(parts) >= 4:
            info["ram_total"], info["ram_used"], info["ram_free"] = parts[1:4]
        elif parts[0] == "SWP" and len(parts) >= 4:
            info["swap_total"], info["swap_used"], info["swap_free"] = parts[1:4]
        elif parts[0] == "ACT" and len(parts) >= 4:
            info["active"].append({"path": parts[1], "size": parts[2], "used": parts[3], "prio": parts[4] if len(parts) > 4 else ""})
        elif parts[0] == "FIL" and len(parts) >= 3:
            try:
                sz_gb = int(parts[2]) / (1024**3)
                sz_str = f"{sz_gb:.1f}G"
            except ValueError:
                sz_str = parts[2]
            info["files"].append({"path": parts[1], "size": sz_str})
    return info


def _create_swapfile(vm: dict, path: str, size_gb: int, fstab: bool = False) -> bool:
    if not is_vm_running(vm):
        return False
    quoted = shlex.quote(path)
    fstab_line = shlex.quote(f"{path} none swap sw,nofail 0 0")
    fstab_cmd = (
        f"if ! grep -Fq {quoted} /etc/fstab 2>/dev/null; then "
        f"printf '%s\\n' {fstab_line} | sudo tee -a /etc/fstab >/dev/null; fi && "
    ) if fstab else ""
    cmd = (
        f"sudo swapoff {quoted} 2>/dev/null || true && "
        f"sudo rm -f {quoted} && "
        f"(sudo fallocate -l {int(size_gb)}G {quoted} || "
        f"sudo dd if=/dev/zero of={quoted} bs=1M count={int(size_gb) * 1024} status=progress) && "
        f"sudo chmod 600 {quoted} && "
        f"sudo mkswap {quoted} && "
        f"sudo swapon {quoted} && "
        f"{fstab_cmd}"
        "sudo sysctl -w vm.swappiness=20 >/dev/null 2>&1 || true"
    )
    print(f">>> Creating {int(size_gb)}GB swapfile at {path}...", flush=True)
    return vm_exec_stream(vm, cmd, timeout=300) == 0


def create_swap(vm: dict, size_gb: int = 32, target_dir: str | None = None) -> bool:
    target_dir = target_dir or get_build_defaults("rom")["disk_mount"]
    return _create_swapfile(vm, f"{target_dir.rstrip('/')}/swapfile", size_gb, fstab=False)


def create_boot_swap(vm: dict, size_gb: int = 8) -> bool:
    return _create_swapfile(vm, "/swapfile", size_gb, fstab=True)


def disable_all_swap(vm: dict, delete_file: bool = True) -> bool:
    if not is_vm_running(vm):
        return False
    paths = " ".join(SWAP_PATHS)
    rm_cmd = f"&& sudo rm -f {paths}" if delete_file else ""
    cmd = f"sudo swapoff -a {rm_cmd} && sudo sed -i '/swapfile/d' /etc/fstab 2>/dev/null || true"
    return vm_exec(vm, cmd, check=False, timeout=60).returncode == 0


def find_existing_swapfiles(vm: dict) -> list[dict]:
    if not is_vm_running(vm):
        return []
    paths = " ".join(SWAP_PATHS)
    cmd = (
        f"for p in {paths}; do "
        "[ -f \"$p\" ] && { active=0; grep -q \"$p\" /proc/swaps 2>/dev/null && active=1; "
        "stat -c \"%s\" \"$p\" 2>/dev/null | awk -v p=\"$p\" -v a=\"$active\" '{printf \"%s|%.1fG|%s\\n\", p, $1/1073741824, a}'; }; "
        "done"
    )
    res = vm_exec(vm, cmd, check=False, timeout=15)
    found: list[dict] = []
    for line in (res.stdout or "").replace("\r", "").splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3:
            found.append({"path": parts[0], "size": parts[1], "active": parts[2] == "1"})
    return found


def delete_swapfile_at(vm: dict, path: str) -> bool:
    quoted = shlex.quote(path)
    cmd = (
        f"sudo swapoff {quoted} 2>/dev/null || true; "
        f"sudo rm -f {quoted}; "
        f"if [ -f /etc/fstab ]; then "
        f"tmp_fstab=$(mktemp) && grep -Fv {quoted} /etc/fstab > \"$tmp_fstab\" && "
        f"sudo mv \"$tmp_fstab\" /etc/fstab && sudo chmod 644 /etc/fstab; "
        f"fi"
    )
    return vm_exec(vm, cmd, check=False, timeout=60).returncode == 0

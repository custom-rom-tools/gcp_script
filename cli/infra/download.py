"""Artifact Discovery & SCP Pull Backend (no interactive prompts)."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from cli.infra.gcloud import REPO_ROOT
from cli.infra.ssh import is_vm_running, vm_exec, vm_pull

PATTERNS = {
    "rom": ["*.zip", "*sha256*", "*md5*", "*json"],
    "recovery": [
        "OrangeFox*.zip", "OrangeFox*.img", "TWRP*.zip", "TWRP*.img",
        "recovery*.img", "*.img", "*sha256*", "*md5*",
    ],
    "kernel": ["*-AnyKernel3-*.zip", "*Atoll-Kernel*.zip", "*KSU*.zip", "*SukiSU*.zip", "*.zip", "boot.img", "dtbo.img", "*sha256*", "*md5*"],
    "port": [
        "UbuntuTouch*.zip", "SailfishOS*.zip", "*.zip",
        "halium-boot.img", "hybris-boot.img", "boot.img", "dtbo.img",
        "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
    ],
    "port-ubuntu": [
        "UbuntuTouch*.zip", "*halium*.zip", "halium-boot.img", "dtbo.img",
        "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
    ],
    "port-sailfish": [
        "SailfishOS*.zip", "*hybris*.zip", "hybris-boot.img", "boot.img", "dtbo.img",
        "system.img", "vendor.img", "odm.img", "*sha256*", "*md5*",
    ],
    "port-rom": [
        "OxygenOS*.zip", "ColorOS*.zip", "RealmeUI*.zip", "HyperOS*.zip", "OneUI*.zip",
        "*-Port-*.zip", "*.zip", "*sha256*", "*md5*",
    ],
}

ARTIFACT_NAMES = {
    "rom": "ROM ZIPs",
    "recovery": "Recovery Builds",
    "kernel": "Kernel Builds",
    "port": "Linux OS Builds",
    "port-ubuntu": "Ubuntu Touch Builds",
    "port-sailfish": "Sailfish OS Builds",
    "port-rom": "OEM Port ROMs",
    "log": "Build Log",
}


def find_remote_artifacts(vm: dict, artifact_type: str) -> list[tuple[str, str]]:
    """Return remote [(size, path), ...] matching artifact_type."""
    patterns = PATTERNS.get(artifact_type, PATTERNS["rom"])
    quoted_patterns = " ".join(f"-name {shlex.quote(pat)}" for pat in patterns)
    quoted_patterns = quoted_patterns.replace(" -name ", " -o -name ")
    if artifact_type == "kernel":
        roots = "/mnt/kernel /mnt/rom /tmp"
        path_filter = ""
        name_filter = "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*' -not -path '*/toolchains/*'"
    elif artifact_type == "recovery":
        roots = "/mnt/recovery /mnt/rom /tmp"
        path_filter = "-path '*/out/target/product/*'"
        name_filter = ""
    elif artifact_type in ("port", "port-ubuntu", "port-sailfish"):
        roots = "/mnt/port /mnt/rom /tmp"
        path_filter = "-path '*/out/target/product/*'"
        if artifact_type == "port-ubuntu":
            path_filter = "-path '*/ubuntu*'"
        elif artifact_type == "port-sailfish":
            path_filter = "-path '*/sailfish*'"
        name_filter = "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'"
    elif artifact_type == "port-rom":
        roots = "/mnt/port-rom /mnt/rom /tmp"
        path_filter = "-path '*/out/target/product/*'"
        name_filter = "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*' -not -path '*/donor_raw/*'"
    else:
        roots = "/mnt/rom /mnt/recovery /mnt/kernel /mnt/port /mnt/port-rom /tmp"
        path_filter = "-path '*/out/target/product/*'"
        name_filter = "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'"
    cmd = (
        f"for root in {roots}; do "
        "  if [ -d \"$root\" ]; then "
        f"    find \"$root\" -maxdepth 6 {path_filter} -type f \\( {quoted_patterns} \\) {name_filter} "
        "      -printf '%s|%p\\n' 2>/dev/null; "
        "  fi; "
        "done | awk -F'|' '!seen[$2]++'"
    )
    res = vm_exec(vm, cmd, check=False, timeout=30)
    results: list[tuple[str, str]] = []
    for line in (res.stdout or "").splitlines():
        if "|" in line:
            size_str, path = line.strip().split("|", 1)
            try:
                mb = int(size_str) / (1024 * 1024)
                human = f"{mb / 1024:.2f}GB" if mb >= 1024 else f"{mb:.1f}MB"
            except ValueError:
                human = size_str
            results.append((human, path))
    results.sort(key=lambda item: ("/tmp/" in item[1], item[1]))
    return results


def parse_selection(text: str, count: int) -> list[int]:
    """Parse 'all', '1', or '1,3' into 0-based indices."""
    val = text.strip().lower()
    if val in ("a", "all"):
        return list(range(count))
    chosen: list[int] = []
    for part in re.split(r"[\s,]+", val):
        if part.isdigit():
            idx = int(part) - 1
            if 0 <= idx < count and idx not in chosen:
                chosen.append(idx)
    return chosen


def pull_one_artifact(vm: dict, remote_path: str, local_dir: Path, label: str = "Artifact") -> bool:
    local_dir.mkdir(parents=True, exist_ok=True)
    local_dest = local_dir / Path(remote_path).name
    print(f">>> Downloading {Path(remote_path).name} -> {local_dest}...")
    res = vm_pull(vm, [remote_path], str(local_dest))
    if res.returncode == 0 and local_dest.is_file():
        print(f">>> {label} saved: {local_dest}")
        return True
    print(f">>> Error: Failed to download {remote_path}: {(res.stderr or res.stdout).strip()}")
    return False


def download_single_log(vm: dict, remote_path: str, local_dir: Path | None = None) -> bool:
    local_dir = local_dir or REPO_ROOT / "downloads" / "logs"
    local_dir.mkdir(parents=True, exist_ok=True)
    name = Path(remote_path).name
    parent_tag = Path(remote_path).parent.name or "vm"
    local_name = name if name.startswith("build_") else f"{parent_tag}_{name}"
    local_dest = local_dir / local_name
    print(f">>> Downloading {remote_path} -> {local_dest}...")
    res = vm_pull(vm, [remote_path], str(local_dest))
    if res.returncode == 0 and local_dest.is_file():
        print(f">>> Log saved: {local_dest}")
        return True
    print(f">>> Error: Failed to download {remote_path}: {(res.stderr or res.stdout).strip()}")
    return False


def download_log_smart(vm: dict, remote_path: str = "", local_dir: Path | None = None) -> bool:
    local_dir = local_dir or REPO_ROOT / "downloads" / "logs"
    local_dir.mkdir(parents=True, exist_ok=True)

    target_remote = remote_path
    if not target_remote:
        res = vm_exec(
            vm,
            "ls -t /mnt/rom/build.log.failed /mnt/recovery/build.log.failed "
            "/mnt/kernel/build.log.failed /mnt/port/build.log.failed /mnt/port-rom/build.log.failed "
            "/mnt/rom/build.log /mnt/recovery/build.log /mnt/kernel/build.log /mnt/port/build.log "
            "/mnt/port-rom/build.log /tmp/build.log 2>/dev/null | head -n 1",
            check=False, timeout=15,
        )
        target_remote = (res.stdout or "").strip()
    if not target_remote:
        print(">>> No build log found on the VM.")
        return False

    tmp_clean = f"/tmp/dl_clean_{os.getpid()}.log"
    vm_exec(
        vm,
        f"tr '\\r' '\\n' < {shlex.quote(target_remote)} | sed -E 's/\\x1b\\[[0-9;?]*[A-Za-z]//g' > {tmp_clean}",
        check=False, timeout=45,
    )
    local_file = local_dir / f"build_{vm['instance']}.log"
    res = vm_pull(vm, [tmp_clean], str(local_file))
    vm_exec(vm, f"rm -f {tmp_clean}", check=False, timeout=10)
    if res.returncode == 0 and local_file.is_file():
        print(f">>> Build log saved: {local_file}")
        return True
    print(f">>> Error: Failed to download build log: {(res.stderr or res.stdout).strip()}")
    return False


def auto_download_failed_log(vm: dict, mount_point: str) -> Path | None:
    """Pull a failed build log locally in the background."""
    if not is_vm_running(vm):
        return None
    local_dir = REPO_ROOT / "downloads" / "logs"
    local_dir.mkdir(parents=True, exist_ok=True)
    remote_check = (
        f"for p in {shlex.quote(mount_point + '/build.log.failed')} "
        f"{shlex.quote(mount_point + '/build.log')}; do "
        '[ -s "$p" ] && echo "$p" && break; done'
    )
    res = vm_exec(vm, remote_check, check=False, timeout=15)
    remote_log = (res.stdout or "").strip().splitlines()[0] if res.stdout else ""
    if not remote_log:
        return None
    local_file = local_dir / f"build_failed_{vm['instance']}.log"
    pull = vm_pull(vm, [remote_log], str(local_file))
    if pull.returncode == 0 and local_file.is_file() and local_file.stat().st_size > 0:
        print(f"\n>>> [AUTO-DOWNLOAD] Failed build log saved: {local_file}", flush=True)
        return local_file
    return None

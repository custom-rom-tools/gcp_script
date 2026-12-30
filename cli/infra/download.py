"""Artifact Discovery & SCP Pull Backend (no interactive prompts)."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from uuid import uuid4

from cli.infra.gcloud import REPO_ROOT
from cli.infra.ssh import is_vm_running, vm_exec, vm_pull
from cli.targets import ARTIFACT_NAMES, DOWNLOAD_SPECS, get_download_spec
from shared.config import get_build_defaults
from shared.log_clean import clean_log_file

PATTERNS = {k: v["patterns"] for k, v in DOWNLOAD_SPECS.items() if "patterns" in v}


def find_remote_artifacts(
    vm: dict,
    artifact_type: str,
    *,
    search_roots: tuple[str, ...] | None = None,
) -> list[tuple[str, str]]:
    """Return remote [(size, path), ...] matching artifact_type via target download spec."""
    spec = get_download_spec(artifact_type)
    patterns = spec.get("patterns") or PATTERNS["rom"]
    quoted_patterns = " ".join(f"-name {shlex.quote(pat)}" for pat in patterns)
    quoted_patterns = quoted_patterns.replace(" -name ", " -o -name ")
    if search_roots is not None:
        roots = " ".join(shlex.quote(root) for root in search_roots)
    else:
        roots = spec.get("roots") or " ".join(
            get_build_defaults(target)["disk_mount"]
            for target in ("rom", "recovery", "kernel", "linux", "port_rom")
        ) + " /tmp"
    path_filter = spec.get("path_filter", "-path '*/out/target/product/*'")
    name_filter = spec.get("name_filter", "")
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


def _local_log_filename(remote_path: str) -> str:
    """Derive a clean, collision-free local filename from a VM log path under ~/build."""
    p = Path(remote_path)
    name = p.name
    if "/build/" in remote_path:
        tail = remote_path.split("/build/", 1)[1].strip("/")
        parts = [seg for seg in tail.split("/") if seg and seg != "archive"]
        if len(parts) >= 2:
            prefix = "_".join(parts[:-1])
            return f"{prefix}_{parts[-1]}"
    parent_tag = p.parent.name or "vm"
    return name if name.startswith("build_") else f"{parent_tag}_{name}"


def _pull_clean_log(vm: dict, remote_path: str, local_dest: Path):
    """Sanitize a remote build log cleanly on the VM (or locally as fallback) and save to local_dest."""
    tmp_clean = f"/tmp/dl_clean_{os.getpid()}_{uuid4().hex[:8]}.log"
    cleaner_path = REPO_ROOT / "shared" / "log_clean.py"
    remote_cleaned = False
    if cleaner_path.is_file():
        clean_res = vm_exec(
            vm,
            f"python3 - {shlex.quote(remote_path)} {shlex.quote(tmp_clean)}",
            check=False,
            timeout=60,
            stdin_data=cleaner_path.read_text(encoding="utf-8"),
        )
        remote_cleaned = clean_res.returncode == 0

    src_to_pull = tmp_clean if remote_cleaned else remote_path
    res = vm_pull(vm, [src_to_pull], str(local_dest))
    if remote_cleaned:
        vm_exec(vm, f"rm -f {shlex.quote(tmp_clean)}", check=False, timeout=10)

    if res.returncode == 0 and local_dest.is_file() and not remote_cleaned:
        try:
            clean_log_file(local_dest)
        except Exception:
            pass
    return res


def download_single_log(vm: dict, remote_path: str, local_dir: Path | None = None) -> bool:
    local_dir = local_dir or REPO_ROOT / "downloads" / "logs"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_dest = local_dir / _local_log_filename(remote_path)
    print(f">>> Downloading {remote_path} -> {local_dest}...")
    res = _pull_clean_log(vm, remote_path, local_dest)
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
        log_paths = " ".join(
            shlex.quote(f"{get_build_defaults(target)['disk_mount'].rstrip('/')}/{filename}")
            for target in ("rom", "recovery", "kernel", "linux", "port_rom")
            for filename in ("build.log.failed", "build.log")
        )
        res = vm_exec(
            vm,
            (
                'ACTIVE_DIR=""; [ -f "$HOME/build/.active_dir" ] && ACTIVE_DIR=$(cat "$HOME/build/.active_dir" 2>/dev/null || true); '
                'for p in "$ACTIVE_DIR/build.log.failed" "$ACTIVE_DIR/build.log"; do [ -s "$p" ] && echo "$p" && exit 0; done; '
                'HOME_LOG=$(find "$HOME/build" -maxdepth 4 -type f \\( -name "build.log.failed" -o -name "build.log" \\) -printf "%T@ %p\\n" 2>/dev/null | sort -rn | head -n 1 | cut -d" " -f2-); '
                '[ -n "$HOME_LOG" ] && echo "$HOME_LOG" && exit 0; '
                f"ls -t {log_paths} /tmp/build.log 2>/dev/null | head -n 1"
            ),
            check=False, timeout=15,
        )
        target_remote = (res.stdout or "").strip()
    if not target_remote:
        print(">>> No build log found on the VM.")
        return False

    local_file = local_dir / _local_log_filename(target_remote)
    res = _pull_clean_log(vm, target_remote, local_file)
    if res.returncode == 0 and local_file.is_file():
        print(f">>> Build log saved: {local_file}")
        return True
    print(f">>> Error: Failed to download build log: {(res.stderr or res.stdout).strip()}")
    return False


def auto_download_failed_log(vm: dict, log_dir_or_mount: str) -> Path | None:
    """Pull a failed build log locally in the background."""
    if not is_vm_running(vm):
        return None
    local_dir = REPO_ROOT / "downloads" / "logs"
    local_dir.mkdir(parents=True, exist_ok=True)
    remote_check = (
        f"for p in {shlex.quote(log_dir_or_mount.rstrip('/') + '/build.log.failed')} "
        f"{shlex.quote(log_dir_or_mount.rstrip('/') + '/build.log')}; do "
        '[ -s "$p" ] && echo "$p" && break; done'
    )
    res = vm_exec(vm, remote_check, check=False, timeout=15)
    remote_log = (res.stdout or "").strip().splitlines()[0] if res.stdout else ""
    if not remote_log:
        return None
    base_name = _local_log_filename(remote_log)
    if base_name.endswith(".log.failed"):
        base_name = base_name[:-len(".log.failed")] + "_failed.log"
    local_file = local_dir / (base_name if base_name.startswith("build_failed_") else f"build_failed_{base_name}")
    pull = _pull_clean_log(vm, remote_log, local_file)
    if pull.returncode == 0 and local_file.is_file() and local_file.stat().st_size > 0:
        print(f"\n>>> [AUTO-DOWNLOAD] Failed build log saved: {local_file}", flush=True)
        return local_file
    return None

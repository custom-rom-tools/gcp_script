"""
Artifact Download Service (cli/services/download.py)
Pulls ROM zips, recovery images, kernel boot images and build logs from the
mounted GCP data disks into ``~/Downloads`` using the multiplexed SCP path.

Artifacts are discovered only in each workspace's
``out/target/product/<device>`` output tree and can be downloaded selectively.
"""

from __future__ import annotations

import re
import shlex
import tempfile
import time
from pathlib import Path

from cli.base import is_interactive, read_input, GREEN, CYAN, RED, NC, print_table
from cli.services.vm import is_vm_running, vm_exec, vm_pull
from cli.services.monitor import get_active_log_path, list_available_build_logs

def _resolve_download_dir() -> Path:
    p = Path.home() / "Downloads"
    try:
        p.mkdir(parents=True, exist_ok=True)
        test = p / ".write_probe"
        test.touch()
        test.unlink(missing_ok=True)
        return p
    except (PermissionError, OSError):
        fallback = Path.home() / ".gcp_farm" / "downloads"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


MOUNTS = ("/mnt/rom", "/mnt/recovery", "/mnt/kernel")
DOWNLOAD_DIR = _resolve_download_dir()
LOCAL_LOGS_DIR = Path.home() / ".gcp_farm" / "logs"

PATTERNS = {
    "rom": ("*.zip",),
    "recovery": ("*OrangeFox*", "*twrp*", "recovery.img", "recovery.zip"),
    "kernel": ("Atoll-*.zip", "*Kernel*.zip", "boot.img", "dtbo.img"),
}
ARTIFACT_NAMES = {
    "rom": "ROM package",
    "recovery": "recovery package",
    "kernel": "kernel package",
}
RECOVERY_HINTS = re.compile(r"(orangefox|twrp|recovery)", re.IGNORECASE)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _artifact_origin(remote: str) -> str:
    """Return a short ``mount/workspace/device`` label for a remote path."""
    for mount in MOUNTS:
        if remote.startswith(mount + "/"):
            rel = remote[len(mount) + 1:]
            parts = rel.split("/")
            mount_name = mount.rsplit("/", 1)[-1]
            if "out" in parts:
                idx = parts.index("out")
                workspace = "/".join(parts[:idx])
                if len(parts) > idx + 2 and parts[idx + 1] == "kernel":
                    return "/".join(filter(None, (mount_name, workspace)))
                device = parts[idx + 3] if len(parts) > idx + 3 else ""
                return "/".join(filter(None, (mount_name, workspace, device)))
            return mount_name
    return "remote"


def _find_artifacts(
    vm: dict,
    patterns: tuple[str, ...],
    *,
    include_kernel_out: bool = False,
) -> list[dict]:
    """Find matching files under ``<workspace>/out/target/product/<device>`` (and ``out/kernel`` when requested).

    Only the build output trees are scanned; unrelated zips or images
    elsewhere on the data disk are intentionally ignored.  Results are
    returned newest first and include the remote size and modification time.
    """
    name_expr = " -o ".join(f"-iname {shlex.quote(p)}" for p in patterns)
    files: dict[str, dict] = {}
    for mount in MOUNTS:
        q_mount = shlex.quote(mount)
        cmd = (
            f"for root in {q_mount}/out/target/product {q_mount}/*/out/target/product; do "
            f"[ -d \"$root\" ] || continue; "
            f"find \"$root\" -mindepth 2 -maxdepth 2 -type f \\( {name_expr} \\) "
            f"-printf '%T@\\t%s\\t%p\\n' 2>/dev/null; "
            f"done"
        )
        if include_kernel_out:
            cmd += (
                f"; for kdir in {q_mount}/out/kernel {q_mount}/*/out/kernel; do "
                f"[ -d \"$kdir\" ] || continue; "
                f"find \"$kdir\" -maxdepth 1 -type f \\( {name_expr} \\) "
                f"-printf '%T@\\t%s\\t%p\\n' 2>/dev/null; "
                f"done"
            )
        res = vm_exec(vm, cmd, check=False, timeout=90)
        for line in (res.stdout or "").replace("\r", "").splitlines():
            parts = line.strip().split("\t", 2)
            if len(parts) != 3:
                continue
            try:
                mtime = float(parts[0])
                size = int(parts[1])
            except ValueError:
                continue
            path = parts[2].strip()
            if path and path not in files:
                files[path] = {"path": path, "size": size, "mtime": mtime}
    return sorted(files.values(), key=lambda item: item["mtime"], reverse=True)


def _parse_selection(raw: str, count: int) -> list[int] | None:
    """Parse ``all``, ``1,3`` or ``1-3`` into zero-based indexes."""
    value = (raw or "").strip().lower()
    if value in ("", "0", "a", "all", "*"):
        return list(range(count))
    if value in ("q", "quit", "exit"):
        return []

    selected: set[int] = set()
    for token in re.split(r"[,\s]+", value):
        if not token:
            continue
        match = re.fullmatch(r"(\d+)-(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                start, end = end, start
            if start < 1 or end > count:
                return None
            selected.update(range(start - 1, end))
            continue
        if not token.isdigit():
            return None
        number = int(token)
        if number < 1 or number > count:
            return None
        selected.add(number - 1)
    return sorted(selected)


def _choose_artifacts(files: list[dict], artifact_type: str,
                      selection: str | list[int] | None = None) -> list[dict] | None:
    """Let the caller pick files, or return every file for unattended runs."""
    count = len(files)
    if isinstance(selection, (list, tuple)):
        chosen = [int(i) for i in selection if 0 <= int(i) < count]
        return [files[i] for i in chosen]

    if selection is not None:
        chosen = _parse_selection(str(selection), count)
        if chosen is None:
            print(f">>> Invalid selection '{selection}'.")
            return None
        return [files[i] for i in chosen]

    if not is_interactive():
        return files

    print(f"\n>>> Select {ARTIFACT_NAMES.get(artifact_type, 'artifact')} to download:")
    rows = []
    for index, item in enumerate(files, 1):
        folder = str(Path(item["path"]).parent)
        rows.append([f"{GREEN}{index}{NC}", Path(item["path"]).name, _human_size(item["size"]), folder])
    print_table(
        ["#", "FILE", "SIZE", "DIRECTORY"],
        rows,
        indent="  ",
        right_align=(0, 2),
        min_widths={0: 2, 1: 24, 2: 8},
    )

    while True:
        raw = read_input(
            "\n Download which file(s)? [Enter=all, e.g. 1,3 or 1-3, q=cancel]: "
        )
        chosen = _parse_selection(raw, count)
        if chosen is not None:
            return [files[i] for i in chosen]
        print(f">>> Invalid selection '{raw.strip()}'. Use 1-{count}, ranges, or 'all'.")


def _download_one(vm: dict, remote: str, dest_dir: Path) -> bool:
    """Download a single remote file, avoiding silent overwrites."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = Path(remote).name
    local = dest_dir / name
    if local.exists():
        prefix = _artifact_origin(remote).replace("/", "_")
        local = dest_dir / f"{prefix}_{name}"

    print(f">>> Downloading {remote} -> {local} ...", end="", flush=True)
    res = vm_pull(vm, [remote], str(dest_dir))
    produced = dest_dir / name
    if res.returncode != 0 or not produced.exists():
        print(" FAILED")
        message = (res.stderr or res.stdout or "").strip()
        if message:
            print(f"    {message.splitlines()[-1]}")
        return False

    if local != produced:
        try:
            produced.replace(local)
        except OSError:
            pass
    size = local.stat().st_size if local.exists() else produced.stat().st_size
    print(f" Done ({_human_size(size)}).")
    return True


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _download_single_log(vm: dict, remote: str) -> bool:
    """Download a single log file from the VM to ~/Downloads."""
    if not remote:
        return False
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    local = DOWNLOAD_DIR / f"build_rom_{stamp}.log"

    size_res = vm_exec(vm, f"stat -c %s {shlex.quote(remote)} 2>/dev/null || echo 0",
                       check=False, timeout=20)
    try:
        remote_size = int((size_res.stdout or "0").replace("\r", "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        remote_size = 0

    print(f">>> Downloading {remote} -> {local.name} ... ", end="", flush=True)
    # Pull into a private temporary directory so the raw source log never
    # remains in Downloads alongside the cleaned log.
    with tempfile.TemporaryDirectory(prefix=".build-log-", dir=DOWNLOAD_DIR) as temp_dir:
        res = vm_pull(vm, [remote], temp_dir)
        produced = Path(temp_dir) / Path(remote).name
        if res.returncode != 0 or not produced.exists():
            print("FAILED")
            message = (res.stderr or res.stdout or "").strip()
            if message:
                print(f"    {message.splitlines()[-1]}")
            return False
        try:
            raw = produced.read_text(encoding="utf-8", errors="replace")
            raw = ANSI_RE.sub("", raw).replace("\r", "\n")
            local.write_text(raw, encoding="utf-8")
        except OSError as exc:
            print("FAILED")
            print(f"    Could not save cleaned log: {exc}")
            return False
    print("Done.")

    local_size = local.stat().st_size
    print("=" * 60)
    print(" Build log downloaded successfully!")
    print(f"    Source   : {remote} ({remote_size} bytes)")
    print(f"    Saved to : {local} ({_human_size(local_size)})")

    print("    ANSI escapes and carriage returns removed")

    try:
        LOCAL_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copy2(local, LOCAL_LOGS_DIR / local.name)
    except OSError:
        pass
    print("=" * 60)
    return True


def _download_log(vm: dict, log_path: str = "") -> bool:
    if log_path:
        return _download_single_log(vm, log_path)

    available = list_available_build_logs(vm)
    if not available:
        remote = get_active_log_path(vm)
        if remote:
            available = [remote]

    if not available:
        print(">>> No build logs found on VM (/mnt/rom, /mnt/recovery, or /mnt/kernel).")
        local_logs = sorted(DOWNLOAD_DIR.glob("build_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        if local_logs:
            print(f"\n>>> Found {len(local_logs)} previously downloaded log(s) in ~/Downloads:")
            for l in local_logs[:5]:
                print(f"    * {l.name} ({_human_size(l.stat().st_size)})")
        return False

    if len(available) == 1:
        return _download_single_log(vm, available[0])

    print("=" * 60)
    print(" AVAILABLE BUILD LOGS ON VM")
    print("=" * 60)
    for idx, p in enumerate(available, 1):
        name = Path(p).name
        tag = ""
        if name == "build.log":
            tag = " [Current / Active Log]"
        elif name == "build.log.failed":
            tag = " [Last Failed Build Log]"
        elif name == "build.log.prev":
            tag = " [Previous Build Log]"
        elif "failed" in name:
            tag = " [Archived Failure Log]"
        print(f"  {GREEN}{idx}){NC} {p}{tag}")
    print()
    print("  a) Download ALL build logs above")
    print()
    print(f"   {CYAN}0){NC} Back")
    print(f"   {RED}q){NC} Quit")
    print("=" * 60)

    choice = read_input(f"Select log to download [1-{len(available)}, a, 0/q, default: 1]: ").strip().lower()
    if not choice:
        choice = "1"
    if choice == "0":
        return False
    if choice == "a":
        success = True
        for p in available:
            if not _download_single_log(vm, p):
                success = False
        return success
    if choice.isdigit() and 1 <= int(choice) <= len(available):
        return _download_single_log(vm, available[int(choice) - 1])
    return False


def auto_download_failed_log(vm: dict, mount_point: str = "/mnt/rom") -> str:
    """Check if the build failed and auto-pull the failure log to ~/Downloads."""
    try:
        st_file = f"{mount_point}/build.status"
        res = vm_exec(vm, f"cat {shlex.quote(st_file)} 2>/dev/null || true", check=False, timeout=10)
        status_text = (res.stdout or "").strip()
        # Ctrl+C and SIGTERM are recorded by the remote wrapper as nonzero
        # exits, but a user cancellation should not trigger a failure-log pull.
        if "CANCELLED" in status_text.upper() or re.search(
            r"FAILED\s*\(EXIT CODE\s+(?:130|143)\b", status_text, re.IGNORECASE
        ):
            return ""
        if "FAILED" not in status_text.upper():
            return ""

        failed_remote = f"{mount_point}/build.log.failed"
        check_res = vm_exec(vm, f"[ -s {shlex.quote(failed_remote)} ] && echo 1 || echo 0", check=False, timeout=10)
        if "1" not in (check_res.stdout or ""):
            failed_remote = f"{mount_point}/build.log"

        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        label = Path(mount_point).name
        local = DOWNLOAD_DIR / f"build_failed_{label}_{stamp}.log"

        print(f"\n>>> [AUTO-DOWNLOAD] Build failed: Downloading failure log to {local.name} ... ", end="", flush=True)
        p_res = vm_pull(vm, [failed_remote], str(DOWNLOAD_DIR))
        produced = DOWNLOAD_DIR / Path(failed_remote).name
        if p_res.returncode == 0 and produced.exists():
            if produced != local:
                try:
                    produced.replace(local)
                except OSError:
                    pass
            try:
                LOCAL_LOGS_DIR.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copy2(local, LOCAL_LOGS_DIR / local.name)
            except OSError:
                pass
            print(f"Done ({_human_size(local.stat().st_size)})")
            print(f">>> [SAVED] Failure log saved to: {local}")
            return str(local)
        else:
            print("Failed")
            return ""
    except Exception:
        return ""


def download_artifacts(vm: dict, artifact_type: str = "rom", log_path: str = "",
                       selection: str | list[int] | None = None) -> bool:
    """Download selected artifacts from the workspace output tree.

    ``selection`` may be ``None`` (prompt when interactive, otherwise all),
    ``"all"``/``"1,3"``/``"1-3"``, or a list of zero-based indexes.
    """
    artifact_type = (artifact_type or "rom").lower()
    if not is_vm_running(vm):
        print(">>> VM is offline. Power it on to download artifacts.")
        return False

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    if artifact_type == "log":
        return _download_log(vm, log_path)

    patterns = PATTERNS.get(artifact_type)
    if not patterns:
        print(f">>> Unknown artifact type '{artifact_type}'.")
        return False

    print(">>> Scanning build output folders for "
          f"{artifact_type} artifacts...")
    files = _find_artifacts(
        vm,
        patterns,
        include_kernel_out=(artifact_type == "kernel"),
    )
    if artifact_type == "rom":
        # Recovery packages can share the same product directory; never treat
        # them as ROM zips.
        files = [
            item for item in files
            if not RECOVERY_HINTS.search(Path(item["path"]).name)
        ]
    if not files:
        print(">>> No "
              f"{artifact_type} artifacts found in build output folders "
              "on /mnt/rom, /mnt/recovery, or /mnt/kernel.")
        return False

    chosen = _choose_artifacts(files, artifact_type, selection)
    if chosen is None:
        return False
    if not chosen:
        print(">>> Download cancelled.")
        return False

    print(f"\n>>> Downloading {len(chosen)} of {len(files)} {artifact_type} "
          f"artifact(s) to {DOWNLOAD_DIR}...")
    ok = 0
    for item in chosen:
        if _download_one(vm, item["path"], DOWNLOAD_DIR):
            ok += 1

    print()
    print(f">>> Downloaded {ok}/{len(chosen)} selected file(s) to {DOWNLOAD_DIR}")
    return ok == len(chosen)

"""Upload Links History Sync & Persistent Local Storage."""

from __future__ import annotations

import re
import shlex
import tempfile
from pathlib import Path

from cli.infra.ssh import is_vm_running, vm_exec
from shared.config import get_build_defaults

LOCAL_LINKS_FILE = Path.home() / ".gcp_upload_links.log"
BUILD_MOUNTS = tuple(
    get_build_defaults(target)["disk_mount"].rstrip("/")
    for target in ("rom", "recovery", "kernel", "linux", "port_rom")
)


def dedupe_links(raw_lines: list[str]) -> list[str]:
    """Keep the newest entry per URL and return entries newest-first."""
    by_url: dict[str, str] = {}
    url_order: list[str] = []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        url_m = re.search(r"(https?://\S+)", line)
        key = url_m.group(1) if url_m else line
        if key in by_url:
            url_order.remove(key)
        by_url[key] = line
        url_order.append(key)
    return [by_url[k] for k in reversed(url_order)]


def _metadata_links(vm: dict) -> list[str]:
    try:
        from cli.infra.monitor import read_metadata_state
        raw = read_metadata_state(vm).get("upload-links", "")
        return [l.strip() for l in raw.splitlines() if l.strip()] if raw else []
    except Exception:
        return []


def _write_metadata_links(vm: dict, deduped_oldest_first: list[str]) -> None:
    try:
        from cli.infra.gcloud import run_gcloud
        val = "\n".join(deduped_oldest_first[-100:]) + ("\n" if deduped_oldest_first else "")
        tmp_path: Path | None = None
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", prefix="gcp_links_", delete=False, encoding="utf-8") as fh:
            fh.write(val)
            tmp_path = Path(fh.name)
        try:
            args = [
                "compute", "instances", "add-metadata", vm["instance"],
                f"--zone={vm['zone']}", f"--metadata-from-file=upload-links={tmp_path}",
            ]
            if vm.get("project"):
                args.append(f"--project={vm['project']}")
            run_gcloud(args, check=False, timeout=15)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    except Exception:
        pass


def _write_local_links(lines_newest_first: list[str]) -> None:
    try:
        LOCAL_LINKS_FILE.write_text("\n".join(lines_newest_first) + "\n", encoding="utf-8")
    except OSError:
        pass


def sync_links_from_vm(vm: dict) -> list[str]:
    """Pull upload links from VM, GCP metadata, and local cache, deduplicating newest-first."""
    existing: list[str] = []
    if LOCAL_LINKS_FILE.is_file():
        try:
            existing = [l.strip() for l in LOCAL_LINKS_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
        except OSError:
            pass

    vm_lines: list[str] = []
    if is_vm_running(vm):
        link_paths = " ".join(shlex.quote(f"{mount}/.upload_links.log") for mount in BUILD_MOUNTS)
        cmd = (
            f"for f in ~/.upload_links.log {link_paths} /tmp/.upload_links.log; do "
            "  [ -s \"$f\" ] && cat \"$f\"; "
            "done 2>/dev/null"
        )
        res = vm_exec(vm, cmd, check=False, timeout=15)
        if res.stdout:
            vm_lines = [l.strip() for l in res.stdout.replace("\r", "").splitlines() if l.strip()]

    meta_lines = _metadata_links(vm)
    raw_combined = list(reversed(existing)) + meta_lines + vm_lines
    deduped_newest_first = dedupe_links(raw_combined)
    deduped_oldest_first = list(reversed(deduped_newest_first))

    if deduped_newest_first:
        _write_local_links(deduped_newest_first)

    if is_vm_running(vm) and vm_lines and len(deduped_oldest_first) != len(vm_lines):
        payload = "\n".join(deduped_oldest_first) + "\n"
        import base64
        b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        mount_dirs = " ".join(shlex.quote(mount) for mount in BUILD_MOUNTS)
        update_cmd = (
            f"printf '%s' '{b64}' | base64 -d > ~/.upload_links.log; "
            f"for d in {mount_dirs} /tmp; do "
            "  [ -d \"$d\" ] && [ -w \"$d\" ] && cp -f ~/.upload_links.log \"$d/.upload_links.log\" 2>/dev/null || true; "
            "done"
        )
        vm_exec(vm, update_cmd, check=False, timeout=15)

    if meta_lines and len(deduped_oldest_first) != len(meta_lines):
        _write_metadata_links(vm, deduped_oldest_first)

    return deduped_newest_first

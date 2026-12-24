"""Upload Links History Sync & Persistent Local Storage."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from cli.infra.ssh import is_vm_running, vm_exec
from shared.config import get_build_defaults

LOCAL_LINKS_FILE = Path.home() / ".gcp_upload_links.log"
BUILD_RESULT_FILE = "/tmp/gcp-build-result.json"
BUILD_MOUNTS = tuple(
    get_build_defaults(target)["disk_mount"].rstrip("/")
    for target in ("rom", "recovery", "kernel", "linux", "port_rom")
)
_LINK_TIMESTAMP = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?: (AM|PM))?(?: ([^\]]+))?\]")
_LINK_ENTRY = re.compile(r"^\[[^\]]+\] \[([^\]]*)\] \[([^\]]+)\] (.*?) -> (https?://\S+)$")
_LEGACY_OFFSETS = {
    None: "+0000", "UTC": "+0000", "GMT": "+0000", "BST": "+0100", "IST": "+0530",
    "EST": "-0500", "EDT": "-0400", "PST": "-0800", "PDT": "-0700",
    "CET": "+0100", "CEST": "+0200", "SGT": "+0800", "JST": "+0900",
}
_CACHE_LOCK = Lock()


class UploadLink(NamedTuple):
    timestamp: datetime
    target: str
    provider: str
    artifact: str
    url: str


def parse_upload_link(line: str) -> UploadLink | None:
    match = _LINK_ENTRY.fullmatch(line)
    if match and (timestamp := _link_time(line)) is not None:
        return UploadLink(timestamp, *match.groups())
    return None


def dedupe_links(raw_lines: list[str]) -> list[str]:
    """Keep the newest entry per URL and return entries newest-first."""
    by_url: dict[str, tuple[datetime, int, str]] = {}
    for index, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue
        url_m = re.search(r"(https?://\S+)", line)
        key = url_m.group(1) if url_m else line
        entry = (_link_time(line) or datetime.min.replace(tzinfo=timezone.utc), index, line)
        if key not in by_url or entry > by_url[key]:
            by_url[key] = entry
    return [line for _, _, line in sorted(by_url.values(), reverse=True)]


def _link_time(line: str) -> datetime | None:
    match = _LINK_TIMESTAMP.match(line)
    if not match:
        return None
    stamp, meridiem, zone = match.groups()
    fmt = "%Y-%m-%d %H:%M:%S"
    if meridiem:
        stamp = f"{stamp} {meridiem}"
        fmt = "%Y-%m-%d %I:%M:%S %p"
    zone = _LEGACY_OFFSETS.get(zone, zone)
    try:
        return datetime.strptime(f"{stamp} {zone}", f"{fmt} %z").astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _metadata_state(vm: dict) -> dict:
    try:
        from cli.infra.monitor import read_metadata_state

        return read_metadata_state(vm)
    except Exception:
        return {}


def _parse_build_result(raw: str, run_id: str | None = None) -> dict | None:
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(result, dict) or not isinstance(result.get("links"), list):
        return None
    if run_id is not None and result.get("run_id") != run_id:
        return None
    result["links"] = [
        line for line in result["links"]
        if isinstance(line, str) and line.isprintable() and re.search(r" -> https?://\S+$", line)
    ]
    return result


def read_build_result(vm: dict, run_id: str, *, cloud: bool = False) -> dict | None:
    """Read the result for one build, from SSH while online or metadata after power-off."""
    if cloud:
        return _parse_build_result(_metadata_state(vm).get("last-build-result", ""), run_id)
    try:
        per_run = f"/tmp/gcp-build-result-{run_id}.json" if run_id else BUILD_RESULT_FILE
        res = vm_exec(
            vm,
            f"if [ -f {shlex.quote(per_run)} ]; then cat {shlex.quote(per_run)}; else cat {BUILD_RESULT_FILE} 2>/dev/null; fi",
            check=False,
            timeout=3,
        )
        return _parse_build_result(res.stdout, run_id) if res.returncode == 0 else None
    except OSError:
        return None


def publish_upload_links(vm: dict, links: list[str]) -> bool:
    """Use the launcher's Google Cloud account if the VM could not publish its uploads."""
    from cli.infra.gcloud import get_default_project, run_gcloud
    from scripts.uploader.metadata import _update_gcp_metadata_links

    try:
        project = vm.get("project") or get_default_project()
        if not project:
            return False
        res = run_gcloud(["auth", "print-access-token"], check=False, timeout=10)
        if res.returncode != 0 or not (token := res.stdout.strip()):
            return False
        inst_url = f"https://compute.googleapis.com/compute/v1/projects/{project}/zones/{vm['zone']}/instances/{vm['instance']}"
        return _update_gcp_metadata_links(links, api_access=(inst_url, token))
    except (OSError, subprocess.SubprocessError):
        return False


def cache_upload_links(new_links: list[str]) -> list[str]:
    with _CACHE_LOCK:
        existing: list[str] = []
        try:
            existing = LOCAL_LINKS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            pass
        links = dedupe_links(list(reversed(existing)) + new_links)
        if links and links != existing:
            try:
                with tempfile.NamedTemporaryFile(dir=LOCAL_LINKS_FILE.parent, mode="w", encoding="utf-8", delete=False) as fh:
                    tmp = Path(fh.name)
                    fh.write("\n".join(links) + "\n")
                try:
                    tmp.replace(LOCAL_LINKS_FILE)
                finally:
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return links


def sync_links_from_vm(vm: dict) -> list[str]:
    """Pull history into the local cache without rewriting the VM's upload records."""
    metadata = _metadata_state(vm)
    links = metadata.get("upload-links", "").splitlines()
    if result := _parse_build_result(metadata.get("last-build-result", "")):
        links.extend(result["links"])
    status = metadata.get("instance-status")
    running = status == "RUNNING" if status else is_vm_running(vm)
    if running:
        link_paths = " ".join(shlex.quote(f"{mount}/.upload_links.log") for mount in BUILD_MOUNTS)
        cmd = (
            f"for f in ~/.upload_links.log {link_paths} /tmp/.upload_links.log; do "
            "  [ -s \"$f\" ] && cat \"$f\"; "
            "done 2>/dev/null"
        )
        try:
            res = vm_exec(vm, cmd, check=False, timeout=15)
            links.extend((res.stdout or "").splitlines())
        except OSError:
            pass
    return cache_upload_links(links)

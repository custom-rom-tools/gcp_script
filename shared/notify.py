#!/usr/bin/env python3
"""Telegram Bot & Discord Webhook notifications for build stages, batch targets, resources, and results."""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from shared.config import find_repo_root, get_build_defaults, get_display_name, load_config, load_env_files
from shared.log_clean import clean_log_file, clean_log_text, strip_ansi

TELEGRAM_MAX_LEN = 4096
DISCORD_DESC_MAX_LEN = 3900
HTTP_TIMEOUT_SECS = 15
LOG_FILE_MAX_BYTES = 48 * 1024 * 1024  # Telegram Bot API document limit is 50 MB
DISCORD_FILE_MAX_BYTES = 8 * 1024 * 1024  # Discord webhook attachment limit

# Conservative send-pacing limits matching Telegram (~1/s private, 20/min group/channel)
# and Discord webhook (5 req / 2s, ~30/min) ceilings to prevent HTTP 429 bans.
TELEGRAM_PRIVATE_MIN_GAP_SECS = 1.1
TELEGRAM_GROUP_MIN_GAP_SECS = 3.2
TELEGRAM_PROGRESS_MIN_GAP_PRIVATE_SECS = 4.5
TELEGRAM_PROGRESS_MIN_GAP_GROUP_SECS = 6.0
TELEGRAM_SUBPHASE_MIN_GAP_SECS = 3.5
DISCORD_WEBHOOK_MIN_GAP_SECS = 2.2
RATE_LIMIT_MAX_SLEEP_SECS = 35.0
RATE_LIMIT_MAX_RETRIES = 2

_RATE_LOCK = threading.Lock()
_NEXT_ALLOWED_AT: dict[str, float] = {}

_LINK_PREFIX_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}[^\]]+\]\s*")
_NINJA_PROGRESS_RE = re.compile(r"^\[\s*(\d+)%\s+(\d+)/(\d+)[^\]]*\]\s*(.*)$")
_REPO_SYNC_PCT_RE = re.compile(r"(Fetching|Checking out|Syncing)(?:\s+(?:projects|files))?:\s*(\d+)%\s*\((\d+)/(\d+)\)", re.IGNORECASE)
_GIT_PROGRESS_RE = re.compile(r"(Receiving objects|Resolving deltas|Compressing objects):\s*(\d+)%\s*\((\d+)/(\d+)\)", re.IGNORECASE)
_STAGE_KEY_RE = re.compile(r">>>\s*\[STAGE:([a-z0-9_-]+)\]\s*(.*)$", re.IGNORECASE)
_CLEAN_PROGRESS_RE = re.compile(r">>>\s*\[CLEAN\]\s*Checked\s+(\d+)/(\d+)\s+repositories", re.IGNORECASE)
_PATCH_PROGRESS_RE = re.compile(
    r">>>\s*\[PATCH\]\s*(?:Applied(?:\s+\(3-way\))?|Already applied|Skipped|Reverted|Already reverted|Failed|Applying)\s+\(?(\d+)/(\d+)\)?",
    re.IGNORECASE,
)
_KERNEL_CFG_RE = re.compile(r"^>>>\s*Configuring\s+(.+)$", re.IGNORECASE)
_KERNEL_COMPILE_RE = re.compile(r"^>>>\s*Compiling\s+kernel\b", re.IGNORECASE)
_AK3_PKG_RE = re.compile(r"^>>>\s*\[PACKAGE\]\s*(.+)$", re.IGNORECASE)
_LINUX_PKG_RE = re.compile(r"^>>>\s*Packaging\s+\d+\s+Linux\s+OS\s+image", re.IGNORECASE)
_ROOTFS_RPM_BUILD_RE = re.compile(r"^\*\s*Building\s+rpm/([^\s]+)", re.IGNORECASE)
_ROOTFS_RPM_DONE_RE = re.compile(r"^\*\s*Building\s+of\s+([^\s]+)\s+finished\s+successfully", re.IGNORECASE)
_ROOTFS_MIC_INSTALL_RE = re.compile(
    r"(?:\bInstalling:\s+(\S+).*?\[\s*(\d+)\s*/\s*(\d+)\s*\]|\(\s*(\d+)\s*/\s*(\d+)\s*\)\s+Installing:\s+(\S+))",
    re.IGNORECASE,
)
_ROOTFS_MIC_RETRIEVE_RE = re.compile(
    r"(?:\bRetrieving(?:\s+package)?\s+:?\s*\S+.*?\[\s*(\d+)\s*/\s*(\d+)\s*\]|\(\s*(\d+)\s*/\s*(\d+)\s*\)\s+Retrieving:\s+\S+)",
    re.IGNORECASE,
)
_ROOTFS_CURL_PCT_RE = re.compile(
    r"^\s*(\d{1,3})\s+(\d+(?:\.\d+)?[kMGTP]?)\s+\d{1,3}\s+\d+(?:\.\d+)?[kMGTP]?\s+\d+\s+\d+\s+[\d.]+[kMGTP]?\s+[\d.]+[kMGTP]?\s+(?:--:--:--|\d+:\d+:\d+)\s+(?:--:--:--|\d+:\d+:\d+)\s+(?:--:--:--|\d+:\d+:\d+)\s+[\d.]+[kMGTP]?\s*$"
)
_ROOTFS_MIC_REFRESH_RE = re.compile(r"\bRefreshing\s+repository:\s*(\S+)", re.IGNORECASE)
_ROOTFS_MIC_PACK_RE = re.compile(r"\bPack\s+rootfs\s+to\b", re.IGNORECASE)
_ROOTFS_MIC_SCRIPTS_RE = re.compile(r"\bRunning\s+pack\s+scripts\b", re.IGNORECASE)
_ROOTFS_UT_CMD_RE = re.compile(
    r"^>>>\s*(Downloading\s+.+|Installing\s+Sailfish\s+Platform\s+SDK\b.*|Building\s+bootable\s+Halium\s+boot\.img|Building\s+bootable\s+Ubuntu\s+Touch\s+rootfs\b.*)",
    re.IGNORECASE,
)
_SOONG_FINAL_BUILD_MARKER = ">>> [SOONG_FINAL_BUILD]"
_STARTING_NINJA_RE = re.compile(r"^starting ninja(?:\.\.\.)?$", re.IGNORECASE)
_BUILD_DONE_RE = re.compile(r"^#### build completed successfully\b", re.IGNORECASE)
_PASS_BANNER_RE = re.compile(r"^>>>\s*(Pass\s+\d+/\d+):")

_MOUNT_CANDIDATES = tuple(
    get_build_defaults(target)["disk_mount"]
    for target in ("rom", "port_rom", "recovery", "kernel", "linux")
)
_IGNORED_FS_TYPES = frozenset({"proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "squashfs", "overlay", "debugfs", "tracefs", "securityfs", "pstore", "efivarfs", "fusectl", "configfs", "hugetlbfs", "mqueue", "binfmt_misc", "autofs"})

_BUILD_STAGE_PIPELINES = {
    "rom": (
        ("init", "Init Manifest"),
        ("clean", "Clean Sources"),
        ("sync", "Sync Sources"),
        ("patch", "Apply Patches"),
        ("config", "Configure Soong"),
        ("compile", "Compile ROM"),
        ("package", "Package OTA"),
        ("upload", "Upload Release"),
    ),
    "port_rom": (
        ("donor", "Fetch & Unpack Donor"),
        ("base", "Prepare Base ROM"),
        ("patch", "Patch & Repack OEM"),
        ("package", "Build Recovery ZIP"),
        ("upload", "Upload Release"),
    ),
    "recovery": (
        ("init", "Init Manifest"),
        ("clean", "Clean Sources"),
        ("sync", "Sync Sources"),
        ("patch", "Apply Patches"),
        ("config", "Configure Soong"),
        ("compile", "Compile Recovery"),
        ("upload", "Upload Release"),
    ),
    "kernel": (
        ("init", "Init Manifest"),
        ("clean", "Clean Sources"),
        ("sync", "Sync Sources"),
        ("patch", "Apply Patches"),
        ("compile", "Compile Kernel"),
        ("package", "Package AnyKernel3"),
        ("upload", "Upload Release"),
    ),
    "linux": (
        ("init", "Init Manifest"),
        ("clean", "Clean Sources"),
        ("sync", "Sync Sources"),
        ("patch", "Apply Patches"),
        ("config", "Configure Soong"),
        ("compile", "Compile Android Base"),
        ("rootfs", "Build OS & Rootfs"),
        ("package", "Package Archive"),
        ("upload", "Upload Release"),
    ),
    "upload": (
        ("upload", "Upload Release"),
    ),
}

_BUILD_MOUNTS = tuple(
    get_build_defaults(target)["disk_mount"].rstrip("/")
    for target in ("rom", "recovery", "kernel", "linux", "port_rom")
)
_LOG_CANDIDATES = (
    *(f"{mount}/build.log.failed" for mount in _BUILD_MOUNTS),
    *(f"{mount}/build.log" for mount in _BUILD_MOUNTS),
    "/tmp/build.log",
)

_ACTIVE_LOG_CANDIDATES = (
    *(f"{mount}/build.log" for mount in _BUILD_MOUNTS),
    "/tmp/build.log",
)

_STAGE_EVENT_LOCK = threading.Lock()
_STAGE_EVENTS: list[tuple[float, str, str]] = []
_STAGE_WAKE_EVENT = threading.Event()
_UPLOAD_PROGRESS_LOCK = threading.Lock()
_UPLOAD_PROGRESS_MEM: dict[str, dict] = {}
_DEFAULT_UPLOAD_PROGRESS_PATH = Path("/tmp/.gcp_upload_progress.json")
_UPLOAD_FAILURE_LOCK = threading.Lock()
_UPLOAD_FAILURES_MEM: list[dict] = []
_DEFAULT_UPLOAD_FAILURES_PATH = Path("/tmp/.gcp_upload_failures.json")

_TELEMETRY_LOCK = threading.Lock()
_PREV_CPU_SAMPLE: tuple[int, int] | None = None
_PREV_NET_SAMPLE: tuple[float, int, int] | None = None
_TG_PROGRESS_STATE_LOCK = threading.Lock()
_DEFAULT_TG_PROGRESS_STATE_PATH = Path("/tmp/.gcp_notify_progress.json")
_BATCH_QUEUE_STATE_LOCK = threading.Lock()
_DEFAULT_BATCH_QUEUE_STATE_PATH = Path("/tmp/.gcp_notify_batch_queue.json")
_DEFAULT_CANCEL_NOTIFY_MARKER_PATH = Path("/tmp/.gcp_cancel_notified")


def _tg_progress_state_path() -> Path:
    raw = os.environ.get("GCP_NOTIFY_PROGRESS_FILE", "").strip()
    return Path(raw) if raw else _DEFAULT_TG_PROGRESS_STATE_PATH


def _batch_queue_state_path() -> Path:
    raw = os.environ.get("GCP_NOTIFY_BATCH_QUEUE_FILE", "").strip()
    return Path(raw) if raw else _DEFAULT_BATCH_QUEUE_STATE_PATH


def clear_batch_queue_state() -> None:
    """Forget the active bulk-build queue message state."""
    with _BATCH_QUEUE_STATE_LOCK:
        try:
            _batch_queue_state_path().unlink(missing_ok=True)
        except OSError:
            pass


def _save_batch_queue_state(state: dict) -> None:
    path = _batch_queue_state_path()
    with _BATCH_QUEUE_STATE_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def load_batch_queue_state() -> dict:
    """Load persisted bulk-build queue state for live Telegram editing."""
    path = _batch_queue_state_path()
    with _BATCH_QUEUE_STATE_LOCK:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return {}
    return data


def _cancel_notify_marker_path() -> Path:
    raw = os.environ.get("GCP_CANCEL_NOTIFY_MARKER", "").strip()
    return Path(raw) if raw else _DEFAULT_CANCEL_NOTIFY_MARKER_PATH


def clear_cancel_notify_marker() -> None:
    """Forget the previous target's cancellation notification marker."""
    try:
        _cancel_notify_marker_path().unlink(missing_ok=True)
    except OSError:
        pass


def mark_cancel_notified() -> None:
    """Record that a cancellation notification was delivered (prevents duplicate fallback sends)."""
    try:
        path = _cancel_notify_marker_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def cancel_notify_marked() -> bool:
    try:
        return _cancel_notify_marker_path().is_file()
    except OSError:
        return False


def clear_tg_progress_state() -> None:
    """Forget the active Telegram progress card (called on new target start/final result)."""
    with _TG_PROGRESS_STATE_LOCK:
        try:
            _tg_progress_state_path().unlink(missing_ok=True)
        except OSError:
            pass


def _valid_tracked_tg(tracked_tg: dict | None) -> dict[str, int]:
    return {
        str(k): int(v)
        for k, v in (tracked_tg or {}).items()
        if not str(k).startswith("_") and isinstance(v, int) and not isinstance(v, bool)
    }


def _resolve_final_tg(
    target_desc: str,
    tracked_tg: dict[str, int] | None,
    *,
    placeholder_target_desc: str = "",
) -> tuple[str, dict[str, int]]:
    """Merge live progress card IDs from disk so final edits never miss the tracked message."""
    explicit = _valid_tracked_tg(tracked_tg)
    state = load_tg_progress_state()
    saved_tracked = state.get("tracked") if isinstance(state.get("tracked"), dict) else {}
    merged = dict(_valid_tracked_tg(saved_tracked))
    merged.update(explicit)
    saved_desc = str(state.get("target_desc") or "")
    desc = target_desc or ""
    if saved_desc and (not desc or desc == placeholder_target_desc or not explicit):
        desc = saved_desc
    return desc, merged


def save_tg_progress_state(target_desc: str, tracked_tg: dict | None) -> None:
    """Persist the live Telegram card IDs so cancellation can edit the card from any process."""
    tracked = _valid_tracked_tg(tracked_tg)
    if not tracked:
        return
    path = _tg_progress_state_path()
    payload = {
        "target_desc": target_desc or "",
        "tracked": tracked,
        "updated_at": time.time(),
    }
    with _TG_PROGRESS_STATE_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def load_tg_progress_state() -> dict:
    """Load persisted live Telegram card state for the currently active target."""
    path = _tg_progress_state_path()
    with _TG_PROGRESS_STATE_LOCK:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    tracked = _valid_tracked_tg(data.get("tracked") if isinstance(data.get("tracked"), dict) else {})
    if not tracked:
        return {}
    return {
        "target_desc": str(data.get("target_desc") or ""),
        "tracked": tracked,
    }


def record_stage_event(stage_key: str, label: str = "") -> None:
    """Record a monotonic timestamp for a build stage transition and wake progress reporter immediately."""
    key = (stage_key or "").strip().lower()
    if not key:
        return
    with _STAGE_EVENT_LOCK:
        _STAGE_EVENTS.append((time.monotonic(), key, (label or "").strip()))
    _STAGE_WAKE_EVENT.set()


def clear_stage_events() -> None:
    """Clear recorded in-process stage transition events before a build target starts."""
    with _STAGE_EVENT_LOCK:
        _STAGE_EVENTS.clear()
    _STAGE_WAKE_EVENT.clear()


def _pop_stage_events(cursor: int) -> tuple[list[tuple[float, str, str]], int]:
    with _STAGE_EVENT_LOCK:
        return list(_STAGE_EVENTS[cursor:]), len(_STAGE_EVENTS)


def _upload_progress_file() -> Path:
    raw = os.environ.get("GCP_UPLOAD_PROGRESS_FILE", "").strip()
    return Path(raw) if raw else _DEFAULT_UPLOAD_PROGRESS_PATH


def clear_upload_progress() -> None:
    """Clear per-provider upload byte/file progress state."""
    with _UPLOAD_PROGRESS_LOCK:
        _UPLOAD_PROGRESS_MEM.clear()
        path = _upload_progress_file()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    _STAGE_WAKE_EVENT.set()


def record_upload_progress(
    provider: str,
    *,
    done_bytes: int,
    total_bytes: int,
    done_files: int,
    total_files: int,
    status: str = "uploading",
) -> None:
    """Update live upload progress for a provider and sync it for parent BuildProgressReporter."""
    entry = {
        "provider": provider,
        "done_bytes": max(0, int(done_bytes)),
        "total_bytes": max(0, int(total_bytes)),
        "done_files": max(0, int(done_files)),
        "total_files": max(0, int(total_files)),
        "status": status,
    }
    path = _upload_progress_file()
    with _UPLOAD_PROGRESS_LOCK:
        if not _UPLOAD_PROGRESS_MEM and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    _UPLOAD_PROGRESS_MEM.update(loaded)
            except Exception:
                pass
        _UPLOAD_PROGRESS_MEM[provider] = entry
        payload = json.dumps(_UPLOAD_PROGRESS_MEM)
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass
    _STAGE_WAKE_EVENT.set()


def read_upload_progress() -> list[dict]:
    """Return ordered provider upload progress snapshots."""
    path = _upload_progress_file()
    with _UPLOAD_PROGRESS_LOCK:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return [dict(v) for v in loaded.values() if isinstance(v, dict)]
            except Exception:
                pass
        return [dict(v) for v in _UPLOAD_PROGRESS_MEM.values() if isinstance(v, dict)]


def _upload_failures_file() -> Path:
    raw = os.environ.get("GCP_BUILD_UPLOAD_FAILURES", "").strip()
    return Path(raw) if raw else _DEFAULT_UPLOAD_FAILURES_PATH


def clear_upload_failures() -> None:
    """Clear recorded upload provider failures for the current build/re-upload target."""
    with _UPLOAD_FAILURE_LOCK:
        _UPLOAD_FAILURES_MEM.clear()
        path = _upload_failures_file()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def record_upload_failure(provider: str, reason: str, target: str = "") -> None:
    """Persist an upload provider failure and reason so final Telegram/Discord cards report it."""
    prov = (provider or "Upload").strip()
    msg = (reason or "Upload failed").strip()
    tgt = (target or "").strip("/")
    entry = {"provider": prov, "reason": msg, "target": tgt}
    path = _upload_failures_file()
    with _UPLOAD_FAILURE_LOCK:
        if not _UPLOAD_FAILURES_MEM and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    _UPLOAD_FAILURES_MEM.extend(item for item in loaded if isinstance(item, dict))
            except Exception:
                pass
        replaced = False
        for idx, existing in enumerate(_UPLOAD_FAILURES_MEM):
            if existing.get("provider") == prov and existing.get("target", "") == tgt:
                _UPLOAD_FAILURES_MEM[idx] = entry
                replaced = True
                break
        if not replaced:
            _UPLOAD_FAILURES_MEM.append(entry)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(_UPLOAD_FAILURES_MEM), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def read_upload_failures() -> list[dict]:
    """Return recorded upload provider failures for the active build/re-upload target."""
    path = _upload_failures_file()
    with _UPLOAD_FAILURE_LOCK:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    return [dict(item) for item in loaded if isinstance(item, dict)]
            except Exception:
                pass
        return [dict(item) for item in _UPLOAD_FAILURES_MEM if isinstance(item, dict)]


def _load_runtime_env() -> None:
    repo_root = find_repo_root()
    candidates = [
        Path.home() / ".build_env",
        repo_root / ".env",
        Path.cwd() / ".env",
    ]
    if os.geteuid() == 0:
        candidates.extend(sorted(Path("/home").glob("*/.build_env")))
    load_env_files(tuple(candidates))


def _telegram_chat_ids() -> list[str]:
    raw = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return [cid.strip() for cid in raw.split(",") if cid.strip()] if raw else []


def _has_telegram() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and _telegram_chat_ids())


def _has_discord() -> bool:
    return bool(os.environ.get("DISCORD_WEBHOOK_URL", "").strip())


def _format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_timestamp() -> str:
    """Return full local date and 12-hour time with timezone (`DD-MM-YYYY HH:MM:SS AM/PM TZ`)."""
    return time.strftime("%d-%m-%Y %I:%M:%S %p %Z")


def _format_pct(pct: float | int, *, decimals: int | None = None) -> str:
    """Format percentage as integer (`45%`) or fixed decimal (`4.6%`) cleanly."""
    pct_f = max(0.0, min(100.0, float(pct)))
    if decimals is not None:
        return f"{pct_f:.{decimals}f}%"
    if isinstance(pct, float) and not pct.is_integer():
        return f"{pct_f:.1f}%"
    return f"{int(round(pct_f))}%"


def _progress_bar(pct: float | int, width: int = 12, *, decimals: int | None = None) -> str:
    """Render a smooth 8-substep fractional Unicode progress bar."""
    pct_f = max(0.0, min(100.0, float(pct)))
    partials = " ▏▎▍▌▋▊▉█"
    exact = (pct_f / 100.0) * width
    full = int(exact)
    rem_idx = round((exact - full) * 8)
    if rem_idx >= 8:
        full += 1
        rem_idx = 0
    bar = "█" * min(width, full)
    if len(bar) < width:
        if rem_idx > 0:
            bar += partials[rem_idx]
        bar += "░" * (width - len(bar))
    return f"[{bar}] {_format_pct(pct_f, decimals=decimals)}"


def _render_progress_lines(
    *,
    stage_key: str = "",
    subphase: str = "",
    pct: float | int | None = None,
    tasks: str = "",
    upload_rows: list[dict] | None = None,
) -> list[str]:
    """Render detailed progress line(s) for active stage (`📈 ...`)."""
    if stage_key == "upload" and upload_rows:
        lines: list[str] = []
        for row in upload_rows:
            prov = str(row.get("provider") or "Upload")
            done_b = int(row.get("done_bytes") or 0)
            tot_b = int(row.get("total_bytes") or 0)
            done_f = int(row.get("done_files") or 0)
            tot_f = int(row.get("total_files") or 0)
            status = str(row.get("status") or "")
            if tot_b > 0:
                u_pct = min(100.0, (done_b / tot_b) * 100.0)
            else:
                u_pct = 100.0 if (tot_f > 0 and done_f >= tot_f) else 0.0
            done_mb = done_b / (1024 * 1024)
            tot_mb = tot_b / (1024 * 1024)
            fail_note = " (failed)" if status == "failed" and done_f < tot_f else ""
            lines.append(
                f"{prov}: {_progress_bar(u_pct, decimals=1)} "
                f"({done_mb:.2f} MB/{tot_mb:.2f} MB) ({done_f}/{tot_f}){fail_note}"
            )
        return lines

    if pct is not None:
        prefix = f"{subphase}: " if subphase else ""
        task_suffix = f" ({tasks})" if tasks else ""
        return [f"{prefix}{_progress_bar(pct)}{task_suffix}"]

    if subphase:
        task_suffix = f" ({tasks})" if tasks else ""
        return [f"{subphase}{task_suffix}"]
    if tasks:
        return [tasks]
    return []


def _stage_pipeline_for(build_type: str, target_desc: str = "") -> tuple[tuple[str, str], ...]:
    pipeline = _BUILD_STAGE_PIPELINES.get(build_type, _BUILD_STAGE_PIPELINES["rom"])
    if build_type == "rom" and "--kernel-only" in (target_desc or ""):
        return tuple((k, lbl) for k, lbl in pipeline if k != "package")
    return pipeline


def _parse_target_details(target_desc: str) -> dict[str, str]:
    """Parse CLI-style target flags (`--rom <key> --ver <ver> --dev <dev>`) into display fields."""
    raw = (target_desc or "").strip()
    info = {"target": raw, "device": "", "version": "", "build_type": "rom", "flavor": "", "kernel_only": ""}
    tokens = raw.split()
    for i, tok in enumerate(tokens):
        val = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in ("--rom", "--recovery", "--kernel", "--linux", "--port-rom") and val:
            btype = "port_rom" if tok == "--port-rom" else tok.lstrip("-")
            info["build_type"] = btype
            if val.lower() == "all":
                info["target"] = "ALL"
            elif "," in val:
                info["target"] = ", ".join(get_display_name(btype, p.strip(), default=p.strip().upper()) for p in val.split(",") if p.strip())
            else:
                info["target"] = get_display_name(btype, val, default=val.upper())
        elif tok == "--reupload" and val:
            info["build_type"] = "upload"
            info["target"] = Path(val).name
        elif tok == "upload" and i == 0 and val:
            info["build_type"] = "upload"
            info["target"] = val
        elif tok in ("--ver", "--version") and val:
            info["version"] = val
        elif tok in ("--dev", "--device") and val:
            info["device"] = ", ".join(p.strip() for p in val.split(",") if p.strip()) if "," in val else val
        elif tok == "--kernel-flavor" and val:
            info["flavor"] = val
        elif tok == "--kernel-only":
            info["kernel_only"] = "1"
    return info


def _classify_soong_phase(line_low: str) -> str | None:
    """Identify Soong/Kati internal configure phase from a log line, or None if actual compile target."""
    if "installclean" in line_low:
        return "Installclean"
    if any(k in line_low for k in ("analyzing android.bp", "soong_build", "generating ninja file")):
        return "Soong Analysis"
    if any(k in line_low for k in ("/go/soong-", "out/soong/.bootstrap", "bootstrap blueprint", "bpglob", "microfactory", "minibp")):
        return "Bootstrap"
    if any(k in line_low for k in ("packaging system", "packaging rules", "writing packaging", "distdir.mk")):
        return "Packaging Rules"
    if any(k in line_low for k in ("running kati", "including ", "legacy make", "ckati", "initializing build system", "installs-", ".mk:", "overriding commands for target")):
        return "Kati Makefiles"
    if "/out/soong/" in line_low or "out/soong/" in line_low or ".mk" in line_low:
        return "Soong Setup"
    return None


def _default_stage_subphase(stage_key: str, label: str = "", *, build_type: str = "") -> str:
    """Return initial human-readable subphase label when entering a build stage."""
    low = (label or "").lower()
    if stage_key == "config":
        return "Installclean" if "installclean" in low else "Bootstrap"
    if stage_key == "package":
        if "anykernel" in low:
            return "AnyKernel3 ZIP"
        if "recovery zip" in low:
            return "Recovery ZIP"
        if "linux archive" in low:
            return "Archive ZIP"
        return ""
    if stage_key == "patch" and (build_type == "port_rom" or "repack oem" in low):
        return "Repacking OEM"
    defaults = {
        "init": "Initializing",
        "clean": "Scanning",
        "patch": "Checking",
        "donor": "Fetching Donor",
        "compile": "Compiling",
        "rootfs": "Building OS & Rootfs",
        "wait": (label or "Waiting for build slot").strip(),
    }
    return defaults.get(stage_key, "")


def _format_kernel_cfg_subphase(raw_cfg: str) -> str:
    name = Path(raw_cfg.strip()).name
    return f"Defconfig ({name})" if name else "Defconfig"


def _format_package_subphase(raw_pkg: str) -> str:
    text = raw_pkg.strip()
    if "anykernel" in text.lower():
        return "AnyKernel3 ZIP"
    return text


def _render_stage_pipeline(
    build_type: str,
    stage_key: str,
    *,
    target_desc: str = "",
    pct: float | int | None = None,
    stage_durations: dict[str, float] | None = None,
    preset_stages: dict[str, str] | None = None,
    failed: bool = False,
    succeeded: bool = False,
) -> list[str]:
    """Render build stages with `[✓]` / `[▶]` / `[✗]` / `[ ]`, percentage, and elapsed timer."""
    pipeline = _stage_pipeline_for(build_type, target_desc)
    keys = [k for k, _ in pipeline]
    durs = stage_durations or {}
    presets = preset_stages or {}
    is_waiting = stage_key == "wait"
    if is_waiting:
        done_idxs = [i for i, k in enumerate(keys) if k in durs or k in presets]
        last_done_idx = max(done_idxs, default=-1)
        wait_idx = last_done_idx + 1 if last_done_idx + 1 < len(keys) else -1
        wait_dur = durs.get("wait")
        wait_dur_txt = _format_duration(wait_dur) if (wait_dur is not None and wait_dur >= 1.0) else ""
        active_idx = -1
    else:
        last_done_idx = -1
        wait_idx = -1
        wait_dur_txt = ""
        active_idx = keys.index(stage_key) if stage_key in keys else -1
    lines: list[str] = []
    for idx, (k, label) in enumerate(pipeline):
        raw_dur = durs.get(k)
        dur_txt = _format_duration(raw_dur) if (raw_dur is not None and raw_dur >= 1.0) else ""
        preset_note = presets.get(k, "")
        if k == "compile" and build_type in ("rom", "recovery", "linux") and label == "Compile ROM":
            if "--kernel-only" in (target_desc or ""):
                label = "Compile Kernel"
            else:
                label = {"recovery": "Compile Recovery", "linux": "Compile Android Base"}.get(build_type, label)

        if succeeded or (is_waiting and idx <= last_done_idx) or (not is_waiting and idx < active_idx):
            if dur_txt:
                lines.append(f"  [✓] {label} ({dur_txt})")
            elif preset_note:
                lines.append(f"  [✓] {label} ({preset_note})")
            else:
                lines.append(f"  [✓] {label}")
        elif is_waiting and idx == wait_idx:
            parts = ["waiting"]
            if wait_dur_txt:
                parts.append(wait_dur_txt)
            mark = "✗" if failed else "~"
            lines.append(f"  [{mark}] {label} ({', '.join(parts)})")
        elif idx == active_idx:
            parts = []
            if pct is not None:
                parts.append(_format_pct(pct))
            if dur_txt:
                parts.append(dur_txt)
            suffix = f" ({', '.join(parts)})" if parts else ""
            mark = "✗" if failed else "▶"
            lines.append(f"  [{mark}] {label}{suffix}")
        else:
            lines.append(f"  [ ] {label}")
    return lines


def _read_proc_stat() -> tuple[int, int] | None:
    """Read Linux /proc/stat CPU counters matching vm_net_speed.sh (`u n s i w irq sirq st`)."""
    stat_path = Path("/proc/stat")
    if not stat_path.is_file():
        return None
    try:
        first = stat_path.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    except (OSError, IndexError):
        return None
    parts = first.split()
    if len(parts) < 5 or parts[0] != "cpu":
        return None
    vals: list[int] = []
    for tok in parts[1:9]:
        try:
            vals.append(int(tok))
        except ValueError:
            vals.append(0)
    return sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0)


def _read_proc_net_totals() -> tuple[int, int] | None:
    """Read Linux /proc/net/dev RX/TX bytes excluding virtual interfaces matching vm_net_speed.sh."""
    net_path = Path("/proc/net/dev")
    if not net_path.is_file():
        return None
    rx = tx = 0
    try:
        for line in net_path.read_text(encoding="utf-8", errors="ignore").splitlines()[2:]:
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            iface = iface.strip()
            if iface == "lo" or iface.startswith(("veth", "docker", "br-", "virbr")):
                continue
            cols = rest.split()
            if len(cols) >= 10:
                rx += int(cols[0])
                tx += int(cols[8])
        return rx, tx
    except Exception:
        return None


def _fmt_rate(bps: float) -> str:
    if bps >= 1048576:
        return f"{bps / 1048576:.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return "0 KB/s"


def _read_cpu_and_net() -> tuple[int | None, str | None]:
    """Compute Linux CPU busy % and RX/TX network speed using vm_net_speed.sh formulas."""
    global _PREV_CPU_SAMPLE, _PREV_NET_SAMPLE
    with _TELEMETRY_LOCK:
        cur_cpu = _read_proc_stat()
        cur_net = _read_proc_net_totals()
        now_t = time.monotonic()

        need_sleep = (
            (cur_cpu is not None and (_PREV_CPU_SAMPLE is None or cur_cpu[0] <= _PREV_CPU_SAMPLE[0]))
            or (cur_net is not None and _PREV_NET_SAMPLE is None)
        )
        if need_sleep:
            if cur_cpu is not None:
                _PREV_CPU_SAMPLE = cur_cpu
            if cur_net is not None:
                _PREV_NET_SAMPLE = (now_t, cur_net[0], cur_net[1])
            time.sleep(0.25)
            cur_cpu = _read_proc_stat()
            cur_net = _read_proc_net_totals()
            now_t = time.monotonic()

        cpu_pct: int | None = None
        if cur_cpu is not None and _PREV_CPU_SAMPLE is not None:
            d_tot = cur_cpu[0] - _PREV_CPU_SAMPLE[0]
            d_idl = cur_cpu[1] - _PREV_CPU_SAMPLE[1]
            if d_tot > 0 and d_idl >= 0:
                cpu_pct = max(0, min(100, int(100 * (d_tot - d_idl) / d_tot)))
        if cur_cpu is not None:
            _PREV_CPU_SAMPLE = cur_cpu

        net_str: str | None = None
        if cur_net is not None and _PREV_NET_SAMPLE is not None:
            dt = now_t - _PREV_NET_SAMPLE[0]
            drx = cur_net[0] - _PREV_NET_SAMPLE[1]
            dtx = cur_net[1] - _PREV_NET_SAMPLE[2]
            if dt > 0 and drx >= 0 and dtx >= 0:
                net_str = f"DL {_fmt_rate(drx / dt)} | UL {_fmt_rate(dtx / dt)}"
        if cur_net is not None:
            _PREV_NET_SAMPLE = (now_t, cur_net[0], cur_net[1])

        return cpu_pct, net_str


def _read_ram_and_swap_percent() -> tuple[int | None, int | None]:
    """Compute Linux RAM and Swap usage % using /proc/meminfo matching vm_net_speed.sh."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None, None
    try:
        mem_total = mem_avail = swap_total = swap_free = 0
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_avail = int(line.split()[1])
            elif line.startswith("SwapTotal:"):
                swap_total = int(line.split()[1])
            elif line.startswith("SwapFree:"):
                swap_free = int(line.split()[1])
        ram_pct = max(0, min(100, int(100 * (mem_total - mem_avail) / mem_total))) if mem_total > 0 else None
        swap_pct = max(0, min(100, int(100 * (swap_total - swap_free) / swap_total))) if swap_total > 0 else None
        return ram_pct, swap_pct
    except Exception:
        return None, None


def _collect_linux_disks(active_work_dir: str = "") -> list[tuple[str, bool, int, int, int]]:
    """Return `(label, is_active, used_gb, total_gb, free_gb)` for all mounted VM disks."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.is_file():
        return []

    mounted_paths: list[str] = []
    seen_devs: set[int] = set()
    try:
        for line in mounts_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mp, fstype = parts[1].replace("\\040", " "), parts[2]
            if fstype in _IGNORED_FS_TYPES:
                continue
            if mp == "/" or mp.startswith("/mnt/"):
                mounted_paths.append(mp)
    except OSError:
        return []

    if "/" not in mounted_paths and Path("/").is_dir():
        mounted_paths.insert(0, "/")

    # Resolve which mounted path backs active_work_dir
    active_mp = ""
    if active_work_dir:
        cand = str(Path(active_work_dir))
        best_len = -1
        for mp in mounted_paths:
            if cand == mp or (mp == "/" and cand.startswith("/")) or cand.startswith(mp.rstrip("/") + "/"):
                if len(mp) > best_len:
                    active_mp = mp
                    best_len = len(mp)

    entries: list[tuple[str, bool, int, int, int]] = []
    for mp in sorted(mounted_paths, key=lambda p: (0 if p == active_mp else (2 if p == "/" else 1), p)):
        try:
            st = os.stat(mp)
            if st.st_dev in seen_devs:
                continue
            seen_devs.add(st.st_dev)
            usage = shutil.disk_usage(mp)
            if usage.total <= 0:
                continue
            tot_gb = max(1, round(usage.total / (1024 ** 3)))
            free_gb = max(0, round(usage.free / (1024 ** 3)))
            used_gb = max(0, tot_gb - free_gb)
            label = "root" if mp == "/" else Path(mp).name
            entries.append((label, mp == active_mp, used_gb, tot_gb, free_gb))
        except OSError:
            continue
    return entries


def _vm_telemetry_lines(active_work_dir: str = "", *, show_net: bool = True) -> list[str]:
    """Collect compact Linux VM telemetry lines (`CPU/RAM/Swap`, `Net`, and all mounted disks)."""
    lines: list[str] = []
    cpu_pct, net_str = _read_cpu_and_net()
    ram_pct, swap_pct = _read_ram_and_swap_percent()

    stat_parts: list[str] = []
    if cpu_pct is not None:
        stat_parts.append(f"CPU:{cpu_pct}%")
    if ram_pct is not None:
        stat_parts.append(f"RAM:{ram_pct}%")
    if swap_pct is not None:
        stat_parts.append(f"Swap:{swap_pct}%")
    if stat_parts:
        lines.append("  " + " | ".join(stat_parts))
    if show_net and net_str:
        lines.append(f"  Net: {net_str}")

    disks = _collect_linux_disks(active_work_dir=active_work_dir)
    if disks:
        pad = max(len(lbl) for lbl, *_ in disks)
        for lbl, is_active, used_gb, tot_gb, free_gb in disks:
            mark = "▶ " if is_active else "  "
            lines.append(f"{mark}{lbl:<{pad}}: {used_gb}/{tot_gb}GB ({free_gb}G free)")
    return lines


def _vm_telemetry_summary(active_work_dir: str = "") -> str:
    """Compact summary for Discord embeds."""
    return " | ".join(ln.strip() for ln in _vm_telemetry_lines(active_work_dir=active_work_dir, show_net=False))


def _chunk_text(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.splitlines():
        add_len = len(line) + (1 if cur else 0)
        if cur and cur_len + add_len > limit:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        if line or not cur:
            cur.append(line)
            cur_len += len(line) + (1 if len(cur) > 1 else 0)
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _telegram_rate_spec(chat_id: str) -> tuple[str, float]:
    cid = str(chat_id).strip()
    gap = TELEGRAM_GROUP_MIN_GAP_SECS if cid.startswith("-") else TELEGRAM_PRIVATE_MIN_GAP_SECS
    return f"tg:{cid}", gap


def _discord_rate_spec(webhook_url: str) -> tuple[str, float]:
    return f"dc:{webhook_url.strip()}", DISCORD_WEBHOOK_MIN_GAP_SECS


def _reserve_rate_slot(rate_key: str, min_gap: float) -> None:
    """Serialize outgoing requests per target so send/edit frequency stays under API caps."""
    if not rate_key or min_gap <= 0:
        return
    with _RATE_LOCK:
        now = time.monotonic()
        next_at = _NEXT_ALLOWED_AT.get(rate_key, 0.0)
        slot_at = now if now >= next_at else next_at
        _NEXT_ALLOWED_AT[rate_key] = slot_at + min_gap
        wait = slot_at - now
    if wait > 0:
        time.sleep(wait)


def _record_rate_cooldown(rate_key: str, delay_secs: float) -> None:
    if not rate_key or delay_secs <= 0:
        return
    with _RATE_LOCK:
        until = time.monotonic() + min(delay_secs, RATE_LIMIT_MAX_SLEEP_SECS)
        if until > _NEXT_ALLOWED_AT.get(rate_key, 0.0):
            _NEXT_ALLOWED_AT[rate_key] = until


def _extract_retry_after(headers, parsed_body: dict) -> float:
    for container in (parsed_body.get("parameters") or {}, parsed_body):
        val = container.get("retry_after")
        if val is not None:
            try:
                return max(0.0, float(val))
            except (TypeError, ValueError):
                pass
    if headers:
        for hdr in ("Retry-After", "X-RateLimit-Reset-After"):
            raw = headers.get(hdr)
            if raw is not None:
                try:
                    return max(0.0, float(raw))
                except (TypeError, ValueError):
                    pass
    return 0.0


def _apply_response_rate_headers(rate_key: str, headers) -> None:
    if not rate_key or not headers:
        return
    remaining = headers.get("X-RateLimit-Remaining")
    reset_after = headers.get("X-RateLimit-Reset-After")
    if remaining is not None and str(remaining).strip() == "0" and reset_after is not None:
        try:
            _record_rate_cooldown(rate_key, max(0.0, float(reset_after)) + 0.15)
        except (TypeError, ValueError):
            pass


def _request_json(
    url: str,
    payload: dict | None,
    service: str,
    *,
    method: str = "POST",
    timeout: int = HTTP_TIMEOUT_SECS,
    rate_key: str = "",
    min_gap: float = 0.0,
    retry_on_429: bool = True,
) -> tuple[bool, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    attempts = (1 + RATE_LIMIT_MAX_RETRIES) if retry_on_429 else 1
    network_attempts = max(attempts, 2)
    for attempt in range(1, network_attempts + 1):
        _reserve_rate_slot(rate_key, min_gap)
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "gcp-rom-farm/1.0"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _apply_response_rate_headers(rate_key, getattr(resp, "headers", None))
                raw = resp.read().decode("utf-8", errors="replace").strip()
                parsed = json.loads(raw) if raw.startswith("{") else {}
                return 200 <= resp.status < 300, parsed
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()[:240]
            except Exception:
                pass
            if "message is not modified" in body.lower():
                return True, {}
            parsed_err = {}
            try:
                if body.startswith("{"):
                    parsed_err = json.loads(body)
            except Exception:
                parsed_err = {}
            exc_headers = getattr(exc, "headers", None)
            _apply_response_rate_headers(rate_key, exc_headers)
            retry_after = _extract_retry_after(exc_headers, parsed_err)
            if exc.code == 429:
                cooldown = (retry_after + 0.5) if retry_after > 0 else (5.0 * attempt)
                _record_rate_cooldown(rate_key, cooldown)
                if retry_on_429 and attempt < attempts:
                    print(f"\n>>> [WARN] {service} HTTP 429: waiting {cooldown:.1f}s before retry ({attempt}/{attempts - 1})", flush=True)
                    time.sleep(min(cooldown, RATE_LIMIT_MAX_SLEEP_SECS))
                    continue
            if exc.code in (500, 502, 503, 504) and attempt < network_attempts:
                time.sleep(min(2.0 * attempt, 5.0))
                continue
            print(f"\n>>> [WARN] {service} HTTP {exc.code}: {body or exc.reason}", flush=True)
            return False, {"http_code": exc.code, "body": body, **parsed_err}
        except Exception as exc:
            if attempt < network_attempts:
                time.sleep(min(1.0 * attempt, 3.0))
                continue
            print(f"\n>>> [WARN] {service} request failed: {type(exc).__name__}", flush=True)
            return False, {}
    return False, {}


def _post_request(
    req: urllib.request.Request,
    service: str,
    *,
    timeout: int,
    rate_key: str = "",
    min_gap: float = 0.0,
    retry_on_429: bool = True,
) -> bool:
    attempts = (1 + RATE_LIMIT_MAX_RETRIES) if retry_on_429 else 1
    network_attempts = max(attempts, 2)
    for attempt in range(1, network_attempts + 1):
        _reserve_rate_slot(rate_key, min_gap)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _apply_response_rate_headers(rate_key, getattr(resp, "headers", None))
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()[:200]
            except Exception:
                pass
            parsed_err = {}
            try:
                if body.startswith("{"):
                    parsed_err = json.loads(body)
            except Exception:
                parsed_err = {}
            exc_headers = getattr(exc, "headers", None)
            _apply_response_rate_headers(rate_key, exc_headers)
            retry_after = _extract_retry_after(exc_headers, parsed_err)
            if exc.code == 429:
                cooldown = (retry_after + 0.5) if retry_after > 0 else (5.0 * attempt)
                _record_rate_cooldown(rate_key, cooldown)
                if retry_on_429 and attempt < attempts:
                    print(f"\n>>> [WARN] {service} HTTP 429: waiting {cooldown:.1f}s before retry ({attempt}/{attempts - 1})", flush=True)
                    time.sleep(min(cooldown, RATE_LIMIT_MAX_SLEEP_SECS))
                    continue
            if exc.code in (500, 502, 503, 504) and attempt < network_attempts:
                time.sleep(min(2.0 * attempt, 5.0))
                continue
            print(f"\n>>> [WARN] {service} HTTP {exc.code}: {body or exc.reason}", flush=True)
            return False
        except Exception as exc:
            if attempt < network_attempts:
                time.sleep(min(1.0 * attempt, 3.0))
                continue
            print(f"\n>>> [WARN] {service} request failed: {type(exc).__name__}", flush=True)
            return False
    return False


def _post_json(
    url: str,
    payload: dict,
    service: str,
    *,
    rate_key: str = "",
    min_gap: float = 0.0,
    retry_on_429: bool = True,
) -> bool:
    ok, _ = _request_json(
        url,
        payload,
        service,
        method="POST",
        rate_key=rate_key,
        min_gap=min_gap,
        retry_on_429=retry_on_429,
    )
    return ok


def _build_multipart_body(
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
) -> tuple[bytes, str]:
    boundary = f"----gcpfarm{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _send_telegram_to_chat(chat_id: str, message: str, *, parse_mode: str = "HTML") -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not chat_id:
        return False
    rate_key, min_gap = _telegram_rate_spec(chat_id)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    all_ok = True
    for chunk in _chunk_text(message, TELEGRAM_MAX_LEN):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if not _post_json(url, payload, "Telegram", rate_key=rate_key, min_gap=min_gap):
            all_ok = False
    return all_ok


def send_telegram(message: str, *, parse_mode: str = "HTML") -> bool:
    """Send an HTML message to every configured Telegram chat ID."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = _telegram_chat_ids()
    if not token or not chat_ids:
        return False

    all_ok = True
    for chat_id in chat_ids:
        if not _send_telegram_to_chat(chat_id, message, parse_mode=parse_mode):
            all_ok = False
    return all_ok


def send_telegram_tracked(message: str, *, parse_mode: str = "HTML") -> dict[str, int]:
    """Send a Telegram message and return `{chat_id: message_id}` for live in-place editing."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = _telegram_chat_ids()
    msg_ids: dict[str, int] = {}
    if not token or not chat_ids:
        return msg_ids

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    trimmed = _chunk_text(message, TELEGRAM_MAX_LEN)[0]
    for chat_id in chat_ids:
        rate_key, min_gap = _telegram_rate_spec(chat_id)
        ok, resp = _request_json(
            url,
            {
                "chat_id": chat_id,
                "text": trimmed,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            },
            "Telegram",
            rate_key=rate_key,
            min_gap=min_gap,
        )
        msg_id = (resp.get("result") or {}).get("message_id")
        if ok and isinstance(msg_id, int):
            msg_ids[chat_id] = msg_id
    return msg_ids


def edit_telegram_message(
    chat_id: str,
    message_id: int,
    message: str,
    *,
    parse_mode: str = "HTML",
    retry_on_429: bool = False,
) -> tuple[bool, bool, float]:
    """Update an existing Telegram message in-place; returns `(ok, missing_msg, retry_after_secs)`."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not chat_id or not message_id:
        return False, True, 0.0
    rate_key, min_gap = _telegram_rate_spec(chat_id)
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    ok, err = _request_json(
        url,
        {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": _chunk_text(message, TELEGRAM_MAX_LEN)[0],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        },
        "Telegram Edit",
        rate_key=rate_key,
        min_gap=min_gap,
        retry_on_429=retry_on_429,
    )
    if ok:
        return True, False, 0.0
    body_low = str(err.get("body", "")).lower()
    missing = any(k in body_low for k in ("message to edit not found", "message_id_invalid"))
    retry_after = float((err.get("parameters") or {}).get("retry_after") or 0.0)
    return False, missing, retry_after


def send_telegram_document(
    file_path: Path,
    caption: str = "",
    *,
    parse_mode: str = "HTML",
    timeout: int = 120,
) -> bool:
    """Attach a log file via Telegram sendDocument."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = _telegram_chat_ids()
    if not token or not chat_ids or not file_path.is_file():
        return False

    size = file_path.stat().st_size
    if size == 0 or size > LOG_FILE_MAX_BYTES:
        return False

    url = f"https://api.telegram.org/bot{token}/sendDocument"
    all_ok = True
    for chat_id in chat_ids:
        rate_key, min_gap = _telegram_rate_spec(chat_id)
        fields = {"chat_id": chat_id, "parse_mode": parse_mode}
        if caption:
            fields["caption"] = caption[:1024]
        body, content_type = _build_multipart_body(fields, "document", file_path)
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": content_type, "User-Agent": "gcp-rom-farm/1.0"},
            method="POST",
        )
        if not _post_request(req, "Telegram Document", timeout=timeout, rate_key=rate_key, min_gap=min_gap):
            all_ok = False
    return all_ok


def send_discord(
    title: str,
    description: str,
    *,
    color: int = 0x57F287,
    fields: list[dict] | None = None,
    footer: str = "",
) -> bool:
    """Send a Discord rich embed to DISCORD_WEBHOOK_URL."""
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return False
    rate_key, min_gap = _discord_rate_spec(webhook_url)

    desc = description
    if len(desc) > DISCORD_DESC_MAX_LEN:
        desc = desc[: DISCORD_DESC_MAX_LEN - 20] + "\n... (truncated)"

    embed: dict = {"title": title[:256], "description": desc, "color": color}
    if fields:
        embed["fields"] = [
            {
                "name": str(f["name"])[:256],
                "value": str(f["value"])[:1024] or "-",
                "inline": bool(f.get("inline", False)),
            }
            for f in fields[:25]
        ]
    if footer:
        embed["footer"] = {"text": footer[:2048]}

    return _post_json(webhook_url, {"embeds": [embed]}, "Discord", rate_key=rate_key, min_gap=min_gap)


def send_discord_file(
    file_path: Path,
    *,
    title: str = "",
    description: str = "",
    color: int = 0xED4245,
) -> bool:
    """Attach a failure log file to DISCORD_WEBHOOK_URL."""
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url or not file_path.is_file():
        return False
    rate_key, min_gap = _discord_rate_spec(webhook_url)

    size = file_path.stat().st_size
    if size == 0 or size > DISCORD_FILE_MAX_BYTES:
        return False

    payload: dict = {}
    if title or description:
        payload["embeds"] = [{"title": (title or file_path.name)[:256], "description": description[:2048], "color": color}]
    else:
        payload["content"] = f"Log snippet `{file_path.name}`"

    body, content_type = _build_multipart_body({"payload_json": json.dumps(payload)}, "files[0]", file_path)
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": content_type, "User-Agent": "gcp-rom-farm/1.0"},
        method="POST",
    )
    return _post_request(req, "Discord File", timeout=HTTP_TIMEOUT_SECS, rate_key=rate_key, min_gap=min_gap)


def _clean_links(raw_links: list[str] | None) -> list[str]:
    if not raw_links:
        return []
    return [_LINK_PREFIX_RE.sub("", line.strip()) for line in raw_links if line and line.strip()]


def _discover_log_paths(*, include_failed: bool = False, work_dir: str = "") -> list[Path]:
    """Return existing build log paths, strictly scoped to this job when GCP_BUILD_LOG[_DIR] is set."""
    raw_candidates: list[Path] = []
    env_log = os.environ.get("GCP_BUILD_LOG", "").strip()
    env_dir = os.environ.get("GCP_BUILD_LOG_DIR", "").strip()
    if env_log or env_dir:
        if env_log:
            el = Path(env_log)
            if el.is_file() and el.stat().st_size > 0:
                return [el]
            raw_candidates.append(el)
        if env_dir:
            ed = Path(env_dir)
            raw_candidates.append(ed / "build.log")
            if include_failed:
                raw_candidates.append(ed / "build.log.failed")
    else:
        if work_dir:
            wp = Path(work_dir)
            raw_candidates.extend((wp / "build.log", wp.parent / "build.log"))

        build_root = Path.home() / "build"
        if build_root.is_dir():
            active_file = build_root / ".active_dir"
            if active_file.is_file():
                try:
                    ad = Path(active_file.read_text(encoding="utf-8", errors="ignore").strip())
                    if include_failed:
                        raw_candidates.append(ad / "build.log.failed")
                    raw_candidates.append(ad / "build.log")
                except OSError:
                    pass
            patterns = ("build.log.failed", "build.log") if include_failed else ("build.log",)
            for pat in patterns:
                try:
                    raw_candidates.extend(build_root.rglob(pat))
                except OSError:
                    pass

        legacy = _LOG_CANDIDATES if include_failed else _ACTIVE_LOG_CANDIDATES
        raw_candidates.extend(Path(p) for p in legacy)

    seen: set[Path] = set()
    existing: list[Path] = []
    for p in raw_candidates:
        try:
            rp = p.resolve() if p.exists() else p
        except OSError:
            rp = p
        if rp in seen:
            continue
        seen.add(rp)
        if p.is_file():
            existing.append(p)
    return existing


def _find_latest_build_log(work_dir: str = "") -> Path | None:
    """Return most recently modified non-empty build log across ~/build, workspace, and mounts."""
    existing = [
        p for p in _discover_log_paths(include_failed=True, work_dir=work_dir)
        if p.stat().st_size > 0
    ]
    return max(existing, key=lambda p: p.stat().st_mtime) if existing else None


def _extract_failure_tail(max_lines: int = 25, log_path: Path | None = None) -> tuple[str, Path | None]:
    """Read tail lines of newest build log on failure and save a clean .txt snippet."""
    newest = log_path or _find_latest_build_log()
    if newest is None or not newest.is_file():
        return "", None
    try:
        size = newest.stat().st_size
        with newest.open("rb") as fh:
            if size > 524288:
                fh.seek(size - 524288)
            raw_bytes = fh.read()
        raw = raw_bytes.decode("utf-8", errors="replace")
        if size > 524288 and "\n" in raw:
            raw = raw.split("\n", 1)[1]
    except OSError:
        return "", None

    cleaned = clean_log_text(raw)
    clean_lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if not clean_lines:
        return "", None

    tail = "\n".join(clean_lines[-max_lines:])
    snippet_file = Path(tempfile.gettempdir()) / "build_error_tail.txt"
    try:
        snippet_file.write_text("\n".join(clean_lines[-200:]) + "\n", encoding="utf-8")
        return tail, snippet_file
    except OSError:
        return tail, None


def _upload_log_to_gofile(log_path: Path) -> str:
    """Upload a failure build log to Gofile when too large/rejected for Telegram, returning URL."""
    if not log_path.is_file() or log_path.stat().st_size == 0:
        return ""
    try:
        scripts_dir = str(find_repo_root() / "scripts")
        if scripts_dir not in sys.path:
            sys.path.append(scripts_dir)
        from uploader.providers import upload_fallback

        uploaded = upload_fallback([log_path], remote_subdir="logs")
        if uploaded:
            return uploaded[0][2]
    except Exception:
        pass
    return ""


def _classify_ota_line(line_low: str) -> tuple[str, str] | None:
    """Detect ROM OTA / target-files packaging phase during Ninja compilation."""
    if "package complete:" in line_low:
        return "package", "Package Complete"
    if any(k in line_low for k in ("package ota:", "ota_from_target_files", "package target files:")):
        return "package", "OTA Zip"
    if any(k in line_low for k in ("building target files:", "build_super_image.py", "add_img_to_target_files.py")):
        return "compile", "Target Files"
    return None


def _classify_rootfs_line(ln: str, current_subphase: str = "") -> tuple[str, int | None, str] | None:
    """Extract live progress (subphase, pct, tasks) during Linux OS / Sailfish SDK / rootfs builds."""
    m = _ROOTFS_MIC_INSTALL_RE.search(ln)
    if m:
        done_n, total_n = int(m.group(2) or m.group(4)), int(m.group(3) or m.group(5))
        if total_n > 0:
            pct_val = min(100, int((done_n * 100) / total_n))
            return "Installing Rootfs", pct_val, f"{done_n}/{total_n}"
    m = _ROOTFS_MIC_RETRIEVE_RE.search(ln)
    if m:
        done_n, total_n = int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))
        if total_n > 0:
            pct_val = min(100, int((done_n * 100) / total_n))
            return "Downloading RPMs", pct_val, f"{done_n}/{total_n}"
    m = _ROOTFS_CURL_PCT_RE.match(ln)
    if m and m.group(2) != "0":
        pct_val = min(100, int(m.group(1)))
        label = current_subphase if current_subphase.lower().startswith("downloading") else "Downloading"
        return label, pct_val, ""
    if _ROOTFS_MIC_PACK_RE.search(ln):
        return "Packing tar.bz2", None, ""
    if _ROOTFS_MIC_SCRIPTS_RE.search(ln):
        return "Pack Scripts", None, ""
    m = _ROOTFS_MIC_REFRESH_RE.search(ln)
    if m:
        return f"Refreshing {m.group(1)}", None, ""
    m = _ROOTFS_RPM_BUILD_RE.search(ln)
    if m:
        spec = m.group(1).removesuffix(".spec")
        return f"RPM: {spec}", None, ""
    m = _ROOTFS_RPM_DONE_RE.search(ln)
    if m:
        return f"Built {m.group(1)}", None, ""
    m = _ROOTFS_UT_CMD_RE.search(ln)
    if m:
        return m.group(1).strip().rstrip("."), None, ""
    return None


def _parse_log_snapshot(log_path: Path | None = None) -> dict:
    """Extract latest stage key, label, subphase, percent, and task count from build log."""
    path = log_path
    if path is None:
        existing = [p for p in _discover_log_paths(include_failed=False) if p.stat().st_size > 0]
        if not existing:
            return {"stage_key": "init", "stage": "Preparing Build", "subphase": "", "pct": None, "tasks": ""}
        path = max(existing, key=lambda p: p.stat().st_mtime)

    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 262144:
                fh.seek(size - 262144)
            raw = fh.read().decode("utf-8", errors="replace").replace("\r", "\n")
    except OSError:
        return {"stage_key": "init", "stage": "Running", "subphase": "", "pct": None, "tasks": ""}

    lines = [strip_ansi(ln).strip() for ln in raw.splitlines() if ln.strip()]
    stage_key = ""
    stage = ""
    subphase = ""
    pct: int | None = None
    tasks = ""
    soong_build_entered = False
    compile_locked = False
    package_locked = False

    start_idx = 0
    for idx, ln in enumerate(lines):
        m_stage = _STAGE_KEY_RE.search(ln)
        if m_stage:
            raw_k = m_stage.group(1).lower()
            raw_lbl = m_stage.group(2).strip() or raw_k
            if raw_k == "compile" and "kernel" not in raw_lbl.lower():
                stage_key, stage, subphase = "config", "Configure Soong", "Lunch"
                soong_build_entered = False
                compile_locked = False
                package_locked = False
            else:
                stage_key, stage = raw_k, raw_lbl
                subphase = _default_stage_subphase(raw_k, raw_lbl)
                package_locked = raw_k == "package"
                if raw_k == "config":
                    soong_build_entered = False
                    compile_locked = False
            pct, tasks = None, ""
            start_idx = idx + 1

    for ln in lines[start_idx:]:
        low = ln.lower()
        if ln == _SOONG_FINAL_BUILD_MARKER:
            soong_build_entered = True
            if stage_key == "config" and not compile_locked:
                subphase, pct, tasks = "Bootstrap", None, ""
            continue
        m_pass = _PASS_BANNER_RE.match(ln)
        if m_pass and stage_key in ("config", "compile"):
            compile_locked = True
            stage_key, stage, subphase, pct, tasks = "compile", "Compile", m_pass.group(1), None, ""
            continue
        if _BUILD_DONE_RE.match(ln) and stage_key == "compile" and not package_locked:
            subphase, pct, tasks = "Finalizing", None, ""
            continue
        if stage_key == "config" and not compile_locked and _STARTING_NINJA_RE.match(low):
            if soong_build_entered or subphase not in ("Lunch", "Installclean"):
                compile_locked = True
                stage_key, stage, subphase, pct, tasks = "compile", "Compile", "Compiling", None, ""
            continue
        m_ninja = _NINJA_PROGRESS_RE.match(ln)
        if m_ninja and stage_key != "rootfs":
            pct_val = int(m_ninja.group(1))
            done_n, total_n = int(m_ninja.group(2)), int(m_ninja.group(3))
            tasks = f"{done_n}/{total_n}"
            pct = pct_val
            desc_low = m_ninja.group(4).lower()
            if stage_key == "config" and not compile_locked:
                subphase = _classify_soong_phase(desc_low) or subphase or "Bootstrap"
            elif package_locked:
                ota_hit = _classify_ota_line(desc_low)
                if ota_hit and ota_hit[0] == "package":
                    subphase = ota_hit[1]
            elif stage_key in ("", "init", "sync", "patch", "compile"):
                compile_locked = True
                ota_hit = _classify_ota_line(desc_low)
                if ota_hit and ota_hit[0] == "package":
                    package_locked = True
                    stage_key, stage, subphase = "package", "Package OTA", ota_hit[1]
                elif ota_hit:
                    stage_key, stage, subphase = "compile", "Compile", ota_hit[1]
                else:
                    stage_key, stage, subphase = "compile", "Compile", "Compiling"
            continue
        if stage_key == "config" and not compile_locked:
            detected_phase = _classify_soong_phase(low)
            if detected_phase:
                if detected_phase != subphase:
                    pct, tasks = None, ""
                subphase = detected_phase
            continue
        if (compile_locked or stage_key in ("compile", "package")) and not package_locked:
            ota_hit = _classify_ota_line(low)
            if ota_hit and ota_hit[0] == "package":
                package_locked = True
                stage_key, stage, subphase = "package", "Package OTA", ota_hit[1]
                continue
            if ota_hit:
                subphase = ota_hit[1]
                continue
        if stage_key == "rootfs":
            rf_hit = _classify_rootfs_line(ln, subphase)
            if rf_hit:
                subphase, pct, tasks = rf_hit
            continue
        m_ak3 = _AK3_PKG_RE.search(ln)
        if m_ak3 and stage_key == "package":
            subphase = _format_package_subphase(m_ak3.group(1))
            continue
        if stage_key == "package" and _LINUX_PKG_RE.search(ln):
            subphase = "Archive ZIP"
            continue
        if package_locked:
            ota_hit = _classify_ota_line(low)
            if ota_hit and ota_hit[0] == "package":
                subphase = ota_hit[1]
            continue
        m_sync = _REPO_SYNC_PCT_RE.search(ln)
        if m_sync and stage_key in ("", "init", "sync", "base"):
            if stage_key != "base":
                stage_key, stage = "sync", "Sync Sources"
            subphase = m_sync.group(1).capitalize()
            pct = int(m_sync.group(2))
            tasks = f"{m_sync.group(3)}/{m_sync.group(4)}"
            continue
        m_clean = _CLEAN_PROGRESS_RE.search(ln)
        if m_clean and stage_key in ("", "clean"):
            stage_key, stage, subphase = "clean", "Clean Sources", "Checking"
            done_n, tot_n = int(m_clean.group(1)), int(m_clean.group(2))
            pct = (done_n * 100) // tot_n if tot_n > 0 else None
            tasks = f"{done_n}/{tot_n}"
            continue
        m_patch = _PATCH_PROGRESS_RE.search(ln)
        if m_patch and stage_key in ("", "patch"):
            stage_key, stage, subphase = "patch", "Apply Patches", "Applying"
            done_n, tot_n = int(m_patch.group(1)), int(m_patch.group(2))
            pct = (done_n * 100) // tot_n if tot_n > 0 else None
            tasks = f"{done_n}/{tot_n}"
            continue
        m_git = _GIT_PROGRESS_RE.search(ln)
        if m_git and stage_key in ("", "init", "sync", "donor", "base"):
            subphase = m_git.group(1).split()[0].capitalize()
            pct = int(m_git.group(2))
            tasks = f"{m_git.group(3)}/{m_git.group(4)}"
            continue
        m_kcfg = _KERNEL_CFG_RE.search(ln)
        if m_kcfg and stage_key == "compile":
            subphase = _format_kernel_cfg_subphase(m_kcfg.group(1))
            continue
        if _KERNEL_COMPILE_RE.search(ln) and stage_key == "compile":
            subphase = "Compiling"
            continue
        m_ak3 = _AK3_PKG_RE.search(ln)
        if m_ak3 and stage_key == "package":
            subphase = _format_package_subphase(m_ak3.group(1))

    if not stage_key:
        stage_key, stage = "init", stage or "Preparing Build"
    return {"stage_key": stage_key, "stage": stage or stage_key, "subphase": subphase, "pct": pct, "tasks": tasks}


def _target_display_label(target_desc: str, *, parsed: dict[str, str] | None = None) -> str:
    """Build a concise display label from configured build metadata."""
    p = parsed if parsed is not None else _parse_target_details(target_desc)
    label = p["target"] or target_desc
    if p["version"]:
        label = f"{label} (Android {p['version']})"
    if p["flavor"]:
        label = f"{label} [{p['flavor'].upper()}]"
    if p.get("kernel_only"):
        label = f"{label} [Kernel Only]"
    if p["device"]:
        label = f"{label} • {p['device']}"
    return label


def _format_links_tg(links: list[str]) -> list[str]:
    rows: list[str] = []
    for link in links:
        url_m = re.search(r"(https?://\S+)", link)
        if url_m:
            label = re.sub(r"(?:\s*->|\s*:)+\s*$", "", link[: url_m.start()].strip())
            url_val = url_m.group(1)
            prefix = f"<b>{html.escape(label)}:</b> " if label else ""
            rows.append(f"  • {prefix}<a href=\"{html.escape(url_val)}\">{html.escape(url_val)}</a>")
        else:
            rows.append(f"  • {html.escape(link)}")
    return rows


def _format_upload_failures_tg(upload_failures: list[dict] | None) -> list[str]:
    rows: list[str] = []
    for item in upload_failures or ():
        prov = str(item.get("provider") or "Upload").strip()
        reason = str(item.get("reason") or "Upload failed").strip()
        target = str(item.get("target") or "").strip("/")
        tgt_prefix = f"[{html.escape(target)}] " if target else ""
        rows.append(f"  • {tgt_prefix}<b>{html.escape(prov)}:</b> <code>{html.escape(reason)}</code>")
    return rows


def _format_upload_failures_dc(upload_failures: list[dict] | None) -> str:
    rows: list[str] = []
    for item in upload_failures or ():
        prov = str(item.get("provider") or "Upload").strip()
        reason = str(item.get("reason") or "Upload failed").strip()
        target = str(item.get("target") or "").strip("/")
        tgt_prefix = f"[{target}] " if target else ""
        rows.append(f"- {tgt_prefix}**{prov}:** `{reason}`")
    return "\n".join(rows)[:1000]


def _send_download_links_card(
    target_label: str,
    links: list[str],
    *,
    host: str,
    batch_suffix: str = "",
    duration_secs: float | None = None,
    upload_failures: list[dict] | None = None,
    has_tg: bool = True,
    has_dc: bool = True,
    tracked_tg: dict[str, int] | None = None,
) -> dict[str, bool]:
    """Send standalone Download Links card to Telegram and Discord, highlighting any partial failures."""
    dur_str = _format_duration(duration_secs)
    failed_uploads = list(upload_failures) if upload_failures is not None else read_upload_failures()
    has_partial_fail = bool(failed_uploads)
    tg_ok = False
    dc_ok = False
    if has_tg:
        title_text = f"DOWNLOAD LINKS (PARTIAL){batch_suffix}" if has_partial_fail else f"DOWNLOAD LINKS{batch_suffix}"
        title_icon = "⚠️" if has_partial_fail else "🔗"
        link_lines = [
            f"{title_icon} <b>{html.escape(title_text)}</b>",
            "━━━━━━━━━━━━━━━━",
            f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>",
        ]
        if dur_str:
            link_lines.append(f"⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
        link_lines.extend(["", *_format_links_tg(links)])
        if failed_uploads:
            link_lines.extend(["", "❌ <b>Failed Uploads:</b>", *_format_upload_failures_tg(failed_uploads)])
        link_lines.append(f"\n🕒 <i>Completed {_format_timestamp()}</i>")
        tg_ok = _deliver_final_telegram_card("\n".join(link_lines), tracked_tg)
    if has_dc:
        dc_fields: list[dict] = [{"name": "Links", "value": "\n".join(f"- {l}" for l in links)[:1000], "inline": False}]
        if failed_uploads:
            dc_fields.append({"name": "❌ Failed Uploads", "value": _format_upload_failures_dc(failed_uploads), "inline": False})
        if dur_str:
            dc_fields.append({"name": "Elapsed", "value": f"`{dur_str}`", "inline": True})
        dc_title = f"⚠️ Download Links (Partial){batch_suffix}" if has_partial_fail else f"🔗 Download Links{batch_suffix}"
        dc_color = 0xFAA61A if has_partial_fail else 0x57F287
        dc_ok = send_discord(
            dc_title,
            f"**Target:** `{target_label}`",
            color=dc_color,
            fields=dc_fields,
            footer=f"VM: {host}",
        )
    return {"telegram": tg_ok, "discord": dc_ok}


def _deliver_final_telegram_card(msg_html: str, tracked_tg: dict[str, int] | None) -> bool:
    """Update tracked progress message(s) in-place, retrying on rate limit or falling back to new send."""
    chat_ids = _telegram_chat_ids()
    if not chat_ids:
        return False
    tracked = {str(k): int(v) for k, v in (tracked_tg or {}).items() if not str(k).startswith("_") and isinstance(v, int)}
    if not tracked:
        return send_telegram(msg_html)

    all_ok = True
    for chat_id in chat_ids:
        msg_id = tracked.get(chat_id)
        if not msg_id:
            if not _send_telegram_to_chat(chat_id, msg_html):
                all_ok = False
            continue
        ok, missing, _ = edit_telegram_message(chat_id, msg_id, msg_html, retry_on_429=True)
        if not ok and not missing:
            # A 429/network failure leaves the original card stuck on "IN PROGRESS";
            # retry the edit after the recorded cooldown before falling back to a new message.
            ok, missing, _ = edit_telegram_message(chat_id, msg_id, msg_html, retry_on_429=True)
        if not ok:
            if not _send_telegram_to_chat(chat_id, msg_html):
                all_ok = False
    return all_ok


def _build_error_log_caption(batch_suffix: str, target_label: str, error_tail: str, *, limit: int = 1024) -> str:
    """Build HTML-safe Telegram document caption bounded strictly to <= 1024 characters."""
    header = [
        f"📄 <b>ERROR LOG{html.escape(batch_suffix)}</b>",
        "━━━━━━━━━━━━━━━━",
    ]
    if target_label:
        header.append(f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>")
    prefix = "\n".join(header)
    if not error_tail.strip():
        return prefix[:limit]

    budget = limit - len(prefix) - len("\n\n<pre></pre>") - 4
    if budget < 60:
        return prefix[:limit]

    lines = error_tail.strip().splitlines()
    chosen: list[str] = []
    for ln in reversed(lines):
        candidate = "\n".join([ln, *chosen]) if chosen else ln
        if len(html.escape(candidate)) > budget:
            break
        chosen.insert(0, ln)
    if not chosen and lines:
        plain = lines[-1]
        while plain and len(html.escape(plain)) > budget:
            plain = plain[max(1, len(plain) - 20):]
            break
        raw_tail = lines[-1]
        # Keep the end of the final error line within the escaped budget
        step = max(40, budget // 2)
        raw_tail = raw_tail[-step:]
        while raw_tail and len(html.escape(raw_tail)) > budget:
            raw_tail = raw_tail[10:]
        chosen = [raw_tail] if raw_tail else []

    if not chosen:
        return prefix[:limit]
    return f"{prefix}\n\n<pre>{html.escape(chr(10).join(chosen))}</pre>"


def _host_label() -> tuple[str, str]:
    """Return ('VM', hostname) on Linux build hosts and ('Host', hostname) elsewhere."""
    host = socket.gethostname()
    key = "VM" if os.uname().sysname == "Linux" else "Host"
    return key, host


def _format_target_block_tg(
    target_desc: str,
    variant: str = "",
    work_dir: str = "",
    disk: str = "",
    *,
    mode: str = "",
    base_repo: str = "",
    manifest: str = "",
) -> list[str]:
    parsed = _parse_target_details(target_desc)
    host_key, host = _host_label()
    rows = [f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>"]
    if disk:
        rows.append(f"💾 <b>Disk:</b> <code>{html.escape(disk)}</code>")
    if parsed["target"]:
        ver_str = f" (Android {parsed['version']})" if parsed["version"] else ""
        flav_str = f" [{parsed['flavor'].upper()}]" if parsed["flavor"] else ""
        konly_str = " [Kernel Only]" if parsed.get("kernel_only") else ""
        rows.append(f"📦 <b>Target:</b> <code>{html.escape(parsed['target'] + ver_str + flav_str + konly_str)}</code>")
    if parsed["device"]:
        rows.append(f"📱 <b>Device:</b> <code>{html.escape(parsed['device'])}</code>")
    if variant:
        rows.append(f"⚙️ <b>Variant:</b> <code>{html.escape(variant)}</code>")
    if mode:
        rows.append(f"🧩 <b>Mode:</b> <code>{html.escape(mode)}</code>")
    if base_repo:
        rows.append(f"🔗 <b>Base Repo:</b> <code>{html.escape(base_repo)}</code>")
    if manifest:
        rows.append(f"📜 <b>Manifest:</b> <code>{html.escape(manifest)}</code>")
    if work_dir:
        rows.append(f"📁 <b>Workspace:</b> <code>{html.escape(work_dir)}</code>")
    return rows


def _opt_env_bool(env_key: str) -> bool | None:
    raw = os.environ.get(env_key, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def resolve_build_option_rows(
    *,
    auto_shutdown: bool | None = None,
    sf_upload: bool | None = None,
    gofile_upload: bool | None = None,
    clean_workspace: bool | None = None,
    kernel_only: bool = False,
) -> list[tuple[str, str]]:
    """Return resolved (label, value) pairs for user-selected build options."""
    if sf_upload is None:
        sf_upload = _opt_env_bool("GCP_BUILD_SF_UPLOAD")
        if sf_upload is None:
            sf_upload = _opt_env_bool("DEFAULT_SF_UPLOAD")
    if gofile_upload is None:
        gofile_upload = _opt_env_bool("GCP_BUILD_GOFILE_UPLOAD")
        if gofile_upload is None:
            gofile_upload = _opt_env_bool("DEFAULT_GOFILE_UPLOAD")
    if auto_shutdown is None:
        auto_shutdown = _opt_env_bool("GCP_BUILD_AUTO_SHUTDOWN")
    if clean_workspace is None:
        clean_workspace = _opt_env_bool("GCP_BUILD_CLEAN_WORKSPACE")

    rows: list[tuple[str, str]] = []
    if sf_upload is not None:
        rows.append(("SourceForge", "On" if sf_upload else "Off"))
    if gofile_upload is not None:
        gf_val = "On" if gofile_upload else "Off"
        rows.append(("Gofile.io", gf_val))
    if auto_shutdown is not None:
        rows.append(("Auto-Shutdown", "On" if auto_shutdown else "Off"))
    if clean_workspace is not None:
        rows.append(("Clean Disk", "Yes" if clean_workspace else "No"))
    if kernel_only or os.environ.get("GCP_BUILD_KERNEL_ONLY") == "1":
        rows.append(("Kernel Only", "Yes"))
    selinux_mode = os.environ.get("GCP_BUILD_SELINUX_MODE", "").strip().lower()
    if selinux_mode in ("enforcing", "permissive"):
        rows.append(("SELinux", selinux_mode.capitalize()))
    return rows


_QUEUE_STATUS_MARKS = {
    "pending": " ",
    "running": "▶",
    "succeeded": "✓",
    "failed": "✗",
    "cancelled": "!",
    "skipped": "-",
}
_QUEUE_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "skipped"})


def _format_batch_queue_tg_lines(
    items: list[str],
    statuses: list[str],
    durations: list[str],
    *,
    overall: str = "running",
    max_items: int = 25,
) -> list[str]:
    total = len(items)
    done_count = sum(1 for st in statuses if st == "succeeded")
    running_idx = next((i + 1 for i, st in enumerate(statuses) if st == "running"), 0)
    if overall == "running" and running_idx:
        heading = f"📋 <b>Queue ({running_idx}/{total}):</b>"
    elif overall == "succeeded":
        heading = f"📋 <b>Queue ({total}/{total} done):</b>"
    else:
        heading = f"📋 <b>Queue ({done_count}/{total} done):</b>"

    lines = [heading]
    for idx, item in enumerate(items[:max_items], start=1):
        st = statuses[idx - 1] if idx - 1 < len(statuses) else "pending"
        dur = durations[idx - 1] if idx - 1 < len(durations) else ""
        mark = _QUEUE_STATUS_MARKS.get(st, " ")
        suffix_parts: list[str] = []
        if st in ("cancelled", "skipped"):
            suffix_parts.append(st)
        if dur:
            suffix_parts.append(dur)
        suffix = f" ({', '.join(suffix_parts)})" if suffix_parts else ""
        lines.append(f"<code>  [{mark}] {idx}. {html.escape(str(item))}{html.escape(suffix)}</code>")
    if total > max_items:
        lines.append(f"<code>  ... +{total - max_items} more</code>")
    return lines


def _render_batch_queue_message(state: dict) -> str:
    overall = str(state.get("overall") or "running")
    target_desc = str(state.get("target_desc") or "")
    variant = str(state.get("variant") or "")
    work_dir = str(state.get("work_dir") or "")
    disk_name = str(state.get("disk") or "")
    mode = str(state.get("mode") or "")
    base_repo = str(state.get("base_repo") or "")
    manifest = str(state.get("manifest") or "")
    items = [str(x) for x in (state.get("items") or [])]
    statuses = [str(x) for x in (state.get("statuses") or [])]
    durations = [str(x) for x in (state.get("durations") or [])]
    option_rows = [
        (str(pair[0]), str(pair[1]))
        for pair in (state.get("option_rows") or [])
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    ]
    res_lines = [str(rl) for rl in (state.get("res_lines") or [])]
    started_at = str(state.get("started_at") or _format_timestamp())

    tg_lines = [
        "🚀 <b>BUILD STARTED</b>",
        "━━━━━━━━━━━━━━━━━━",
        *_format_target_block_tg(
            target_desc,
            variant=variant,
            work_dir=work_dir,
            disk=disk_name,
            mode=mode,
            base_repo=base_repo,
            manifest=manifest,
        ),
        *_format_batch_queue_tg_lines(items, statuses, durations, overall=overall),
    ]
    if option_rows:
        opt_width = max(len(k) for k, _ in option_rows)
        tg_lines.append("🎛 <b>Options:</b>")
        for opt_k, opt_v in option_rows:
            tg_lines.append(f"<code>  {html.escape(f'{opt_k:<{opt_width}} : {opt_v}')}</code>")
    if res_lines:
        tg_lines.append("📊 <b>Resources:</b>")
        tg_lines.extend(f"<code>{html.escape(rl)}</code>" for rl in res_lines)
    tg_lines.append(f"🕒 <b>Started:</b> {html.escape(started_at)}")
    return "\n".join(tg_lines)


def update_batch_queue(
    batch_index: int | None = None,
    status: str = "running",
    *,
    duration_secs: float | None = None,
    finalize: bool = False,
) -> bool:
    """Edit the single bulk-build queue message in-place as queued targets run and complete."""
    _load_runtime_env()
    state = load_batch_queue_state()
    if not state:
        return False
    items = [str(x) for x in state.get("items") or []]
    if not items:
        return False
    if state.get("overall", "running") != "running":
        return False

    statuses = [str(x) for x in (state.get("statuses") or [])]
    durations = [str(x) for x in (state.get("durations") or [])]
    while len(statuses) < len(items):
        statuses.append("pending")
    while len(durations) < len(items):
        durations.append("")

    idx0 = (batch_index - 1) if (batch_index is not None and 1 <= batch_index <= len(items)) else None
    if idx0 is None and status in ("failed", "cancelled", "succeeded"):
        idx0 = next((i for i, st in enumerate(statuses) if st == "running"), None)
        if idx0 is None and status == "cancelled":
            idx0 = next((i for i, st in enumerate(statuses) if st == "pending"), None)

    if idx0 is not None:
        if status == "running":
            for i, st in enumerate(statuses):
                if i != idx0 and st == "running":
                    statuses[i] = "succeeded"
        statuses[idx0] = status
        if duration_secs is not None and duration_secs >= 0:
            durations[idx0] = _format_duration(duration_secs)

    overall = "running"
    if status == "failed" or any(st == "failed" for st in statuses):
        overall = "failed"
    elif status == "cancelled" or any(st == "cancelled" for st in statuses):
        overall = "cancelled"
    elif finalize or all(st in _QUEUE_TERMINAL_STATUSES for st in statuses):
        overall = "succeeded" if all(st == "succeeded" for st in statuses) else (
            "failed" if any(st == "failed" for st in statuses) else "cancelled"
        )

    if overall != "running":
        for i, st in enumerate(statuses):
            if st in ("pending", "running"):
                statuses[i] = "skipped"

    state["statuses"] = statuses
    state["durations"] = durations
    state["overall"] = overall
    _save_batch_queue_state(state)

    tracked = _valid_tracked_tg(state.get("tracked") if isinstance(state.get("tracked"), dict) else {})
    ok = False
    if _has_telegram() and tracked:
        msg_html = _render_batch_queue_message(state)
        ok = True
        for chat_id, msg_id in list(tracked.items()):
            edited, _, _ = edit_telegram_message(chat_id, msg_id, msg_html, retry_on_429=True)
            if not edited:
                ok = False

    if overall != "running":
        clear_batch_queue_state()
    return ok


def notify_build_start(
    target_desc: str,
    *,
    variant: str = "",
    work_dir: str = "",
    auto_shutdown: bool | None = None,
    sf_upload: bool | None = None,
    gofile_upload: bool | None = None,
    clean_workspace: bool | None = None,
    batch_info: str = "",
    batch_items: list[str] | None = None,
    disk: str = "",
    mode: str = "",
    base_repo: str = "",
    manifest: str = "",
) -> dict[str, bool]:
    """Send formatted build-started (or tracked bulk queue) notification to Telegram and Discord."""
    _load_runtime_env()
    clear_tg_progress_state()
    clear_cancel_notify_marker()
    disk_name = (disk or os.environ.get("GCP_BUILD_DISK", "")).strip()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        print(
            ">>> [NOTIFY] No Telegram or Discord credentials loaded in this VM; "
            "check ~/.build_env and sync the env file if needed.",
            flush=True,
        )
        return {"telegram": False, "discord": False}
    if not has_dc:
        print(
            ">>> [NOTIFY] Discord is disabled: DISCORD_WEBHOOK_URL is not set in this VM's environment "
            "(sync the env file to ~/.build_env).",
            flush=True,
        )

    host = socket.gethostname()
    parsed = _parse_target_details(target_desc)
    is_bulk = bool(batch_items and len(batch_items) > 1)
    suffix = "" if is_bulk else (f" {batch_info}" if batch_info else "")
    started_at = _format_timestamp()

    option_rows = resolve_build_option_rows(
        auto_shutdown=auto_shutdown,
        sf_upload=sf_upload,
        gofile_upload=gofile_upload,
        clean_workspace=clean_workspace,
        kernel_only=bool(parsed.get("kernel_only")),
    )

    if is_bulk:
        items_clean = [str(x) for x in (batch_items or [])]
        res_lines = _vm_telemetry_lines(active_work_dir=work_dir)
        queue_state = {
            "target_desc": target_desc,
            "variant": variant,
            "work_dir": work_dir,
            "disk": disk_name,
            "mode": mode,
            "base_repo": base_repo,
            "manifest": manifest,
            "option_rows": [[k, v] for k, v in option_rows],
            "res_lines": res_lines,
            "items": items_clean,
            "statuses": ["running"] + ["pending"] * (len(items_clean) - 1),
            "durations": [""] * len(items_clean),
            "overall": "running",
            "started_at": started_at,
            "tracked": {},
        }
        tg_msg = _render_batch_queue_message(queue_state)
        tracked_map = send_telegram_tracked(tg_msg) if has_tg else {}
        if tracked_map:
            queue_state["tracked"] = tracked_map
            _save_batch_queue_state(queue_state)
        tg_ok = bool(tracked_map)
    else:
        header = f"🚀 <b>BUILD STARTED{html.escape(suffix)}</b>"
        tg_lines = [
            header,
            "━━━━━━━━━━━━━━━━━━",
            *_format_target_block_tg(
                target_desc,
                variant=variant,
                work_dir=work_dir,
                disk=disk_name,
                mode=mode,
                base_repo=base_repo,
                manifest=manifest,
            ),
        ]
        if batch_items:
            tg_lines.append(f"📋 <b>Queue ({len(batch_items)}):</b>")
            for idx, item in enumerate(batch_items[:12], start=1):
                tg_lines.append(f"<code>  {idx}. {html.escape(item)}</code>")
            if len(batch_items) > 12:
                tg_lines.append(f"<code>  ... +{len(batch_items) - 12} more</code>")
        if option_rows:
            opt_width = max(len(k) for k, _ in option_rows)
            tg_lines.append("🎛 <b>Options:</b>")
            for opt_k, opt_v in option_rows:
                tg_lines.append(f"<code>  {html.escape(f'{opt_k:<{opt_width}} : {opt_v}')}</code>")
        res_lines = _vm_telemetry_lines(active_work_dir=work_dir)
        if res_lines:
            tg_lines.append("📊 <b>Resources:</b>")
            tg_lines.extend(f"<code>{html.escape(rl)}</code>" for rl in res_lines)
        tg_lines.append(f"🕒 <b>Started:</b> {started_at}")
        tg_ok = send_telegram("\n".join(tg_lines)) if has_tg else False

    telem = _vm_telemetry_summary(active_work_dir=work_dir)
    dc_fields = [{"name": "VM", "value": f"`{host}`", "inline": True}]
    if disk_name:
        dc_fields.append({"name": "Disk", "value": f"`{disk_name}`", "inline": True})
    if parsed["target"]:
        dc_fields.append({"name": "Target", "value": f"`{parsed['target']}`", "inline": True})
    if parsed["device"]:
        dc_fields.append({"name": "Device", "value": f"`{parsed['device']}`", "inline": True})
    if variant:
        dc_fields.append({"name": "Variant", "value": f"`{variant}`", "inline": True})
    if mode:
        dc_fields.append({"name": "Mode", "value": f"`{mode}`", "inline": False})
    if base_repo:
        dc_fields.append({"name": "Base Repo", "value": f"`{base_repo}`", "inline": False})
    if manifest:
        dc_fields.append({"name": "Manifest", "value": f"`{manifest}`", "inline": False})
    if is_bulk and batch_items:
        queue_block = "\n".join(f"{i}. {item}" for i, item in enumerate(batch_items[:25], start=1))
        if len(batch_items) > 25:
            queue_block += f"\n... +{len(batch_items) - 25} more"
        dc_fields.append({"name": f"Queue ({len(batch_items)})", "value": f"```\n{queue_block}\n```", "inline": False})
    if option_rows:
        opt_width = max(len(k) for k, _ in option_rows)
        opt_block = "\n".join(f"{k:<{opt_width}} : {v}" for k, v in option_rows)
        dc_fields.append({"name": "Options", "value": f"```\n{opt_block}\n```", "inline": False})
    if telem:
        dc_fields.append({"name": "Resources", "value": f"`{telem}`", "inline": False})

    return {
        "telegram": tg_ok,
        "discord": send_discord(f"🚀 Build Started{suffix}", f"Command: `{target_desc}`", color=0x5865F2, fields=dc_fields, footer=f"VM: {host}") if has_dc else False,
    }


def notify_build_progress(
    target_desc: str,
    *,
    stage: str,
    stage_key: str = "",
    subphase: str = "",
    pct: float | int | None = None,
    tasks: str = "",
    upload_rows: list[dict] | None = None,
    elapsed_secs: float | None = None,
    stage_elapsed_secs: float | None = None,
    stage_durations: dict[str, float] | None = None,
    preset_stages: dict[str, str] | None = None,
    work_dir: str = "",
    batch_info: str = "",
    tracked_tg: dict[str, int] | None = None,
    send_discord_milestone: bool = False,
) -> dict[str, int]:
    """Create or in-place edit a Telegram live progress card (progress details, stage timers, resources)."""
    _load_runtime_env()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        return tracked_tg or {}

    host_key, host = _host_label()
    parsed = _parse_target_details(target_desc)
    live_durs = dict(stage_durations or {})
    if stage_key and stage_elapsed_secs is not None:
        live_durs[stage_key] = live_durs.get(stage_key, 0.0) + stage_elapsed_secs
    wait_secs = float(live_durs.get("wait") or 0.0)
    wait_str = _format_duration(wait_secs) if wait_secs >= 1.0 else ""
    active_elapsed = max(0.0, elapsed_secs - wait_secs) if elapsed_secs is not None else None
    dur_str = _format_duration(active_elapsed) or "0s"
    batch_suffix = f" {batch_info}" if batch_info else ""
    in_progress_title = (
        "BUILD WAITING"
        if stage_key == "wait"
        else ("UPLOAD IN PROGRESS" if parsed["build_type"] == "upload" else "BUILD IN PROGRESS")
    )

    tg_lines = [
        f"⏳ <b>{in_progress_title}{html.escape(batch_suffix)}</b>",
        "━━━━━━━━━━━━━━━━",
        f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
    ]
    label = _target_display_label(target_desc, parsed=parsed)
    tg_lines.append(f"📦 <b>Target:</b> <code>{html.escape(label)}</code>")

    progress_lines = _render_progress_lines(
        stage_key=stage_key,
        subphase=subphase,
        pct=pct,
        tasks=tasks,
        upload_rows=upload_rows,
    )
    if progress_lines:
        tg_lines.append("")
        tg_lines.extend(f"📈 <code>{html.escape(pl)}</code>" for pl in progress_lines)
    else:
        tg_lines.append("")

    tg_lines.append(f"⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
    if wait_str:
        tg_lines.append(f"⏸ <b>Wait:</b> <code>{html.escape(wait_str)}</code>")

    stage_rows = _render_stage_pipeline(
        parsed["build_type"],
        stage_key,
        target_desc=target_desc,
        pct=pct,
        stage_durations=live_durs,
        preset_stages=preset_stages,
    )
    if stage_rows:
        tg_lines.append("\n🧭 <b>Build Stages:</b>")
        tg_lines.extend(f"<code>{html.escape(row)}</code>" for row in stage_rows)

    res_lines = _vm_telemetry_lines(active_work_dir=work_dir)
    telem = _vm_telemetry_summary(active_work_dir=work_dir)
    if res_lines:
        tg_lines.append("\n📊 <b>Resources:</b>")
        tg_lines.extend(f"<code>{html.escape(rl)}</code>" for rl in res_lines)
    tg_lines.append(f"🕒 <i>Updated {_format_timestamp()}</i>")
    msg_html = "\n".join(tg_lines)

    result_map = dict(tracked_tg or {})
    if has_tg:
        if not result_map:
            result_map = send_telegram_tracked(msg_html)
        else:
            for chat_id, msg_id in list(result_map.items()):
                ok, missing, retry_after = edit_telegram_message(chat_id, msg_id, msg_html)
                if missing:
                    new_map = send_telegram_tracked(msg_html)
                    if new_map:
                        result_map.update(new_map)
                    break
                if retry_after > 0:
                    result_map["_retry_until"] = time.monotonic() + retry_after
                    break
        save_tg_progress_state(target_desc, result_map)

    if has_dc and send_discord_milestone:
        dc_fields = [
            {"name": "Stage", "value": f"{stage}" + (f" ({subphase})" if subphase else ""), "inline": True},
            {"name": "Elapsed", "value": f"`{dur_str}`", "inline": True},
        ]
        if wait_str:
            dc_fields.append({"name": "Wait", "value": f"`{wait_str}`", "inline": True})
        if progress_lines:
            dc_fields.append({"name": "Progress", "value": "\n".join(f"`{pl}`" for pl in progress_lines), "inline": False})
        if stage_rows:
            dc_fields.append({"name": "Build Stages", "value": "```\n" + "\n".join(stage_rows) + "\n```", "inline": False})
        dc_title = (
            "⏳ Build Waiting"
            if stage_key == "wait"
            else ("⏳ Upload Progress" if parsed["build_type"] == "upload" else "⏳ Build Progress")
        )
        send_discord(f"{dc_title}{batch_suffix}: {label}", telem or host, color=0x3498DB, fields=dc_fields, footer=f"VM: {host}")

    return result_map


class BuildProgressReporter:
    """Event-driven daemon that tracks stage transitions & Soong sub-stages and updates Telegram immediately."""

    def __init__(
        self,
        target_desc: str,
        start_monotonic: float,
        *,
        work_dir: str = "",
        batch_info: str = "",
        preset_stages: dict[str, str] | None = None,
        poll_secs: float = 0.5,
        heartbeat_secs: float = 12.0,
        pct_step: int = 1,
    ) -> None:
        self.target_desc = target_desc
        self.start_monotonic = start_monotonic
        self.work_dir = work_dir
        self.batch_info = batch_info
        self.preset_stages = dict(preset_stages or {})
        self.poll_secs = poll_secs
        self.heartbeat_secs = heartbeat_secs
        self.pct_step = pct_step
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._update_lock = threading.Lock()
        self._tracked_tg: dict[str, int] = {}
        self.stage_durations: dict[str, float] = {}
        self._stage_started_at: float = start_monotonic
        self._active_stage_key: str = ""
        self._stage_label: str = "Preparing Build"
        self._subphase: str = ""
        self._build_type = _parse_target_details(target_desc)["build_type"]
        self._pipeline_keys = [k for k, _ in _stage_pipeline_for(self._build_type, target_desc)]
        self._event_cursor: int = 0
        self._initial_offsets: dict[str, int] = {}
        for pp in _discover_log_paths(include_failed=False):
            try:
                self._initial_offsets[str(pp)] = pp.stat().st_size
            except OSError:
                pass
        self._log_path: Path | None = None
        self._log_offset: int = 0
        self._cur_pct: float | int | None = None
        self._cur_tasks: str = ""
        self._compile_locked: bool = False
        self._package_locked: bool = False
        self._soong_build_entered: bool = False
        self.last_stage_key: str = ""
        clear_stage_events()
        clear_upload_progress()

    def _record_stage_transition(self, stage_key: str, now: float, label: str = "") -> None:
        self.last_stage_key = stage_key
        if stage_key == self._active_stage_key:
            if label:
                self._stage_label = label
            return
        if self._active_stage_key:
            delta = max(0.0, now - self._stage_started_at)
            self.stage_durations[self._active_stage_key] = self.stage_durations.get(self._active_stage_key, 0.0) + delta
            self._stage_started_at = now
        self._active_stage_key = stage_key
        if label:
            self._stage_label = label

    def _consume_stage_events(self) -> None:
        events, next_cursor = _pop_stage_events(self._event_cursor)
        self._event_cursor = next_cursor
        for ev_ts, ev_key, ev_label in events:
            mapped_key = ev_key
            new_subphase = ""
            nested_port_rom_base = self._build_type == "port_rom" and (
                ev_key in ("init", "clean", "sync", "config", "compile")
                or (ev_key == "patch" and not ev_label.startswith("Patch & Repack OEM"))
            )
            if nested_port_rom_base:
                mapped_key = "base"
                new_subphase = ev_label or ev_key.replace("_", " ").title()
                ev_label = "Prepare Base ROM"
            elif ev_key == "compile" and "config" in self._pipeline_keys:
                mapped_key = "config"
                ev_label = "Configure Soong"
                new_subphase = "Lunch"
                self._compile_locked = False
                self._package_locked = False
                self._soong_build_entered = False
            else:
                if ev_key in ("config", "package"):
                    self._package_locked = ev_key == "package"
                    if ev_key == "config":
                        self._compile_locked = False
                        self._soong_build_entered = False
                elif ev_key != "compile" and ev_key != "wait":
                    self._compile_locked = False
                    self._package_locked = False
                    self._soong_build_entered = False
                new_subphase = _default_stage_subphase(ev_key, ev_label, build_type=self._build_type)
            if mapped_key != self._active_stage_key:
                self._cur_pct = None
                self._cur_tasks = ""
                self._subphase = new_subphase
            elif new_subphase:
                self._subphase = new_subphase
            self._record_stage_transition(mapped_key, ev_ts, ev_label)

    def _poll_log_incremental(self, now: float) -> None:
        env_log = os.environ.get("GCP_BUILD_LOG", "").strip()
        if env_log:
            cand = Path(env_log)
            if not (cand.is_file() and cand.stat().st_size > 0):
                return
            newest = cand
        else:
            existing = [p for p in _discover_log_paths(include_failed=False) if p.stat().st_size > 0]
            if not existing:
                return
            newest = max(existing, key=lambda p: p.stat().st_mtime)
        try:
            size = newest.stat().st_size
            if self._log_path != newest:
                was_unset = self._log_path is None
                self._log_path = newest
                self._log_offset = min(size, self._initial_offsets.get(str(newest), 0)) if was_unset else 0
            elif size < self._log_offset:
                self._log_offset = 0
            if size == self._log_offset:
                return
            with newest.open("rb") as fh:
                fh.seek(self._log_offset)
                chunk = fh.read()
                self._log_offset += len(chunk)
        except OSError:
            return

        raw = chunk.decode("utf-8", errors="replace").replace("\r", "\n")
        for line in raw.splitlines():
            ln = strip_ansi(line).strip()
            if not ln:
                continue
            low = ln.lower()

            m_stage_ln = _STAGE_KEY_RE.search(ln)
            if m_stage_ln and m_stage_ln.group(1).lower() == "config":
                self._compile_locked = False
                self._soong_build_entered = False
                self._record_stage_transition("config", now, "Configure Soong")
                self._subphase = "Installclean" if "installclean" in m_stage_ln.group(2).lower() else "Bootstrap"
                self._cur_pct = None
                self._cur_tasks = ""
                continue

            if ln == _SOONG_FINAL_BUILD_MARKER:
                self._soong_build_entered = True
                if self._active_stage_key == "config" and not self._compile_locked:
                    self._subphase = "Bootstrap"
                    self._cur_pct = None
                    self._cur_tasks = ""
                continue

            m_pass = _PASS_BANNER_RE.match(ln)
            if m_pass and self._active_stage_key in ("config", "compile"):
                self._compile_locked = True
                self._record_stage_transition("compile", now, "Compile ROM")
                self._subphase = m_pass.group(1)
                self._cur_pct = None
                self._cur_tasks = ""
                continue

            if _BUILD_DONE_RE.match(ln) and self._active_stage_key == "compile" and not self._package_locked:
                self._subphase = "Finalizing"
                self._cur_pct = None
                self._cur_tasks = ""
                continue

            if self._active_stage_key == "config" and not self._compile_locked and _STARTING_NINJA_RE.match(low):
                if self._soong_build_entered or self._subphase not in ("Lunch", "Installclean"):
                    self._compile_locked = True
                    self._record_stage_transition("compile", now, "Compile ROM")
                    self._subphase = "Compiling"
                    self._cur_pct = None
                    self._cur_tasks = ""
                continue

            m_ninja = _NINJA_PROGRESS_RE.match(ln)
            if m_ninja and self._active_stage_key != "rootfs":
                pct_val = int(m_ninja.group(1))
                done_n, total_n = int(m_ninja.group(2)), int(m_ninja.group(3))
                self._cur_tasks = f"{done_n}/{total_n}"
                desc_low = m_ninja.group(4).lower()
                soong_phase = _classify_soong_phase(desc_low)
                if self._active_stage_key == "config" and not self._compile_locked:
                    self._subphase = soong_phase or self._subphase or "Bootstrap"
                    self._cur_pct = pct_val
                elif self._package_locked:
                    self._cur_pct = pct_val
                    ota_hit = _classify_ota_line(desc_low)
                    if ota_hit and ota_hit[0] == "package":
                        self._subphase = ota_hit[1]
                elif self._active_stage_key == "base":
                    self._subphase = soong_phase or "Compiling"
                    self._cur_pct = pct_val
                elif not self._compile_locked and soong_phase and self._active_stage_key in ("", "init", "sync", "patch"):
                    self._record_stage_transition("config", now, "Configure Soong")
                    self._subphase = soong_phase
                    self._cur_pct = pct_val
                elif self._active_stage_key in ("", "init", "sync", "patch", "compile"):
                    self._compile_locked = True
                    ota_hit = _classify_ota_line(desc_low) if "package" in self._pipeline_keys else None
                    if ota_hit and ota_hit[0] == "package":
                        self._package_locked = True
                        self._record_stage_transition("package", now, "Package OTA")
                        self._subphase = ota_hit[1]
                    else:
                        self._record_stage_transition("compile", now, "Compile ROM")
                        self._subphase = ota_hit[1] if ota_hit else "Compiling"
                    self._cur_pct = pct_val
                continue

            if self._active_stage_key in ("config",) and not self._compile_locked:
                if "installclean" in low:
                    if self._subphase != "Installclean":
                        self._cur_pct = None
                        self._cur_tasks = ""
                    self._subphase = "Installclean"
                    continue
                soong_phase = _classify_soong_phase(low)
                if soong_phase:
                    if soong_phase != self._subphase:
                        self._cur_pct = None
                        self._cur_tasks = ""
                    self._subphase = soong_phase
                    continue

            if "package" in self._pipeline_keys and (self._compile_locked or self._active_stage_key in ("compile", "package")):
                ota_hit = _classify_ota_line(low)
                if ota_hit:
                    if ota_hit[0] == "package":
                        self._package_locked = True
                        self._record_stage_transition("package", now, "Package OTA")
                        self._subphase = ota_hit[1]
                    elif not self._package_locked:
                        self._subphase = ota_hit[1]
                    continue

            m_sync = _REPO_SYNC_PCT_RE.search(ln)
            if m_sync and self._active_stage_key in ("", "init", "sync", "base"):
                if self._active_stage_key != "base":
                    self._record_stage_transition("sync", now, "Sync Sources")
                self._subphase = m_sync.group(1).capitalize()
                self._cur_pct = int(m_sync.group(2))
                self._cur_tasks = f"{m_sync.group(3)}/{m_sync.group(4)}"
                continue

            m_clean = _CLEAN_PROGRESS_RE.search(ln)
            if m_clean and self._active_stage_key in ("", "clean"):
                self._record_stage_transition("clean", now, "Clean Sources")
                done_n, tot_n = int(m_clean.group(1)), int(m_clean.group(2))
                self._subphase = "Checking"
                self._cur_pct = (done_n * 100) // tot_n if tot_n > 0 else None
                self._cur_tasks = f"{done_n}/{tot_n}"
                continue

            m_patch = _PATCH_PROGRESS_RE.search(ln)
            if m_patch and self._active_stage_key in ("", "patch"):
                self._record_stage_transition("patch", now, "Apply Patches")
                done_n, tot_n = int(m_patch.group(1)), int(m_patch.group(2))
                self._subphase = "Applying"
                self._cur_pct = (done_n * 100) // tot_n if tot_n > 0 else None
                self._cur_tasks = f"{done_n}/{tot_n}"
                continue

            m_git = _GIT_PROGRESS_RE.search(ln)
            if m_git and self._active_stage_key in ("", "init", "sync", "donor", "base"):
                self._subphase = m_git.group(1).split()[0].capitalize()
                self._cur_pct = int(m_git.group(2))
                self._cur_tasks = f"{m_git.group(3)}/{m_git.group(4)}"
                continue

            m_kcfg = _KERNEL_CFG_RE.search(ln)
            if m_kcfg and self._active_stage_key == "compile":
                self._subphase = _format_kernel_cfg_subphase(m_kcfg.group(1))
                continue

            if _KERNEL_COMPILE_RE.search(ln) and self._active_stage_key == "compile":
                self._subphase = "Compiling"
                continue

            if self._active_stage_key == "rootfs":
                rf_hit = _classify_rootfs_line(ln, self._subphase)
                if rf_hit:
                    self._subphase, self._cur_pct, self._cur_tasks = rf_hit
                continue

            m_ak3 = _AK3_PKG_RE.search(ln)
            if m_ak3 and self._active_stage_key == "package":
                self._subphase = _format_package_subphase(m_ak3.group(1))
                continue

            if self._active_stage_key == "package" and _LINUX_PKG_RE.search(ln):
                self._subphase = "Archive ZIP"
                continue

    def start(self) -> None:
        _load_runtime_env()
        clear_tg_progress_state()
        clear_cancel_notify_marker()
        if not (_has_telegram() or _has_discord()):
            return
        self._thread = threading.Thread(target=self._run, name="build-progress-notify", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        _STAGE_WAKE_EVENT.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        # Wait for any in-flight progress edit to finish so it cannot overwrite the
        # final cancelled/result card after stop() returns.
        with self._update_lock:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._consume_stage_events()
        # Include progress written between the last poll and process exit.
        if self._thread and not self._thread.is_alive():
            try:
                self._poll_log_incremental(time.monotonic())
            except OSError:
                pass  # The log may have been rotated during shutdown.
        if self._active_stage_key:
            now = time.monotonic()
            delta = max(0.0, now - self._stage_started_at)
            self.stage_durations[self._active_stage_key] = self.stage_durations.get(self._active_stage_key, 0.0) + delta
            self.last_stage_key = self._active_stage_key
            self._active_stage_key = ""

    @property
    def last_progress_lines(self) -> list[str]:
        return _render_progress_lines(
            stage_key=self.last_stage_key,
            subphase=self._subphase or self._stage_label,
            pct=self._cur_pct,
            tasks=self._cur_tasks,
            upload_rows=read_upload_progress() if self.last_stage_key == "upload" else None,
        )

    @property
    def tracked_tg_ids(self) -> dict[str, int]:
        """Return valid `{chat_id: message_id}` entries for final in-place result edit."""
        if not isinstance(self._tracked_tg, dict):
            return {}
        return {
            str(k): int(v)
            for k, v in self._tracked_tg.items()
            if not str(k).startswith("_") and isinstance(v, int)
        }

    def _run(self) -> None:
        last_stage_key = ""
        last_subphase = ""
        last_pct_bucket = -1
        last_dc_quarter = 0
        last_sent_at = 0.0
        last_upload_sig = ""
        has_group_chat = any(cid.startswith("-") for cid in _telegram_chat_ids())
        min_pct_gap = (
            TELEGRAM_PROGRESS_MIN_GAP_GROUP_SECS
            if has_group_chat
            else TELEGRAM_PROGRESS_MIN_GAP_PRIVATE_SECS
        )

        # Wake immediately on first stage announcement (max 1.5s wait)
        _STAGE_WAKE_EVENT.wait(timeout=1.5)
        while not self._stop.is_set():
            _STAGE_WAKE_EVENT.clear()
            now = time.monotonic()
            self._consume_stage_events()
            self._poll_log_incremental(now)
            if not self._active_stage_key:
                first_key = "init" if "init" in self._pipeline_keys else self._pipeline_keys[0]
                self._record_stage_transition(first_key, now, "Preparing Build")

            stage_key = self._active_stage_key
            subphase = self._subphase
            stage = self._stage_label
            pct = self._cur_pct
            upload_rows = read_upload_progress() if stage_key == "upload" else []
            upload_sig = ""
            if stage_key == "upload" and upload_rows:
                tot_b = sum(int(r.get("total_bytes") or 0) for r in upload_rows)
                done_b = sum(int(r.get("done_bytes") or 0) for r in upload_rows)
                pct = round(min(100.0, (done_b / tot_b) * 100.0), 1) if tot_b > 0 else 0.0
                upload_sig = "|".join(
                    f"{r.get('provider')}:{int(r.get('done_bytes') or 0) // 1048576}:{r.get('done_files')}:{r.get('status')}"
                    for r in upload_rows
                )

            stage_elapsed = max(0.0, now - self._stage_started_at)

            pct_bucket = int(float(pct) // self.pct_step) if pct is not None else -1
            stage_changed = stage_key != last_stage_key
            subphase_changed = subphase != last_subphase
            upload_changed = stage_key == "upload" and bool(upload_sig) and upload_sig != last_upload_sig
            if stage_changed or subphase_changed:
                last_pct_bucket = -1
            if stage_changed:
                last_dc_quarter = 0
                last_upload_sig = ""
            pct_jumped = pct is not None and (pct_bucket > last_pct_bucket or (pct > 0 and last_pct_bucket < 0))
            heartbeat_due = (now - last_sent_at) >= self.heartbeat_secs
            since_last = now - last_sent_at
            retry_until = float(self._tracked_tg.get("_retry_until", 0.0) or 0.0) if isinstance(self._tracked_tg, dict) else 0.0

            if now < retry_until:
                need_update = False
            elif stage_changed or heartbeat_due:
                need_update = True
            elif subphase_changed and since_last >= TELEGRAM_SUBPHASE_MIN_GAP_SECS:
                need_update = True
            elif (pct_jumped or upload_changed) and since_last >= min_pct_gap:
                need_update = True
            else:
                need_update = False
            if need_update:
                with self._update_lock:
                    if self._stop.is_set():
                        break
                    cur_dc_quarter = int(float(pct) // 25) if pct is not None else -1
                    dc_milestone = stage_changed or (pct is not None and pct > 0 and cur_dc_quarter > last_dc_quarter)
                    tg_ids = {k: v for k, v in self._tracked_tg.items() if not str(k).startswith("_")} if isinstance(self._tracked_tg, dict) else {}
                    self._tracked_tg = notify_build_progress(
                        self.target_desc,
                        stage=stage,
                        stage_key=stage_key,
                        subphase=subphase,
                        pct=pct,
                        tasks=self._cur_tasks,
                        upload_rows=upload_rows,
                        elapsed_secs=now - self.start_monotonic,
                        stage_elapsed_secs=stage_elapsed,
                        stage_durations=self.stage_durations,
                        preset_stages=self.preset_stages,
                        work_dir=self.work_dir,
                        batch_info=self.batch_info,
                        tracked_tg=tg_ids,
                        send_discord_milestone=dc_milestone,
                    )
                    last_stage_key = stage_key
                    last_subphase = subphase
                    last_upload_sig = upload_sig
                    if pct_bucket > last_pct_bucket:
                        last_pct_bucket = pct_bucket
                    if cur_dc_quarter > last_dc_quarter:
                        last_dc_quarter = cur_dc_quarter
                    last_sent_at = time.monotonic()

            _STAGE_WAKE_EVENT.wait(timeout=self.poll_secs)


def notify_build_result(
    successes: list[str],
    failures: list[str],
    upload_links: list[str] | None = None,
    *,
    upload_failures: list[dict] | None = None,
    cancelled: bool = False,
    duration_secs: float | None = None,
    stage_durations: dict[str, float] | None = None,
    preset_stages: dict[str, str] | None = None,
    target_desc: str = "",
    stage_key: str = "",
    progress_lines: list[str] | None = None,
    variant: str = "",
    work_dir: str = "",
    batch_info: str = "",
    tracked_tg: dict[str, int] | None = None,
) -> dict[str, bool]:
    """Update live progress into Success/Failed (stages only on failure) and send Links or Error Log separately."""
    _load_runtime_env()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        if cancelled:
            clear_tg_progress_state()
            mark_cancel_notified()
        return {"telegram": False, "discord": False}

    target_desc, tracked_tg = _resolve_final_tg(
        target_desc, tracked_tg, placeholder_target_desc="Manually stopped build",
    )
    host_key, host = _host_label()
    parsed = _parse_target_details(target_desc)
    target_label = _target_display_label(target_desc, parsed=parsed)
    wait_secs = float((stage_durations or {}).get("wait") or 0.0)
    wait_str = _format_duration(wait_secs) if wait_secs >= 1.0 else ""
    dur_str = _format_duration(max(0.0, duration_secs - wait_secs)) if duration_secs is not None else ""
    links = _clean_links(upload_links)
    failed_uploads = list(upload_failures) if upload_failures is not None else read_upload_failures()
    batch_suffix = f" {batch_info}" if batch_info else ""

    if cancelled:
        status_title, emoji, color, time_word = f"BUILD CANCELLED{batch_suffix}", "🛑", 0xFAA61A, "Cancelled"
    elif failures and successes:
        status_title, emoji, color, time_word = f"BUILD FINISHED WITH ERRORS{batch_suffix}", "⚠️", 0xFEE75C, "Finished"
    elif failures:
        status_title, emoji, color, time_word = f"BUILD FAILED{batch_suffix}", "❌", 0xED4245, "Failed"
    else:
        status_title, emoji, color, time_word = f"BUILD SUCCEEDED{batch_suffix}", "✅", 0x57F287, "Completed"

    # Build Stages are shown ONLY on Progress and Failed messages (not on Build Success).
    stage_rows: list[str] = []
    if failures and target_desc and not target_desc.startswith("upload "):
        resolved_stage_key = stage_key
        if progress_lines is None:
            snap = _parse_log_snapshot()
            resolved_stage_key = stage_key or snap["stage_key"]
            if resolved_stage_key == snap["stage_key"]:
                progress_lines = _render_progress_lines(
                    stage_key=resolved_stage_key,
                    subphase=snap["subphase"] or snap["stage"],
                    pct=snap["pct"],
                    tasks=snap["tasks"],
                )
        stage_rows = _render_stage_pipeline(
            parsed["build_type"],
            resolved_stage_key or "init",
            target_desc=target_desc,
            stage_durations=stage_durations,
            preset_stages=preset_stages,
            failed=True,
            succeeded=False,
        )

    tg_lines = [
        f"{emoji} <b>{html.escape(status_title)}</b>",
        "━━━━━━━━━━━━━━━━",
        f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
        f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>",
    ]
    if variant:
        tg_lines.append(f"⚙️ <b>Variant:</b> <code>{html.escape(variant)}</code>")
    if failures and progress_lines:
        # Never show a misleading 100% progress bar on a failed non-upload step
        # (e.g. when Ninja hit 100% before a final command or post-build step failed).
        if not target_desc.startswith("upload "):
            cleaned_lines: list[str] = []
            for line in progress_lines:
                if " MB/" in line:
                    cleaned_lines.append(line)
                elif re.search(r":\s*\[[^\]]+\]\s*100(?:\.0+)?%", line):
                    cleaned_lines.append(re.sub(r":\s*\[[^\]]+\]\s*100(?:\.0+)?%", "", line) + " (failed)")
                elif "[" not in line and not line.endswith("(failed)"):
                    cleaned_lines.append(f"{line} (failed)")
                else:
                    cleaned_lines.append(line)
            progress_lines = cleaned_lines
        tg_lines.append("")
        tg_lines.extend(f"📈 <code>{html.escape(line)}</code>" for line in progress_lines)
    if dur_str:
        tg_lines.append(f"\n⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
    if wait_str:
        tg_lines.append(f"⏸ <b>Wait:</b> <code>{html.escape(wait_str)}</code>")
    if stage_rows:
        tg_lines.append("\n🧭 <b>Build Stages:</b>")
        tg_lines.extend(f"<code>{html.escape(row)}</code>" for row in stage_rows)

    if successes and failures:
        tg_lines.append("\n<b>✅ Succeeded:</b>")
        tg_lines.extend(f"  • {html.escape(item)}" for item in successes)
    if failures and (successes or target_desc.startswith("upload ")):
        tg_lines.append("\n<b>❌ Failed:</b>")
        tg_lines.extend(f"  • {html.escape(item)}" for item in failures)
    elif cancelled:
        tg_lines.append("\nThe build was stopped before completion.")

    res_lines = _vm_telemetry_lines(active_work_dir=work_dir, show_net=False)
    if res_lines:
        tg_lines.append("\n📊 <b>Resources:</b>")
        tg_lines.extend(f"<code>{html.escape(rl)}</code>" for rl in res_lines)
    tg_lines.append(f"🕒 <i>{time_word} {_format_timestamp()}</i>")

    dc_fields: list[dict] = []
    if variant:
        dc_fields.append({"name": "Variant", "value": f"`{variant}`", "inline": True})
    if dur_str:
        dc_fields.append({"name": "Elapsed", "value": f"`{dur_str}`", "inline": True})
    if wait_str:
        dc_fields.append({"name": "Wait", "value": f"`{wait_str}`", "inline": True})
    if stage_rows:
        dc_fields.append({"name": "Build Stages", "value": "```\n" + "\n".join(stage_rows) + "\n```", "inline": False})
    if successes and failures:
        dc_fields.append({"name": "Succeeded", "value": "\n".join(f"- {s}" for s in successes), "inline": False})
    if failures:
        dc_fields.append({"name": "Failed", "value": "\n".join(f"- {f}" for f in failures), "inline": False})

    tg_ok = _deliver_final_telegram_card("\n".join(tg_lines), tracked_tg) if has_tg else False
    if cancelled:
        update_batch_queue(None, "cancelled", duration_secs=duration_secs, finalize=True)
    if cancelled and (not has_tg or tg_ok):
        mark_cancel_notified()
    if not has_tg or tg_ok:
        clear_tg_progress_state()
    dc_ok = send_discord(
        f"{emoji} {status_title}",
        f"**Target:** `{target_label}`" if target_label else host,
        color=color,
        fields=dc_fields,
        footer=f"VM: {host}",
    ) if has_dc else False

    # Message 3: Separate Download Links (or Upload Failed notice) / Error Log on build failure
    if links and (not failures or successes) and not cancelled:
        _send_download_links_card(
            target_label,
            links,
            host=host,
            batch_suffix=batch_suffix,
            upload_failures=failed_uploads,
            has_tg=has_tg,
            has_dc=has_dc,
        )
    elif failed_uploads and not links and not cancelled:
        notify_upload_result(
            upload_failures=failed_uploads,
            target_desc=target_desc,
            failed=True,
        )

    if failures:
        full_log = _find_latest_build_log(work_dir=work_dir)
        tmp_clean_dir: Path | None = None
        send_log: Path | None = full_log
        if full_log is not None and full_log.is_file():
            try:
                tmp_clean_dir = Path(tempfile.mkdtemp(prefix="gcp_clean_log_"))
                log_slug = ""
                if "/build/" in str(full_log):
                    tail = str(full_log).split("/build/", 1)[1].strip("/")
                    parts = [seg for seg in tail.split("/") if seg and seg != "archive"]
                    if len(parts) >= 2:
                        log_slug = "_".join(parts[:-1])
                if not log_slug and target_desc:
                    log_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", target_desc.replace("--", "")).strip("_")
                out_name = f"build_{log_slug}.log" if log_slug else full_log.name
                send_log = clean_log_file(full_log, tmp_clean_dir / out_name)
            except Exception:
                send_log = full_log

        try:
            error_tail, snippet_file = _extract_failure_tail(max_lines=22, log_path=send_log)
            gofile_url = ""

            if has_tg:
                sent_log_doc = False
                if send_log is not None and send_log.is_file():
                    try:
                        log_size = send_log.stat().st_size
                    except OSError:
                        log_size = 0
                    if 0 < log_size <= LOG_FILE_MAX_BYTES:
                        caption = _build_error_log_caption(batch_suffix, target_label, error_tail)
                        sent_log_doc = send_telegram_document(send_log, caption=caption)
                    if not sent_log_doc and log_size > 0:
                        gofile_url = _upload_log_to_gofile(send_log)

                if not sent_log_doc:
                    err_lines = [
                        f"📄 <b>ERROR LOG{html.escape(batch_suffix)}</b>",
                        "━━━━━━━━━━━━━━━━",
                        f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>",
                    ]
                    if gofile_url:
                        err_lines.append(f"🔗 <b>Full Log (Gofile):</b> <a href=\"{html.escape(gofile_url)}\">{html.escape(gofile_url)}</a>")
                    if error_tail:
                        err_lines.append(f"\n<pre>{html.escape(error_tail[-1800:])}</pre>")
                    elif failures:
                        err_lines.append(f"\n❌ <code>{html.escape(failures[-1])}</code>")
                    send_telegram("\n".join(err_lines))
                    if not gofile_url and snippet_file and snippet_file.is_file():
                        send_telegram_document(snippet_file, caption=f"📄 Error tail for <code>{html.escape(target_label or host)}</code>")

            if has_dc:
                sent_dc_doc = False
                if send_log is not None and send_log.is_file():
                    try:
                        dc_log_size = send_log.stat().st_size
                    except OSError:
                        dc_log_size = 0
                    if 0 < dc_log_size <= DISCORD_FILE_MAX_BYTES:
                        sent_dc_doc = send_discord_file(send_log, title=f"📄 Error Log{batch_suffix}", description=target_label or host, color=0xED4245)
                    elif not gofile_url and dc_log_size > 0:
                        gofile_url = _upload_log_to_gofile(send_log)
                if not sent_dc_doc:
                    dc_err_fields: list[dict] = []
                    if gofile_url:
                        dc_err_fields.append({"name": "Full Log (Gofile)", "value": gofile_url, "inline": False})
                    if error_tail:
                        dc_err_fields.append({"name": "Last Log Lines", "value": f"```\n{error_tail[-950:]}\n```", "inline": False})
                    send_discord(f"📄 Error Log{batch_suffix}", f"**Target:** `{target_label or host}`", color=0xED4245, fields=dc_err_fields, footer=f"VM: {host}")
        finally:
            if tmp_clean_dir is not None:
                shutil.rmtree(tmp_clean_dir, ignore_errors=True)

    return {"telegram": tg_ok, "discord": dc_ok}


def notify_batch_summary(
    successes: list[str],
    failures: list[str],
    upload_links: list[str] | None = None,
    *,
    duration_secs: float | None = None,
) -> dict[str, bool]:
    """Send final consolidated summary after a multi-ROM or multi-device batch completes."""
    _load_runtime_env()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        return {"telegram": False, "discord": False}

    host_key, host = _host_label()
    dur_str = _format_duration(duration_secs)
    links = _clean_links(upload_links)

    if failures and successes:
        emoji, title, color = "⚠️", "BATCH BUILD FINISHED WITH ERRORS", 0xFEE75C
    elif failures:
        emoji, title, color = "❌", "BATCH BUILD FAILED", 0xED4245
    else:
        emoji, title, color = "🏁", "BATCH BUILD COMPLETED", 0x57F287

    tg_lines = [
        f"{emoji} <b>{title}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
    ]
    if dur_str:
        tg_lines.append(f"⏰ <b>Total Time:</b> <code>{html.escape(dur_str)}</code>")
    if successes:
        tg_lines.append(f"\n<b>✅ Succeeded ({len(successes)}):</b>")
        tg_lines.extend(f"  • {html.escape(item)}" for item in successes)
    if failures:
        tg_lines.append(f"\n<b>❌ Failed ({len(failures)}):</b>")
        tg_lines.extend(f"  • {html.escape(item)}" for item in failures)
    if links:
        tg_lines.append("\n<b>🔗 All Download Links:</b>")
        tg_lines.extend(_format_links_tg(links))

    dc_fields: list[dict] = []
    if dur_str:
        dc_fields.append({"name": "Total Time", "value": f"`{dur_str}`", "inline": True})
    if successes:
        dc_fields.append({"name": f"Succeeded ({len(successes)})", "value": "\n".join(f"- {s}" for s in successes)[:1000], "inline": False})
    if failures:
        dc_fields.append({"name": f"Failed ({len(failures)})", "value": "\n".join(f"- {f}" for f in failures)[:1000], "inline": False})
    if links:
        dc_fields.append({"name": "Download Links", "value": "\n".join(f"- {l}" for l in links)[:1000], "inline": False})

    return {
        "telegram": send_telegram("\n".join(tg_lines)) if has_tg else False,
        "discord": send_discord(f"{emoji} {title}", f"{len(successes)} succeeded, {len(failures)} failed", color=color, fields=dc_fields, footer=f"VM: {host}") if has_dc else False,
    }


def notify_vm_status(
    state: str,
    *,
    reason: str = "",
    duration_secs: float | None = None,
    host: str | None = None,
) -> dict[str, bool]:
    """Send explicit VM power / billing state notification (`POWERING_OFF`, `ONLINE`, etc.)."""
    _load_runtime_env()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        return {"telegram": False, "discord": False}

    host = (host or "").strip() or socket.gethostname()
    norm = (state or "STATUS").upper()
    if norm in ("POWERING_OFF", "SHUTDOWN", "OFF", "STOPPED"):
        emoji, title, billing_note, color = "🔌", "VM POWERING OFF", "Compute charges paused until VM is restarted.", 0x95A5A6
    elif norm in ("STARTED", "POWERING_ON", "BOOTED"):
        emoji, title, billing_note, color = "🟢", "VM STARTED", "Compute charges are active while the VM is running.", 0x57F287
    elif norm in ("ONLINE", "RUNNING", "KEPT_ONLINE"):
        emoji, title, billing_note, color = "🟢", "VM REMAINS ONLINE", "VM is still running (30-min idle watchdog active).", 0xFEE75C
    else:
        emoji, title, billing_note, color = "🖥️", f"VM STATUS: {norm}", "", 0x5865F2

    dur_str = _format_duration(duration_secs)
    tg_lines = [
        f"{emoji} <b>{html.escape(title)}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"🖥 <b>VM:</b> <code>{html.escape(host)}</code>",
    ]
    if reason:
        tg_lines.append(f"💬 <b>Reason:</b> {html.escape(reason)}")
    if billing_note:
        tg_lines.append(f"💰 <b>Billing:</b> {html.escape(billing_note)}")
    if dur_str:
        tg_lines.append(f"⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
    tg_lines.append(f"🕒 {_format_timestamp()}")

    dc_desc = "\n".join(p for p in (f"**Reason:** {reason}" if reason else "", billing_note) if p)
    return {
        "telegram": send_telegram("\n".join(tg_lines)) if has_tg else False,
        "discord": send_discord(f"{emoji} {title}", dc_desc or host, color=color, footer=f"VM: {host}") if has_dc else False,
    }


def notify_upload_result(
    remote_subdir: str = "",
    uploaded_links: list[tuple[str, str, str]] | None = None,
    files: list[Path] | None = None,
    *,
    raw_links: list[str] | None = None,
    upload_failures: list[dict] | None = None,
    duration_secs: float | None = None,
    target_desc: str = "",
    failed: bool = False,
    cancelled: bool = False,
    tracked_tg: dict[str, int] | None = None,
) -> dict[str, bool]:
    """Dispatch standalone upload/re-upload result without emitting a BUILD SUCCEEDED card."""
    _load_runtime_env()
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        if cancelled:
            clear_tg_progress_state()
            mark_cancel_notified()
        return {"telegram": False, "discord": False}

    target_desc, tracked_tg = _resolve_final_tg(
        target_desc, tracked_tg, placeholder_target_desc="Manually stopped build",
    )
    host_key, host = _host_label()
    links = _clean_links(raw_links) if raw_links else []
    failed_uploads = list(upload_failures) if upload_failures is not None else read_upload_failures()
    for provider, label, url in uploaded_links or ():
        prefix = f"[{remote_subdir}] " if remote_subdir else ""
        links.append(f"{prefix}[{provider}] {label} -> {url}")

    if target_desc:
        target_label = _target_display_label(target_desc)
    else:
        file_names = ", ".join(f.name for f in (files or [])[:5])
        target_label = file_names or remote_subdir or "Manual Upload"

    if cancelled:
        dur_str = _format_duration(duration_secs)
        tg_lines = [
            "⏹ <b>UPLOAD CANCELLED</b>",
            "━━━━━━━━━━━━━━━━",
            f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
            f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>",
        ]
        if remote_subdir:
            tg_lines.append(f"📁 <b>Folder:</b> <code>{html.escape(remote_subdir)}</code>")
        if dur_str:
            tg_lines.append(f"⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
        tg_lines.append("\nUpload was stopped before completion.")
        tg_lines.append(f"🕒 <i>Cancelled {_format_timestamp()}</i>")
        dc_fields = [{"name": "Folder", "value": f"`{remote_subdir}`", "inline": True}] if remote_subdir else []
        if dur_str:
            dc_fields.append({"name": "Elapsed", "value": f"`{dur_str}`", "inline": True})
        tg_ok = _deliver_final_telegram_card("\n".join(tg_lines), tracked_tg) if has_tg else False
        if not has_tg or tg_ok:
            mark_cancel_notified()
            clear_tg_progress_state()
        dc_ok = send_discord(
            "⏹ UPLOAD CANCELLED",
            f"**Target:** `{target_label}`\nUpload was stopped before completion.",
            color=0xFEE75C,
            fields=dc_fields,
            footer=f"VM: {host}",
        ) if has_dc else False
        return {"telegram": tg_ok, "discord": dc_ok}

    if failed or not links:
        dur_str = _format_duration(duration_secs)
        tg_lines = [
            "❌ <b>UPLOAD FAILED</b>",
            "━━━━━━━━━━━━━━━━",
            f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
            f"📦 <b>Target:</b> <code>{html.escape(target_label)}</code>",
        ]
        if remote_subdir:
            tg_lines.append(f"📁 <b>Folder:</b> <code>{html.escape(remote_subdir)}</code>")
        if dur_str:
            tg_lines.append(f"⏰ <b>Elapsed:</b> <code>{html.escape(dur_str)}</code>")
        if failed_uploads:
            tg_lines.append("\n<b>❌ Failed Uploads:</b>")
            tg_lines.extend(_format_upload_failures_tg(failed_uploads))
        else:
            tg_lines.append("\nNo upload provider returned a download link.")
        tg_lines.append(f"🕒 <i>Failed {_format_timestamp()}</i>")
        dc_fields = [{"name": "Folder", "value": f"`{remote_subdir}`", "inline": True}] if remote_subdir else []
        if dur_str:
            dc_fields.append({"name": "Elapsed", "value": f"`{dur_str}`", "inline": True})
        if failed_uploads:
            dc_fields.append({"name": "❌ Failed Uploads", "value": _format_upload_failures_dc(failed_uploads), "inline": False})
        dc_desc = (
            f"**Target:** `{target_label}`\nSee failed upload provider details below."
            if failed_uploads
            else f"**Target:** `{target_label}`\nNo upload provider returned a download link."
        )
        tg_ok = _deliver_final_telegram_card("\n".join(tg_lines), tracked_tg) if has_tg else False
        if not has_tg or tg_ok:
            clear_tg_progress_state()
        dc_ok = send_discord(
            "❌ UPLOAD FAILED",
            dc_desc,
            color=0xED4245,
            fields=dc_fields,
            footer=f"VM: {host}",
        ) if has_dc else False
        return {"telegram": tg_ok, "discord": dc_ok}

    result = _send_download_links_card(
        target_label,
        links,
        host=host,
        duration_secs=duration_secs,
        upload_failures=failed_uploads,
        has_tg=has_tg,
        has_dc=has_dc,
        tracked_tg=tracked_tg,
    )
    if not has_tg or result.get("telegram"):
        clear_tg_progress_state()
    return result


def main(argv: list[str] | None = None) -> int:
    _load_runtime_env()

    parser = argparse.ArgumentParser(description="Send Telegram Bot and Discord Webhook notifications")
    parser.add_argument("--test", action="store_true", help="Send a test notification to configured targets")
    parser.add_argument("--message", default="", help="Custom text notification to send")
    args = parser.parse_args(argv)

    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        print(">>> No Telegram or Discord credentials configured in .env / ~/.build_env.")
        print("    Set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID and/or DISCORD_WEBHOOK_URL.")
        return 1

    if args.test:
        rom_cfg = load_config("rom")
        sample_rom = next(iter(rom_cfg), "rom")
        versions = rom_cfg.get(sample_rom, {}).get("versions", {})
        sample_ver = next(iter(versions), "")
        devs = list((versions.get(sample_ver) or {}).get("devices", {}).keys())
        sample_dev = devs[0] if devs else ""
        target_cmd = f"--rom {sample_rom}" + (f" --ver {sample_ver}" if sample_ver else "") + (f" --dev {sample_dev}" if sample_dev else "")
        host_key, host = _host_label()
        parsed = _parse_target_details(target_cmd)
        label = parsed["target"] + (f" (Android {parsed['version']})" if parsed["version"] else "") + (f" • {parsed['device']}" if parsed["device"] else "")
        stage_rows = _render_stage_pipeline("rom", "sync", pct=45, stage_durations={"init": 12.0, "sync": 200.0})
        prog_lines = _render_progress_lines(stage_key="sync", subphase="Fetching", pct=45, tasks="551/1225")
        res_lines = _vm_telemetry_lines()
        preview_lines = [
            "🧪 <b>NOTIFICATION TEST (Progress Format Preview)</b>",
            "━━━━━━━━━━━━━━━━",
            f"🖥 <b>{host_key}:</b> <code>{html.escape(host)}</code>",
            f"📦 <b>Target:</b> <code>{html.escape(label)}</code>",
            "",
            *(f"📈 <code>{html.escape(pl)}</code>" for pl in prog_lines),
            "⏰ <b>Elapsed:</b> <code>3m 32s</code>",
            "",
            "🧭 <b>Build Stages:</b>",
            *(f"<code>{html.escape(row)}</code>" for row in stage_rows),
        ]
        if res_lines:
            preview_lines.append("\n📊 <b>Resources:</b>")
            preview_lines.extend(f"<code>{html.escape(rl)}</code>" for rl in res_lines)
        preview_lines.append(f"🕒 <i>Tested {_format_timestamp()}</i>")
        tg_ok = send_telegram("\n".join(preview_lines)) if has_tg else False
        dc_ok = send_discord("🧪 Notification Test", "\n".join(stage_rows), color=0x5865F2, footer=f"{host_key}: {host}") if has_dc else False
        print(f">>> Notification test results: Telegram={tg_ok}, Discord={dc_ok}")
        ok_any = (not has_tg or tg_ok) and (not has_dc or dc_ok)
        return 0 if ok_any else 1

    msg = args.message.strip() or "GCP ROM Build Farm notification"
    host = socket.gethostname()
    if "idle" in msg.lower() and "power" in msg.lower():
        res = notify_vm_status("POWERING_OFF", reason=msg)
        print(f">>> Sent notification: Telegram={res['telegram']}, Discord={res['discord']}")
        return 0

    tg_ok = send_telegram(f"🔔 <b>{html.escape(host)}</b>\n{html.escape(msg)}") if has_tg else False
    dc_ok = send_discord(f"🔔 {host}", msg, color=0x5865F2) if has_dc else False
    print(f">>> Sent notification: Telegram={tg_ok}, Discord={dc_ok}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

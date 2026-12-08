#!/usr/bin/env python3
"""Telegram Bot & Discord Webhook notifications for build status, links, and error logs."""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from shared.config import find_repo_root, load_env_files

TELEGRAM_MAX_LEN = 4096
DISCORD_DESC_MAX_LEN = 3900
HTTP_TIMEOUT_SECS = 15
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024  # Only attach small text error logs (<= 5 MB)

_LINK_PREFIX_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}[^\]]+\]\s*")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_LOG_CANDIDATES = (
    "/mnt/rom/build.log.failed",
    "/mnt/recovery/build.log.failed",
    "/mnt/kernel/build.log.failed",
    "/mnt/linux/build.log.failed",
    "/mnt/port_rom/build.log.failed",
    "/mnt/rom/build.log",
    "/mnt/recovery/build.log",
    "/mnt/kernel/build.log",
    "/mnt/linux/build.log",
    "/mnt/port_rom/build.log",
    "/tmp/build.log",
)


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


def _post_request(req: urllib.request.Request, service: str, *, timeout: int) -> bool:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace").strip()[:200]
        except Exception:
            pass
        print(f">>> [WARN] {service} HTTP {exc.code}: {body or exc.reason}", flush=True)
        return False
    except Exception as exc:
        print(f">>> [WARN] {service} request failed: {type(exc).__name__}", flush=True)
        return False


def _post_json(url: str, payload: dict, service: str) -> bool:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "gcp-rom-farm/1.0"},
        method="POST",
    )
    return _post_request(req, service, timeout=HTTP_TIMEOUT_SECS)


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


def send_telegram(message: str, *, parse_mode: str = "HTML") -> bool:
    """Send an HTML message to every configured Telegram chat ID."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = _telegram_chat_ids()
    if not token or not chat_ids:
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    all_ok = True
    for chat_id in chat_ids:
        for chunk in _chunk_text(message, TELEGRAM_MAX_LEN):
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            if not _post_json(url, payload, "Telegram"):
                all_ok = False
    return all_ok


def send_telegram_document(file_path: Path, caption: str = "", *, parse_mode: str = "HTML") -> bool:
    """Attach a failure log snippet (.txt) via Telegram sendDocument."""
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
        if not _post_request(req, "Telegram Document", timeout=HTTP_TIMEOUT_SECS):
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

    return _post_json(webhook_url, {"embeds": [embed]}, "Discord")


def send_discord_file(
    file_path: Path,
    *,
    title: str = "",
    description: str = "",
    color: int = 0xED4245,
) -> bool:
    """Attach a failure log snippet (.txt) to DISCORD_WEBHOOK_URL."""
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url or not file_path.is_file():
        return False

    size = file_path.stat().st_size
    if size == 0 or size > LOG_FILE_MAX_BYTES:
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
    return _post_request(req, "Discord File", timeout=HTTP_TIMEOUT_SECS)


def _clean_links(raw_links: list[str] | None) -> list[str]:
    if not raw_links:
        return []
    return [_LINK_PREFIX_RE.sub("", line.strip()) for line in raw_links if line and line.strip()]


def _extract_failure_tail(max_lines: int = 25) -> tuple[str, Path | None]:
    """Read tail lines of newest build log on failure and save a clean .txt snippet."""
    existing = [Path(p) for p in _LOG_CANDIDATES if Path(p).is_file() and Path(p).stat().st_size > 0]
    if not existing:
        return "", None
    newest = max(existing, key=lambda p: p.stat().st_mtime)
    try:
        raw = newest.read_text(encoding="utf-8", errors="replace").replace("\r", "\n")
    except OSError:
        return "", None

    clean_lines = [_ANSI_ESCAPE_RE.sub("", ln).rstrip() for ln in raw.splitlines()]
    clean_lines = [ln for ln in clean_lines if ln.strip()]
    if not clean_lines:
        return "", None

    tail = "\n".join(clean_lines[-max_lines:])
    snippet_file = Path(tempfile.gettempdir()) / "build_error_tail.txt"
    try:
        snippet_text = "\n".join(clean_lines[-200:]) + "\n"
        snippet_file.write_text(snippet_text, encoding="utf-8")
        return tail, snippet_file
    except OSError:
        return tail, None


def notify_build_start(target_desc: str, *, work_dir: str = "") -> dict[str, bool]:
    """Send build-started notification to Telegram and Discord."""
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        return {"telegram": False, "discord": False}

    host = socket.gethostname()
    tg_lines = [
        "🚀 <b>Build Started</b>",
        f"Host: <code>{html.escape(host)}</code> | Target: <code>{html.escape(target_desc)}</code>",
    ]
    if work_dir:
        tg_lines.append(f"Workspace: <code>{html.escape(work_dir)}</code>")

    dc_desc = f"**Target:** `{target_desc}`" + (f"\n**Workspace:** `{work_dir}`" if work_dir else "")
    return {
        "telegram": send_telegram("\n".join(tg_lines)) if has_tg else False,
        "discord": send_discord("🚀 Build Started", dc_desc, color=0x5865F2, footer=f"VM: {host}") if has_dc else False,
    }


def notify_build_result(
    successes: list[str],
    failures: list[str],
    upload_links: list[str] | None = None,
    *,
    duration_secs: float | None = None,
    target_desc: str = "",
) -> dict[str, bool]:
    """Dispatch consolidated build summary (and error log snippet on failure)."""
    has_tg, has_dc = _has_telegram(), _has_discord()
    if not has_tg and not has_dc:
        return {"telegram": False, "discord": False}

    host = socket.gethostname()
    dur_str = _format_duration(duration_secs)
    links = _clean_links(upload_links)

    if failures and successes:
        status_title, emoji, color = "Build Finished With Errors", "⚠️", 0xFEE75C
    elif failures:
        status_title, emoji, color = "Build Failed", "❌", 0xED4245
    else:
        status_title, emoji, color = "Build Succeeded", "✅", 0x57F287

    error_tail = ""
    snippet_file: Path | None = None
    if failures:
        error_tail, snippet_file = _extract_failure_tail(max_lines=18)

    tg_lines = [f"{emoji} <b>{html.escape(status_title)}</b>"]
    meta_parts = [f"Host: <code>{html.escape(host)}</code>"]
    if target_desc:
        meta_parts.append(f"Target: <code>{html.escape(target_desc)}</code>")
    if dur_str:
        meta_parts.append(f"Duration: <code>{html.escape(dur_str)}</code>")
    tg_lines.append(" | ".join(meta_parts))

    if successes:
        tg_lines.append("\n<b>Succeeded:</b>")
        tg_lines.extend(f"• {html.escape(item)}" for item in successes)
    if failures:
        tg_lines.append("\n<b>Failed:</b>")
        tg_lines.extend(f"• {html.escape(item)}" for item in failures)
    if links:
        tg_lines.append("\n<b>Download Links:</b>")
        tg_lines.extend(f"• {html.escape(link)}" for link in links)
    if error_tail:
        preview = error_tail[-1400:]
        tg_lines.append(f"\n<b>Log Tail:</b>\n<pre>{html.escape(preview)}</pre>")

    dc_lines: list[str] = []
    if target_desc:
        dc_lines.append(f"**Command:** `{target_desc}`")
    if dur_str:
        dc_lines.append(f"**Duration:** `{dur_str}`")
    dc_fields: list[dict] = []
    if successes:
        dc_fields.append({"name": "Succeeded", "value": "\n".join(f"- {s}" for s in successes), "inline": False})
    if failures:
        dc_fields.append({"name": "Failed", "value": "\n".join(f"- {f}" for f in failures), "inline": False})
    if links:
        dc_fields.append({"name": "Download Links", "value": "\n".join(f"- {l}" for l in links), "inline": False})
    if error_tail:
        dc_fields.append({"name": "Log Tail", "value": f"```\n{error_tail[-950:]}\n```", "inline": False})

    tg_ok = send_telegram("\n".join(tg_lines)) if has_tg else False
    dc_ok = send_discord(
        f"{emoji} {status_title}",
        "\n".join(dc_lines),
        color=color,
        fields=dc_fields,
        footer=f"VM: {host}",
    ) if has_dc else False

    if failures and snippet_file and snippet_file.is_file():
        if has_tg:
            send_telegram_document(snippet_file, caption=f"📄 Error log tail for <code>{html.escape(target_desc or host)}</code>")
        if has_dc:
            send_discord_file(snippet_file, title="📄 build_error_tail.txt", description=target_desc or host, color=0xED4245)

    return {"telegram": tg_ok, "discord": dc_ok}


def notify_upload_result(
    remote_subdir: str,
    uploaded_links: list[tuple[str, str, str]],
    files: list[Path] | None = None,
) -> dict[str, bool]:
    """Dispatch standalone artifact upload summary to Telegram and Discord."""
    if not uploaded_links:
        return {"telegram": False, "discord": False}

    formatted_links = [f"{provider} ({label}): {url}" for provider, label, url in uploaded_links]
    file_names = ", ".join(f.name for f in (files or [])[:5])
    desc = f"upload {remote_subdir}" + (f" [{file_names}]" if file_names else "")
    return notify_build_result([f"Uploaded {remote_subdir}"], [], formatted_links, target_desc=desc)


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
        res = notify_build_result(
            ["Notification test from GCP ROM Build Farm"],
            [],
            ["https://sourceforge.net/projects/realme-atoll/"],
            duration_secs=5,
            target_desc="--test",
        )
        print(f">>> Notification test results: Telegram={res['telegram']}, Discord={res['discord']}")
        ok_any = (not has_tg or res["telegram"]) and (not has_dc or res["discord"])
        return 0 if ok_any else 1

    msg = args.message.strip() or "GCP ROM Build Farm notification"
    host = socket.gethostname()
    tg_ok = send_telegram(f"🔔 <b>{html.escape(host)}</b>\n{html.escape(msg)}") if has_tg else False
    dc_ok = send_discord(f"🔔 {host}", msg, color=0x5865F2) if has_dc else False
    print(f">>> Sent notification: Telegram={tg_ok}, Discord={dc_ok}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

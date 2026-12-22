#!/usr/bin/env python3
"""VT100 / ANSI / carriage-return sanitizer for Android & Linux build logs."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

# Match CSI (\x1b[...] or \x9b...), OSC (\x1b]...), DCS/SOS/PM/APC, charset, or 2-byte ESC.
_ESCAPE_SEQ_RE = re.compile(
    r"\x1b\[([0-?]*[ -/]*[@-~])"
    r"|\x9b([0-?]*[ -/]*[@-~])"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ ()*+\-./][0-9A-Za-z~]"
    r"|\x1b[@-Z\\-_=>c~]"
    r"|\x1b."
)
_CTRL_KEEP_RE = re.compile(r"[\x00-\x07\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT100 escape sequences and NUL/control bytes from text."""
    if not text:
        return ""
    cleaned = _ESCAPE_SEQ_RE.sub("", text)
    return _CTRL_KEEP_RE.sub("", cleaned)


def _apply_backspaces(text: str) -> str:
    """Resolve literal backspace (\x08) edits inside a single line segment."""
    if "\x08" not in text:
        return text
    buf: list[str] = []
    for ch in text:
        if ch == "\x08":
            if buf:
                buf.pop()
        else:
            buf.append(ch)
    return "".join(buf)


def clean_log_text(raw: str) -> str:
    """Convert raw PTY build output (script/Soong/git/repo) into clean plain text."""
    if not raw:
        return ""

    scroll_bottom: int | None = None
    cursor_row = 1
    in_status = False
    chunks: list[str] = []
    pos = 0

    for match in _ESCAPE_SEQ_RE.finditer(raw):
        segment = raw[pos : match.start()]
        pos = match.end()
        if segment and not in_status:
            chunks.append(segment)

        csi = match.group(1) if match.group(1) is not None else match.group(2)
        if not csi:
            continue

        cmd = csi[-1]
        params = csi[:-1]
        if cmd == "r":
            parts = params.split(";")
            if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) > 0:
                scroll_bottom = int(parts[1])
                in_status = cursor_row > scroll_bottom
            else:
                scroll_bottom = None
                in_status = False
        elif cmd in ("H", "f"):
            parts = params.split(";") if params else []
            cursor_row = int(parts[0]) if parts and parts[0].isdigit() and int(parts[0]) > 0 else 1
            in_status = bool(scroll_bottom is not None and cursor_row > scroll_bottom)
        elif cmd == "A":
            delta = int(params) if params.isdigit() and int(params) > 0 else 1
            cursor_row = max(1, cursor_row - delta)
            in_status = bool(scroll_bottom is not None and cursor_row > scroll_bottom)
        elif cmd == "B":
            delta = int(params) if params.isdigit() and int(params) > 0 else 1
            cursor_row += delta
            in_status = bool(scroll_bottom is not None and cursor_row > scroll_bottom)
        elif cmd in ("G", "`") and not in_status:
            col = int(params) if params.isdigit() else 1
            if col <= 1:
                chunks.append("\r")
        elif cmd == "K" and not in_status:
            if params in ("2", "1"):
                chunks.append("\r")
        elif cmd == "J":
            in_status = False

    if pos < len(raw) and not in_status:
        chunks.append(raw[pos:])

    text = _CTRL_KEEP_RE.sub("", "".join(chunks))
    text = text.replace("\r\n", "\n")

    resolved_lines: list[str] = []
    blank_run = 0
    for block in text.split("\n"):
        if "\r" in block:
            segs = [s for s in block.split("\r") if s != ""]
            line = segs[-1] if segs else ""
        else:
            line = block
        line = _apply_backspaces(line).rstrip()
        if not line:
            blank_run += 1
            if blank_run <= 2 and resolved_lines:
                resolved_lines.append("")
        else:
            blank_run = 0
            resolved_lines.append(line)

    while resolved_lines and not resolved_lines[-1]:
        resolved_lines.pop()
    return ("\n".join(resolved_lines) + "\n") if resolved_lines else ""


def clean_log_file(src: Path, dst: Path | None = None) -> Path:
    """Clean a build log file atomically into dst (or in-place when dst is None)."""
    target = dst or src
    raw = src.read_bytes().decode("utf-8", errors="replace")
    cleaned = clean_log_text(raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(cleaned.encode("utf-8"))
    os.replace(tmp, target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean ANSI/CR/status-bar escapes from build logs.")
    parser.add_argument("input", nargs="?", help="Input log file (reads stdin if omitted)")
    parser.add_argument("output", nargs="?", help="Output log file (writes stdout unless --in-place or output given)")
    parser.add_argument("--in-place", "-i", action="store_true", help="Clean the input file in place")
    args = parser.parse_args(argv)

    if not args.input:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        sys.stdout.write(clean_log_text(raw))
        return 0

    src = Path(args.input)
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1

    if args.in_place or args.output:
        clean_log_file(src, None if args.in_place else Path(args.output))
        return 0

    raw = src.read_bytes().decode("utf-8", errors="replace")
    sys.stdout.write(clean_log_text(raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

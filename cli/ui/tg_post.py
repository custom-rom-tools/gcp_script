"""Interactive Telegram channel release poster (works locally with zero VM required)."""

from __future__ import annotations

import html
import json
import mimetypes
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from cli.infra.gcloud import REPO_ROOT, load_local_env
from cli.infra.link import LOCAL_LINKS_FILE, parse_upload_link
from cli.ui.prompts import (
    BOLD,
    CYAN,
    DIM,
    GREEN,
    NC,
    RED,
    YELLOW,
    clear_screen,
    pause,
    print_divider,
    print_header,
    print_menu_footer,
    print_thin_divider,
    read_input,
)
from shared.config import load_config, ordered_devices

TELEGRAM_API_TIMEOUT = 20
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_TEXT_LIMIT = 4096
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _post_root_dir() -> Path:
    raw = os.environ.get("TELEGRAM_POST_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return REPO_ROOT.parent / "post"


def _discover_post_assets(target_key: str, version: str = "") -> dict:
    """Auto-find optional banner and screenshot images under post/<key>/[<version>/]."""
    root = _post_root_dir()
    if not root.is_dir() or not target_key:
        return {"folder": None, "banner": None, "screenshots": []}

    key_l = target_key.lower()
    folder = next((p for p in root.iterdir() if p.is_dir() and p.name.lower() == key_l), None)
    if folder is None:
        return {"folder": None, "banner": None, "screenshots": []}

    ver_dir = folder / str(version) if version else None
    search_dir = ver_dir if (ver_dir and ver_dir.is_dir()) else folder

    images = sorted(
        p for p in search_dir.iterdir()
        if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
    )
    banner = next((p for p in images if p.stem.lower() == "banner"), None)
    screenshots = [p for p in images if p != banner]
    return {"folder": search_dir, "banner": banner, "screenshots": screenshots}


def _parse_meta_from_filename(filename: str, android_version: str = "") -> dict:
    """Extract release version (e.g. 11.14, 3.14, R12.0, 4.14.357) and build date from filename."""
    stem = urllib.parse.unquote(filename or "").strip()
    stem = re.sub(r"/download$", "", stem, flags=re.IGNORECASE)
    stem = stem.rsplit("/", 1)[-1]
    stem = re.sub(r"\.(?:zip|img|tar\.gz|tar\.xz|tgz|md5|sha256)$", "", stem, flags=re.IGNORECASE)
    if not stem:
        return {}

    meta: dict = {"filename": stem}

    # Extract build date (YYYYMMDD, YYYYMMDDHH, YYYYMMDD_HHMM, YYYY-MM-DD).
    date_match = re.search(r"(?<!\d)(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?:\d{2,4})?(?!\d)", stem)
    if date_match:
        y, m, d = date_match.groups()
        try:
            meta["build_date"] = datetime(int(y), int(m), int(d)).strftime("%d %b %Y")
        except ValueError:
            pass

    # Extract release version token, skipping Android version (e.g. 16 / 16.0) and dates.
    ver_clean = str(android_version or "").strip().lower()
    skip_versions = {ver_clean, f"{ver_clean}.0"} if ver_clean else set()
    tokens = [t for t in re.split(r"[-_]+", stem) if t]
    for tok in tokens:
        tok_l = tok.lower().lstrip("v")
        if re.fullmatch(r"20\d{6,10}", tok):
            continue
        if tok_l in skip_versions:
            continue
        if re.fullmatch(r"[vVrR]?\d+(?:\.\d+)+", tok):
            meta["release_version"] = tok
            break
    return meta


def _fetch_sf_latest_filename(sf_url: str, devices: list[str] | None = None) -> tuple[str, str]:
    """Resolve newest release filename and pubDate from a SourceForge folder URL via RSS."""
    parsed = urllib.parse.urlparse((sf_url or "").strip())
    if "sourceforge.net" not in parsed.netloc.lower():
        return "", ""
    m = re.match(r"^/projects/([^/]+)/files(?:/(.*))?$", parsed.path)
    if not m:
        return "", ""
    project = m.group(1)
    subpath = (m.group(2) or "").strip("/")

    # Direct file URL (no RSS request needed).
    if re.search(r"\.(?:zip|img|tar\.gz|tar\.xz|tgz)(?:/download)?$", subpath, re.IGNORECASE):
        return re.sub(r"/download$", "", subpath.rsplit("/", 1)[-1], flags=re.IGNORECASE), ""

    rss_path = f"/{subpath}" if subpath else "/"
    rss_url = f"https://sourceforge.net/projects/{project}/rss?path={urllib.parse.quote(rss_path)}"
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "gcp-build-farm/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
    except Exception:
        return "", ""

    dev_lowers = [d.lower() for d in (devices or []) if d]
    best_name = ""
    best_date = ""
    best_ts = -1.0
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        if not title or not re.search(r"\.(?:zip|img|tar\.gz|tar\.xz|tgz)$", title, re.IGNORECASE):
            continue
        fname = title.rsplit("/", 1)[-1]
        if dev_lowers and len(dev_lowers) == 1 and dev_lowers[0] not in title.lower():
            continue
        pub_raw = (item.findtext("pubDate") or "").strip()
        ts = 0.0
        pub_fmt = ""
        if pub_raw:
            try:
                dt = parsedate_to_datetime(pub_raw)
                ts = dt.timestamp()
                pub_fmt = dt.strftime("%d %b %Y")
            except Exception:
                pass
        if ts >= best_ts:
            best_ts = ts
            best_name = fname
            best_date = pub_fmt
    return best_name, best_date


def _extract_sf_meta(sf_url: str, android_version: str = "", devices: list[str] | None = None) -> dict:
    """Return auto-detected release_version, build_date, and filename from a SourceForge URL."""
    url = (sf_url or "").strip()
    if not url:
        return {}
    fname, pub_date = _fetch_sf_latest_filename(url, devices=devices)
    if not fname:
        # Still try parsing directly if it's a non-SF direct download URL ending in .zip/.img.
        path_tail = urllib.parse.urlparse(url).path
        if re.search(r"\.(?:zip|img|tar\.gz|tar\.xz|tgz)(?:/download)?$", path_tail, re.IGNORECASE):
            fname = path_tail
    meta = _parse_meta_from_filename(fname, android_version) if fname else {}
    if pub_date and "build_date" not in meta:
        meta["build_date"] = pub_date
    return meta


def _label_for_link(url: str, index: int) -> str:
    """Derive a clean button label from a download URL host (or fallback to Mirror N)."""
    host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
    known = (
        ("sourceforge.net", "SourceForge"),
        ("gofile.io", "Gofile"),
        ("pixeldrain.com", "PixelDrain"),
        ("mega.nz", "MEGA"),
        ("drive.google.com", "GDrive"),
        ("github.com", "GitHub"),
        ("mediafire.com", "MediaFire"),
        ("1drv.ms", "OneDrive"),
    )
    for domain, label in known:
        if domain in host:
            return label
    return f"Mirror {index}" if index > 1 else "Mirror"


def _parse_more_links(raw: str) -> list[dict[str, str]]:
    """Parse comma-separated links (supports optional 'Label=URL' per entry)."""
    parsed: list[dict[str, str]] = []
    for idx, entry in enumerate((raw or "").split(","), 1):
        item = entry.strip()
        if not item:
            continue
        if "=" in item and not item.lower().startswith(("http://", "https://")):
            label, url_part = item.split("=", 1)
            url = _clean_url(url_part)
            text = label.strip() or _label_for_link(url, idx)
        else:
            url = _clean_url(item)
            text = _label_for_link(url, idx)
        if url:
            parsed.append({"text": f"📥 {text}", "url": url})
    return parsed


def _ss_chat_id_from_url(url: str) -> str:
    m = re.match(r"^https?://t\.me/([A-Za-z0-9_]+)$", (url or "").strip(), re.IGNORECASE)
    return f"@{m.group(1)}" if m else ""


def _tag_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", value or "")


def _clean_url(value: str) -> str:
    url = (value or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return f"https://{url}"
    return url


def _clean_maintainer_url(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith("@"):
        return f"https://t.me/{raw[1:]}"
    if raw.isdigit():
        return f"tg://user?id={raw}"
    if re.match(r"^(?:https?|tg)://", raw, re.IGNORECASE):
        return raw
    return f"https://{raw}"


def _read_multiline(prompt_text: str) -> list[str]:
    print(prompt_text)
    print(f" {DIM}(Enter each line; submit an empty line to finish){NC}")
    lines: list[str] = []
    while True:
        try:
            line = input("  > ").rstrip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            break
        lines.append(line)
    return lines


def _suggest_links(target_type: str, device: str = "", version: str = "", hint: str = "") -> dict[str, str]:
    """Find newest matching SourceForge / Gofile URLs from local upload link history."""
    if not LOCAL_LINKS_FILE.is_file():
        return {}
    try:
        raw_lines = LOCAL_LINKS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    dev_l = device.lower()
    ver_l = str(version).lower()
    hint_l = _tag_slug(hint).lower()
    type_l = target_type.lower()

    found: dict[str, str] = {}
    for raw in raw_lines:
        entry = parse_upload_link(raw.strip())
        if not entry:
            continue
        target_l = entry.target.lower()
        target_slug = _tag_slug(entry.target).lower()
        if dev_l and dev_l != "all" and dev_l not in target_l:
            continue
        if type_l == "kernel" and "kernel" not in target_l:
            continue
        if type_l == "recovery" and "recovery" not in target_l:
            continue
        if type_l == "linux" and "linux" not in target_l:
            continue
        if ver_l and ver_l not in target_l.split("/"):
            continue
        if hint_l and type_l in ("rom", "recovery") and hint_l not in target_slug:
            continue
        provider = entry.provider.casefold()
        if provider == "sourceforge" and "sf" not in found:
            found["sf"] = entry.url
        elif provider == "gofile" and "gofile" not in found:
            found["gofile"] = entry.url
        if "sf" in found and "gofile" in found:
            break
    return found


def _pick_from_list(title: str, items: list[tuple[str, str]], default: int = 1) -> int | None:
    while True:
        clear_screen()
        print_header(title)
        for idx, (label, detail) in enumerate(items, 1):
            suffix = f"  {DIM}{detail}{NC}" if detail else ""
            print(f"   {GREEN}{idx}){NC} {label}{suffix}")
        print_menu_footer()
        print_divider()
        raw = read_input(f" Select [1-{len(items)}, 0, q, default: {default}]: ").strip().lower()
        if raw == "0":
            return None
        if not raw:
            return default - 1
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        print(f"{RED}Invalid selection.{NC}")
        pause()


def _select_devices(devices_cfg: dict) -> list[str] | None:
    codes = ordered_devices(devices_cfg)
    if not codes:
        return []
    if len(codes) == 1:
        return codes
    all_num = len(codes) + 1
    while True:
        clear_screen()
        print_header("SELECT DEVICE(S)")
        for idx, code in enumerate(codes, 1):
            name = devices_cfg[code].get("name", code)
            print(f"   {GREEN}{idx}){NC} {code}  {DIM}{name}{NC}")
        print(f"   {GREEN}{all_num}){NC} {YELLOW}All Devices sequentially ({', '.join(codes)}){NC}")
        print_menu_footer()
        print_divider()
        raw = read_input(f" Select device(s) [1-{all_num}, comma-separated, 0, q, default: {all_num}]: ").strip().lower()
        if raw == "0":
            return None
        if not raw or raw == str(all_num):
            return codes
        picked: list[str] = []
        valid = True
        for tok in re.split(r"[\s,]+", raw):
            if tok == str(all_num):
                return codes
            if tok.isdigit() and 1 <= int(tok) <= len(codes):
                code = codes[int(tok) - 1]
                if code not in picked:
                    picked.append(code)
            else:
                valid = False
                break
        if valid and picked:
            return picked
        print(f"{RED}Invalid selection.{NC}")
        pause()


def _device_display(codes: list[str], devices_cfg: dict) -> str:
    if not codes:
        return ""
    if len(codes) == 1:
        code = codes[0]
        name = str(devices_cfg.get(code, {}).get("name") or "").strip()
        return f"{name} ({code})" if name and name != code else code
    return " / ".join(codes)


def _select_release_spec() -> dict | None:
    categories = [
        ("ROM", "rom"),
        ("Kernel", "kernel"),
        ("Recovery", "recovery"),
        ("Port ROM", "port_rom"),
        ("Linux OS", "linux"),
        ("Custom", "custom"),
    ]
    while True:
        cat_idx = _pick_from_list("TELEGRAM RELEASE POST - TYPE", [(label, "") for label, _ in categories])
        if cat_idx is None:
            return None
        cat_label, target_type = categories[cat_idx]

        if target_type == "custom":
            title = read_input("\n Title (e.g. Project Name v1.0, 0=Back, q=Quit): ").strip()
            if not title or title == "0":
                continue
            device_text = read_input(" Device(s) (0=Back, q=Quit): ").strip()
            if device_text == "0":
                continue
            version = read_input(" Android / OS Version (optional): ").strip()
            return {
                "target_type": "custom",
                "category_label": "Release",
                "title": title,
                "version": version,
                "variant": "",
                "flavor": "",
                "devices": [d.strip() for d in re.split(r"[/,]+", device_text) if d.strip()],
                "device_text": device_text,
                "hint": title,
            }

        cfg_map = load_config(target_type)
        keys = list(cfg_map.keys())
        while True:
            idx = _pick_from_list(
                f"SELECT {cat_label.upper()}",
                [(cfg_map[k].get("name", k), k) for k in keys],
            )
            if idx is None:
                break
            key = keys[idx]
            cfg = cfg_map[key]
            name = str(cfg.get("name") or key)
            version = ""
            flavor = ""
            variant = str(cfg.get("default_variant") or "")

            if target_type == "rom":
                versions = list((cfg.get("versions") or {}).keys())
                while True:
                    v_idx = _pick_from_list("SELECT ANDROID VERSION", [(f"Android {v}", "") for v in versions])
                    if v_idx is None:
                        break
                    version = str(versions[v_idx])
                    ver_cfg = cfg["versions"][version]
                    devices_cfg = ver_cfg.get("devices") or {}
                    title = f"{name} • Android {version}"
                    devices = _select_devices(devices_cfg)
                    if devices is None:
                        continue
                    return {
                        "target_type": target_type,
                        "category_label": cat_label,
                        "title": title,
                        "target_key": key,
                        "version": version,
                        "variant": variant,
                        "flavor": flavor,
                        "devices": devices,
                        "device_text": _device_display(devices, devices_cfg),
                        "hint": key,
                    }
            elif target_type == "kernel":
                versions = list((cfg.get("versions") or {}).keys())
                while True:
                    v_idx = _pick_from_list("SELECT ANDROID VERSION", [(f"Android {v}", "") for v in versions])
                    if v_idx is None:
                        break
                    version = str(versions[v_idx])
                    ver_cfg = cfg["versions"][version]
                    devices_cfg = ver_cfg.get("devices") or cfg.get("devices") or {}
                    flavor_map = ver_cfg.get("flavors") or {}
                    while True:
                        if flavor_map:
                            f_items = [("All configured flavors", "")]
                            f_keys = list(flavor_map.keys())
                            f_items.extend((flavor_map[fk].get("name", fk), fk) for fk in f_keys)
                            f_idx = _pick_from_list("SELECT KERNEL FLAVOR", f_items)
                            if f_idx is None:
                                break
                            flavor = (
                                str(flavor_map[f_keys[f_idx - 1]].get("zip_flavor") or flavor_map[f_keys[f_idx - 1]].get("name") or f_keys[f_idx - 1])
                                if f_idx > 0 else ""
                            )
                        title = f"{name} • {flavor} • A{version}" if flavor else f"{name} • Android {version}"
                        devices = _select_devices(devices_cfg)
                        if devices is None:
                            if flavor_map:
                                continue
                            break
                        return {
                            "target_type": target_type,
                            "category_label": cat_label,
                            "title": title,
                            "target_key": key,
                            "version": version,
                            "variant": variant,
                            "flavor": flavor,
                            "devices": devices,
                            "device_text": _device_display(devices, devices_cfg),
                            "hint": name,
                        }
            else:
                devices_cfg = cfg.get("devices") or {}
                rel = str(cfg.get("artifact_release") or "").strip()
                title = f"{name} {rel}".strip()
                devices = _select_devices(devices_cfg)
                if devices is None:
                    continue
                return {
                    "target_type": target_type,
                    "category_label": cat_label,
                    "title": title,
                    "target_key": key,
                    "version": version,
                    "variant": variant,
                    "flavor": flavor,
                    "devices": devices,
                    "device_text": _device_display(devices, devices_cfg),
                    "hint": key if target_type == "recovery" else name,
                }


def build_post_content(spec: dict) -> tuple[str, list[list[dict[str, str]]]]:
    """Build Telegram HTML text and inline URL buttons from release metadata."""
    esc = html.escape
    today = spec.get("date") or datetime.now().strftime("%d %b %Y")
    title = spec["title"]
    rel_ver = str(spec.get("release_version") or "").strip()
    if rel_ver and rel_ver.lower() not in title.lower():
        if "•" in title:
            left, right = title.split("•", 1)
            title = f"{left.strip()} {rel_ver} • {right.strip()}"
        else:
            title = f"{title} {rel_ver}"
    status = spec.get("status") or "UNOFFICIAL"
    device_text = spec.get("device_text") or ""
    version = spec.get("version") or ""
    variant = spec.get("variant") or ""
    flavor = spec.get("flavor") or ""
    maintainer = spec.get("maintainer") or ""
    notes: list[str] = spec.get("notes") or []

    header_icon = {
        "rom": "📱",
        "kernel": "⚡",
        "recovery": "🛠",
        "port_rom": "📦",
        "linux": "🐧",
    }.get(spec.get("target_type", ""), "🚀")

    lines = [
        f"{header_icon} <b>{esc(title)}</b> | <b>{esc(status)}</b>",
    ]
    if version and f"Android {version}" not in title and f"A{version}" not in title:
        lines.append(f"<b>Android:</b> {esc(version)}")
    if device_text:
        lines.append(f"<b>Device:</b> {esc(device_text)}")
    lines.append(f"<b>Build Date:</b> {esc(today)}")
    if flavor and flavor not in title:
        lines.append(f"<b>Flavor:</b> {esc(flavor)}")
    if maintainer:
        m_url = spec.get("maintainer_url") or ""
        if m_url:
            lines.append(f'<b>Maintainer:</b> <a href="{esc(m_url, quote=True)}">{esc(maintainer)}</a>')
        else:
            lines.append(f"<b>Maintainer:</b> {esc(maintainer)}")

    if notes:
        lines.append("")
        lines.append("<b>Changelog / Notes:</b>")
        for note in notes:
            bullet = note if note.lstrip().startswith(("•", "-", "*")) else f"• {note}"
            lines.append(esc(bullet))

    # Clean layout: download links in pairs, then Screenshots / XDA / Support each full-width.
    buttons: list[list[dict[str, str]]] = []
    dl_items: list[dict[str, str]] = []
    if spec.get("sf_url"):
        dl_items.append({"text": "📥 SourceForge", "url": spec["sf_url"]})
    for extra in spec.get("more_links") or []:
        if isinstance(extra, dict) and extra.get("url"):
            dl_items.append({"text": extra.get("text") or "📥 Mirror", "url": extra["url"]})
    for i in range(0, len(dl_items), 2):
        buttons.append(dl_items[i : i + 2])

    # Only link to a specific screenshots post URL (never the bare channel URL).
    ss_post_url = spec.get("screenshots_post_url") or ""
    if ss_post_url:
        buttons.append([{"text": "📸 Screenshots", "url": ss_post_url}])
    if spec.get("xda_url"):
        buttons.append([{"text": "🧵 XDA Thread", "url": spec["xda_url"]}])
    if spec.get("support_url"):
        buttons.append([{"text": "💬 Support Group", "url": spec["support_url"]}])

    # Auto-generated hashtags (deduped, order-preserving).
    tags: list[str] = []
    base_name = spec["title"].split("•", 1)[0].strip()
    for raw_tag in (base_name, *(spec.get("devices") or []), f"Android{version}" if version else "", flavor, status):
        slug = _tag_slug(raw_tag)
        if slug:
            tag = f"#{slug}"
            if tag.lower() not in {t.lower() for t in tags}:
                tags.append(tag)
    if tags:
        lines.append("")
        lines.append(" ".join(tags))

    return "\n".join(lines), buttons


def _tg_api_json(token: str, method: str, payload: dict) -> tuple[bool, str]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TELEGRAM_API_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if body.get("ok"):
            return True, ""
        return False, str(body.get("description") or body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, str(exc)


def _tg_api_photo_upload(token: str, chat_id: str, photo_path: Path, caption: str, reply_markup: dict | None) -> tuple[bool, str]:
    boundary = f"----gcpform{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", chat_id)
    add_field("caption", caption)
    add_field("parse_mode", "HTML")
    if reply_markup:
        add_field("reply_markup", json.dumps(reply_markup))

    ctype = mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream"
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{photo_path.name}\"\r\n"
        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        + photo_path.read_bytes()
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))

    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TELEGRAM_API_TIMEOUT + 15) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if body.get("ok"):
            return True, ""
        return False, str(body.get("description") or body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, str(exc)


def send_release_post(
    token: str,
    chat_id: str,
    text_html: str,
    buttons: list[list[dict[str, str]]],
    *,
    banner: str = "",
) -> tuple[bool, str]:
    reply_markup = {"inline_keyboard": buttons} if buttons else None
    banner = (banner or "").strip()
    if banner:
        if len(text_html) > TELEGRAM_CAPTION_LIMIT:
            return False, f"Caption is {len(text_html)} chars (Telegram photo caption limit is {TELEGRAM_CAPTION_LIMIT}). Shorten notes or remove banner."
        if re.match(r"^https?://", banner, re.IGNORECASE):
            payload: dict = {
                "chat_id": chat_id,
                "photo": banner,
                "caption": text_html,
                "parse_mode": "HTML",
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            return _tg_api_json(token, "sendPhoto", payload)
        photo_path = Path(banner).expanduser()
        if not photo_path.is_file():
            return False, f"Banner file not found: {photo_path}"
        return _tg_api_photo_upload(token, chat_id, photo_path, text_html, reply_markup)

    if len(text_html) > TELEGRAM_TEXT_LIMIT:
        return False, f"Message is {len(text_html)} chars (Telegram limit is {TELEGRAM_TEXT_LIMIT})."
    payload = {
        "chat_id": chat_id,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _tg_api_json(token, "sendMessage", payload)


def send_screenshots_album(
    token: str,
    chat_id: str,
    photos: list[Path],
    caption_html: str,
) -> tuple[bool, str, int | None]:
    """Upload screenshot images as Telegram media group album(s) (max 10 per album)."""
    first_msg_id: int | None = None
    for offset in range(0, len(photos), 10):
        chunk = photos[offset : offset + 10]
        boundary = f"----gcpalbum{uuid.uuid4().hex}"
        parts: list[bytes] = []

        def add_field(name: str, value: str) -> None:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
            )

        media = []
        for idx, photo in enumerate(chunk):
            item: dict = {"type": "photo", "media": f"attach://photo{idx}"}
            if offset == 0 and idx == 0 and caption_html:
                item["caption"] = caption_html[:TELEGRAM_CAPTION_LIMIT]
                item["parse_mode"] = "HTML"
            media.append(item)

        add_field("chat_id", chat_id)
        add_field("media", json.dumps(media))
        for idx, photo in enumerate(chunk):
            ctype = mimetypes.guess_type(photo.name)[0] or "application/octet-stream"
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo{idx}\"; filename=\"{photo.name}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
                + photo.read_bytes()
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))

        url = f"https://api.telegram.org/bot{token}/sendMediaGroup"
        req = urllib.request.Request(
            url,
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=TELEGRAM_API_TIMEOUT + 30) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not body.get("ok"):
                return False, str(body.get("description") or body), first_msg_id
            result = body.get("result") or []
            if first_msg_id is None and isinstance(result, list) and result:
                first_msg_id = result[0].get("message_id")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            return False, f"HTTP {exc.code}: {detail}", first_msg_id
        except Exception as exc:
            return False, str(exc), first_msg_id
    return True, "", first_msg_id


def _build_ss_caption(spec: dict) -> str:
    esc = html.escape
    tags = []
    base = spec["title"].split("•", 1)[0].strip()
    for raw in (base, *(spec.get("devices") or []), f"Android{spec['version']}" if spec.get("version") else ""):
        slug = _tag_slug(raw)
        if slug:
            tag = f"#{slug}"
            if tag.lower() not in {t.lower() for t in tags}:
                tags.append(tag)
    line = f"📸 <b>{esc(spec['title'])}</b> | Screenshots"
    return f"{line}\n\n{' '.join(tags)}" if tags else line


def _prompt_links_and_details(spec: dict) -> str:
    """Prompt for per-release links & notes; returns 'ok', 'back', or 'abort'."""
    clear_screen()
    print_header("TELEGRAM RELEASE POST - LINKS & DETAILS")
    print(f" {BOLD}Release:{NC} {spec['title']}")
    if spec.get("device_text"):
        print(f" {BOLD}Device :{NC} {spec['device_text']}")
    assets = _discover_post_assets(spec.get("target_key", ""), spec.get("version", ""))
    banner_def = str(assets["banner"]) if assets["banner"] else ""
    ss_files: list[Path] = assets["screenshots"]
    spec["screenshots"] = ss_files
    if assets["folder"]:
        found_bits = []
        if assets["banner"]:
            found_bits.append(f"banner={assets['banner'].name}")
        if ss_files:
            found_bits.append(f"{len(ss_files)} screenshot(s)")
        print(f" {BOLD}Assets :{NC} {CYAN}{assets['folder']}{NC} ({', '.join(found_bits) or 'no images'})")
    print(f"\n {DIM}Press Enter to skip optional fields (0=back, e=abort, q=quit):{NC}\n")

    def _ask(prompt_str: str) -> str:
        val = read_input(prompt_str).strip()
        low = val.lower()
        if low == "0":
            return "__BACK__"
        if low == "e":
            return "__ABORT__"
        return val

    raw_sf = _ask(" SourceForge link [optional]: ")
    if raw_sf in ("__BACK__", "__ABORT__"):
        return "back" if raw_sf == "__BACK__" else "abort"
    spec["sf_url"] = _clean_url(raw_sf)

    raw_more = _ask(" More download links, comma-separated [optional]: ")
    if raw_more in ("__BACK__", "__ABORT__"):
        return "back" if raw_more == "__BACK__" else "abort"
    spec["more_links"] = _parse_more_links(raw_more)

    meta_url = spec["sf_url"] or (spec["more_links"][0]["url"] if spec["more_links"] else "")
    if meta_url:
        sf_meta = _extract_sf_meta(meta_url, spec.get("version", ""), spec.get("devices") or [])
        if sf_meta.get("release_version"):
            spec["release_version"] = sf_meta["release_version"]
        if sf_meta.get("build_date"):
            spec["date"] = sf_meta["build_date"]
        if sf_meta.get("release_version") or sf_meta.get("build_date"):
            parts = []
            if sf_meta.get("release_version"):
                parts.append(f"version={sf_meta['release_version']}")
            if sf_meta.get("build_date"):
                parts.append(f"date={sf_meta['build_date']}")
            print(f" {DIM}Detected from link: {', '.join(parts)}{NC}")

    raw_xda = _ask(" XDA Thread link [optional]: ")
    if raw_xda in ("__BACK__", "__ABORT__"):
        return "back" if raw_xda == "__BACK__" else "abort"
    spec["xda_url"] = _clean_url(raw_xda)

    spec["banner"] = banner_def
    raw_status = _ask(f" Status tag [default: {spec.get('status') or 'UNOFFICIAL'}]: ")
    if raw_status in ("__BACK__", "__ABORT__"):
        return "back" if raw_status == "__BACK__" else "abort"
    spec["status"] = raw_status or (spec.get("status") or "UNOFFICIAL")
    spec["maintainer"] = os.environ.get("TELEGRAM_MAINTAINER", "").strip()
    spec["maintainer_url"] = _clean_maintainer_url(os.environ.get("TELEGRAM_MAINTAINER_URL", "").strip())
    spec["support_url"] = _clean_url(os.environ.get("TELEGRAM_SUPPORT_URL", "").strip())
    spec["screenshots_url"] = _clean_url(os.environ.get("TELEGRAM_SCREENSHOTS_URL", "").strip())
    spec["screenshots_post_url"] = ""
    spec["post_screenshots"] = False
    if ss_files and _ss_chat_id_from_url(spec["screenshots_url"]):
        ss_ch = _ss_chat_id_from_url(spec["screenshots_url"])
        ans = _ask(f" Post {len(ss_files)} screenshot(s) to {ss_ch}? [Y/n]: ")
        if ans in ("__BACK__", "__ABORT__"):
            return "back" if ans == "__BACK__" else "abort"
        spec["post_screenshots"] = ans.lower() not in ("n", "no")
    if not spec["post_screenshots"]:
        raw_ss = _ask(" Screenshots post link [optional]: ")
        if raw_ss in ("__BACK__", "__ABORT__"):
            return "back" if raw_ss == "__BACK__" else "abort"
        spec["screenshots_post_url"] = _clean_url(raw_ss)
    print()
    spec["notes"] = _read_multiline(" Changelog / Notes (optional):")
    return "ok"


def _render_preview(
    text_html: str,
    buttons: list[list[dict[str, str]]],
    channel_id: str,
    banner: str,
    spec: dict | None = None,
) -> None:
    clear_screen()
    print_header("PREVIEW TELEGRAM RELEASE POST")
    print(f" {BOLD}Target Channel:{NC} {CYAN}{channel_id or '(not set)'}{NC}")
    if banner:
        print(f" {BOLD}Banner        :{NC} {banner}")
    if spec and spec.get("post_screenshots") and spec.get("screenshots"):
        ss_ch = _ss_chat_id_from_url(spec.get("screenshots_url", ""))
        names = ", ".join(p.name for p in spec["screenshots"][:5])
        more = f" +{len(spec['screenshots']) - 5} more" if len(spec["screenshots"]) > 5 else ""
        print(f" {BOLD}Screenshots   :{NC} {CYAN}{len(spec['screenshots'])} -> {ss_ch}{NC} ({names}{more})")
    print_thin_divider()
    plain = html.unescape(re.sub(r"</?(?:b|i|code|pre|a)[^>]*>", "", text_html))
    print(plain)
    if buttons or (spec and spec.get("post_screenshots") and not spec.get("screenshots_post_url")):
        print_thin_divider()
        print(f" {BOLD}Buttons:{NC}")
        for row in buttons:
            print("   " + "  |  ".join(f"[{b['text']}] -> {DIM}{b['url']}{NC}" for b in row))
        if spec and spec.get("post_screenshots") and not spec.get("screenshots_post_url"):
            ss_ch = _ss_chat_id_from_url(spec.get("screenshots_url", ""))
            print(f"   [📸 Screenshots] -> {DIM}(auto post link after uploading to {ss_ch}){NC}")
    print_thin_divider()


def submenu_tg_post() -> None:
    """Main-menu entry point: compose, preview, and publish a release post to Telegram."""
    load_local_env()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        clear_screen()
        print_header("POST RELEASE TO TELEGRAM")
        print(f" {RED}>>> TELEGRAM_BOT_TOKEN is not set in .env.{NC}")
        pause()
        return

    while True:
        spec = _select_release_spec()
        if not spec:
            return

        nav = _prompt_links_and_details(spec)
        if nav == "abort":
            return
        if nav == "back":
            continue
        channel_id = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
        private_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip().split(",")[0].strip()

        while True:
            text_html, buttons = build_post_content(spec)
            _render_preview(text_html, buttons, channel_id, spec.get("banner", ""), spec=spec)
            print(f"   {GREEN}1){NC} Post to Channel ({channel_id or 'enter channel ID'})")
            if private_chat_id:
                print(f"   {GREEN}2){NC} Send Test to Private Chat ({private_chat_id})")
            print(f"   {GREEN}3){NC} Edit Links / Details")
            print(f"   {GREEN}4){NC} Change Target Channel")
            print_menu_footer(show_reload=True)
            print_divider()

            choice = read_input(" Select option [0-4, r, q, default: 0]: ").strip().lower() or "0"
            if choice == "0":
                break
            if choice in ("r", "reload", "refresh"):
                meta_url = spec.get("sf_url") or (spec["more_links"][0]["url"] if spec.get("more_links") else "")
                if meta_url:
                    sf_meta = _extract_sf_meta(meta_url, spec.get("version", ""), spec.get("devices") or [])
                    if sf_meta.get("release_version"):
                        spec["release_version"] = sf_meta["release_version"]
                    if sf_meta.get("build_date"):
                        spec["date"] = sf_meta["build_date"]
                assets = _discover_post_assets(spec.get("target_key", ""), spec.get("version", ""))
                spec["banner"] = str(assets["banner"]) if assets["banner"] else ""
                spec["screenshots"] = assets["screenshots"]
                continue
            if choice == "3":
                if _prompt_links_and_details(spec) == "abort":
                    return
                continue
            if choice == "4":
                new_ch = read_input(" Enter channel @username or -100... ID: ").strip()
                if new_ch and new_ch != "0":
                    channel_id = new_ch
                continue
            if choice == "2" and private_chat_id:
                if spec.get("post_screenshots") and spec.get("screenshots"):
                    ss_ok, ss_err, _ = send_screenshots_album(token, private_chat_id, spec["screenshots"], _build_ss_caption(spec))
                    if not ss_ok:
                        print(f"\n {RED}>>> Test screenshots failed: {ss_err}{NC}")
                ok, err = send_release_post(token, private_chat_id, text_html, buttons, banner=spec.get("banner", ""))
                print(f"\n {GREEN}>>> Test post sent to {private_chat_id}!{NC}" if ok else f"\n {RED}>>> Failed: {err}{NC}")
                pause()
                continue
            if choice == "1":
                if not channel_id:
                    channel_id = read_input(" Enter channel @username or -100... ID: ").strip()
                    if not channel_id or channel_id == "0":
                        continue
                confirm = read_input(f" Publish to {channel_id}? [y/N]: ").strip().lower()
                if confirm not in ("y", "yes"):
                    continue
                post_spec = dict(spec)
                if spec.get("post_screenshots") and spec.get("screenshots"):
                    ss_ch = _ss_chat_id_from_url(spec.get("screenshots_url", ""))
                    if ss_ch:
                        print(f"\n {CYAN}>>> Uploading {len(spec['screenshots'])} screenshot(s) to {ss_ch}...{NC}")
                        ss_ok, ss_err, first_id = send_screenshots_album(token, ss_ch, spec["screenshots"], _build_ss_caption(spec))
                        if ss_ok and first_id:
                            post_spec["screenshots_post_url"] = f"https://t.me/{ss_ch.lstrip('@')}/{first_id}"
                            print(f" {GREEN}>>> Screenshots posted: {post_spec['screenshots_post_url']}{NC}")
                        elif not ss_ok:
                            print(f" {RED}>>> Screenshots upload failed: {ss_err}{NC}")
                            cont = read_input(" Continue posting main release without updating screenshots link? [y/N]: ").strip().lower()
                            if cont not in ("y", "yes"):
                                continue
                post_html, post_buttons = build_post_content(post_spec)
                ok, err = send_release_post(token, channel_id, post_html, post_buttons, banner=post_spec.get("banner", ""))
                if ok:
                    print(f"\n {GREEN}>>> Posted to {channel_id}!{NC}")
                    pause()
                    return
                print(f"\n {RED}>>> Failed to post: {err}{NC}")
                pause()

"""Donor preset resolution, live OTA endpoint queries, Git-LFS dump cloning, and downloads."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from builders.common import run_command

_OPLUS_ID_HEADER = "oplus-ota|16001011"
_XIAOMI_LATEST_YML = "https://raw.githubusercontent.com/XiaomiFirmwareUpdater/miui-updates-tracker/master/data/latest.yml"
_PIXEL_OTA_INDEX = "https://developers.google.com/android/ota"
_DANIELE_OTA_API = "https://roms.danielspringer.at/api/ota.php"
_LOLINET_BASE = "https://mirrors.lolinet.com/firmware/lenomola"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_donor_preset(donor_input: str, oem_cfg: dict) -> tuple[str, str, str]:
    """Resolve ``auto`` / ``preset:N`` inputs against ``oem_cfg['donor_presets']``.

    Returns ``(source_spec, fallback_url, display_label)``.
    """
    raw = (donor_input or "").strip()
    presets = oem_cfg.get("donor_presets") or []
    if raw.lower() in ("", "auto", "default"):
        if not presets:
            raise ValueError(
                f"No default donor presets configured for {oem_cfg.get('name', 'this OEM')}; pass --donor <url_or_path>."
            )
        p = presets[0]
        return p["source"], p.get("fallback_url", ""), p.get("label", p["source"])
    m = re.fullmatch(r"preset:(\d+)", raw, re.IGNORECASE)
    if m:
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(presets):
            p = presets[idx]
            return p["source"], p.get("fallback_url", ""), p.get("label", p["source"])
        raise IndexError(f"Donor preset #{m.group(1)} out of range (1..{len(presets)}).")
    return raw, "", raw


def _http_get_text(url: str, *, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    hdrs = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) gcp-rom-kitchen/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _resolve_scheme_url(
    spec: str, fallback: str = "", target_cfg: dict | None = None,
) -> tuple[str, str]:
    """Resolve dynamic donor schemes (danielspringer://, xmfirmware://, pixelota://, lolinet://).

    Returns ``(download_url, cache_filename_hint)``.
    """
    target_cfg = target_cfg or {}
    android_version = str(target_cfg.get("android_version", "")).strip()
    if spec.startswith(("danielspringer://", "xmfirmware://", "pixelota://", "lolinet://")) and not android_version:
        raise ValueError(f"No Android version configured for donor source '{spec.split('://', 1)[0]}'.")
    if spec.startswith("danielspringer://"):
        model = spec.split("://", 1)[1].strip()
        try:
            payload = json.loads(_http_get_text(f"{_DANIELE_OTA_API}?model={urllib.parse.quote(model)}&latest=1"))
            rels = payload.get("releases") or []
            matching_releases = [
                release for release in rels
                if android_version and f"_{android_version}." in str(release.get("version", ""))
            ] or rels
            if not matching_releases:
                raise RuntimeError(f"No releases returned by danielspringer API for {model}")
            rel = matching_releases[0]
            gate = rel["source_url"]
            ver_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", str(rel.get("version") or model))
            opener = urllib.request.build_opener(_NoRedirectHandler)
            req = urllib.request.Request(
                gate,
                headers={
                    "userId": _OPLUS_ID_HEADER,
                    "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
                    "Accept": "*/*",
                },
            )
            try:
                resp = opener.open(req, timeout=15)
                cdn = resp.geturl()
            except urllib.error.HTTPError as err:
                cdn = err.headers.get("Location") or ""
            if not cdn:
                raise RuntimeError(f"Oplus downloadCheck gate returned no Location for {model}")
            return cdn, f"{ver_tag}.zip"
        except Exception as exc:
            if fallback:
                print(f">>> [WARN] danielspringer lookup failed ({exc}); using fallback URL.", flush=True)
                return fallback, ""
            raise

    if spec.startswith("xmfirmware://"):
        codename = spec.split("://", 1)[1].strip()
        try:
            yml = _http_get_text(_XIAOMI_LATEST_YML, timeout=25)
            version_pattern = rf"-{re.escape(android_version)}(?:\.0)?-"
            matches = re.findall(rf"https://[^\s]+{re.escape(codename)}[^\s]*{version_pattern}[^\s]+\.zip", yml)
            if matches:
                return matches[-1], ""
        except Exception as exc:
            print(f">>> [WARN] XiaomiFirmwareUpdater lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find a matching firmware build for '{codename}'.")

    if spec.startswith("pixelota://"):
        codename = spec.split("://", 1)[1].strip()
        try:
            html = _http_get_text(_PIXEL_OTA_INDEX, headers={"Cookie": "devsite_wall_acks=nexus-ota-tos"}, timeout=25)
            urls = re.findall(rf"https://dl\.google\.com/dl/android/aosp/{re.escape(codename)}-ota-[^\"<>]+\.zip", html)
            build_tags = [str(tag).lower() for tag in target_cfg.get("ota_build_tags", [])]
            matching_urls = [
                url for url in urls
                if any(f"-{tag}." in url.lower() for tag in build_tags)
            ] or urls
            if matching_urls:
                return matching_urls[-1], ""
        except Exception as exc:
            print(f">>> [WARN] Pixel OTA lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find an OTA package for '{codename}'.")

    if spec.startswith("lolinet://"):
        rel_path = spec.split("://", 1)[1].strip("/")
        try:
            html = _http_get_text(f"{_LOLINET_BASE}/{rel_path}/", timeout=20)
            version_pattern = re.escape(android_version)
            zips = re.findall(rf'href="([^"]+_{version_pattern}_[^"]+\.zip)"', html)
            if zips:
                href = zips[-1]
                full = href if href.startswith("http") else f"https://mirrors.lolinet.com{href}"
                return full, ""
        except Exception as exc:
            print(f">>> [WARN] lolinet index lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find a firmware package under '{rel_path}'.")

    return spec, ""


def _clone_git_donor(git_spec: str, donor_dir: Path) -> Path:
    """Shallow-clone an Android-Dumps Git repository (with Git LFS support)."""
    raw_url = git_spec.removeprefix("git+").strip()
    branch = ""
    if "#" in raw_url:
        raw_url, branch = raw_url.split("#", 1)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", "_".join(raw_url.rstrip("/").split("/")[-2:])).removesuffix("_git")
    dest = donor_dir / f"dump_{slug}"
    if (dest / "system").is_dir():
        print(f">>> Reusing cached Git firmware dump: {dest}", flush=True)
        return dest
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    b_flag = f"--branch {shlex.quote(branch)} --single-branch" if branch else ""
    run_command(
        f"git clone --depth=1 {b_flag} {shlex.quote(raw_url)} {shlex.quote(str(dest))} && "
        f"(cd {shlex.quote(str(dest))} && git lfs install --local && git lfs pull)",
        label=f">>> Cloning firmware dump ({raw_url})",
    )
    return dest


def fetch_or_resolve_donor(donor_input: str, donor_dir: Path, oem_cfg: dict | None = None) -> Path:
    """Resolve preset/URI/local path and download or clone the configured donor package."""
    donor_dir.mkdir(parents=True, exist_ok=True)
    spec, fallback, label = resolve_donor_preset(donor_input, oem_cfg or {})
    print(f">>> Donor target: {label}", flush=True)

    if spec.startswith("git+") or (spec.startswith(("http://", "https://")) and spec.rstrip("/").endswith(".git")):
        return _clone_git_donor(spec, donor_dir)

    resolved_url, fname_hint = _resolve_scheme_url(spec, fallback=fallback, target_cfg=oem_cfg)

    if resolved_url.startswith(("http://", "https://")):
        fname = fname_hint or resolved_url.split("?", 1)[0].rstrip("/").split("/")[-1] or f"donor_{int(time.time())}.zip"
        dest = donor_dir / fname
        if dest.is_file() and dest.stat().st_size > 100 * 1024 * 1024 and zipfile.is_zipfile(dest):
            print(f">>> Reusing cached donor package: {dest}", flush=True)
            return dest
        header_arg = f"--header={shlex.quote('userId: ' + _OPLUS_ID_HEADER)}" if "allawn" in resolved_url else ""
        if shutil.which("aria2c"):
            rc = run_command(
                f"aria2c -x 16 -s 16 -c {header_arg} -d {shlex.quote(str(donor_dir))} -o {shlex.quote(fname)} {shlex.quote(resolved_url)}",
                label=f">>> Downloading donor ROM via aria2c ({fname})",
                check=False,
            )
            if rc == 0 and dest.is_file() and zipfile.is_zipfile(dest):
                return dest
        curl_hdr = f"-H {shlex.quote('userId: ' + _OPLUS_ID_HEADER)}" if "allawn" in resolved_url else ""
        run_command(
            f"curl -fSL -C - {curl_hdr} {shlex.quote(resolved_url)} -o {shlex.quote(str(dest))}",
            label=f">>> Downloading donor ROM via curl ({fname})",
        )
        return dest

    for cand in (Path(resolved_url), donor_dir / resolved_url):
        if cand.exists():
            return cand
    raise FileNotFoundError(f"Donor ROM path not found on VM: {resolved_url}")

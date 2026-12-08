"""Android 16 OEM Port Kitchen builder (OxygenOS, ColorOS, Realme UI, HyperOS, OneUI)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from builders.common import (
    banner,
    clean_sources,
    clone_local_manifest,
    invoke_helper,
    repo_init,
    run_command,
    sync_sources,
    upload_artifacts,
)
from builders.rom import compile_rom, rom_lunch_targets
from shared.config import load_config, resolve_entry

BASE_PARTITIONS = ("boot.img", "dtbo.img", "vendor.img", "odm.img", "vbmeta.img")
SPARSE_HEADER_MAGIC = 0xED26FF3A
EXT4_SUPER_MAGIC = 0xEF53
EROFS_SUPER_MAGIC = 0xE0F5E1E2
_PAYLOAD_DUMPER_RELEASES = "https://api.github.com/repos/ssut/payload-dumper-go/releases/latest"
_OPLUS_ID_HEADER = "oplus-ota|16001011"
_XIAOMI_LATEST_YML = "https://raw.githubusercontent.com/XiaomiFirmwareUpdater/miui-updates-tracker/master/data/latest.yml"
_PIXEL_OTA_INDEX = "https://developers.google.com/android/ota"
_DANIELE_OTA_API = "https://roms.danielspringer.at/api/ota.php"
_LOLINET_BASE = "https://mirrors.lolinet.com/firmware/lenomola"


def _locate_host_tool(name: str, work_dir: Path | None = None) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    candidates: list[Path] = [Path("/mnt/port-rom/.tools") / name, Path("/usr/local/bin") / name]
    if work_dir:
        candidates.append(work_dir / ".tools" / name)
    for rom_root in Path("/mnt/rom").glob("*/out/host/linux-x86/bin"):
        candidates.append(rom_root / name)
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _ensure_payload_dumper(tools_dir: Path) -> str:
    existing = _locate_host_tool("payload-dumper-go")
    if existing:
        return existing

    tools_dir.mkdir(parents=True, exist_ok=True)
    bin_path = tools_dir / "payload-dumper-go"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return str(bin_path)

    arch = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
    req = urllib.request.Request(_PAYLOAD_DUMPER_RELEASES, headers={"User-Agent": "gcp-rom-kitchen/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        release = json.loads(resp.read().decode("utf-8"))
    asset_url = next(
        (
            a["browser_download_url"]
            for a in release.get("assets", [])
            if f"linux_{arch}.tar.gz" in a.get("name", "").lower()
        ),
        "",
    )
    if not asset_url:
        raise RuntimeError(f"Could not find payload-dumper-go Linux {arch} release asset.")

    archive = tools_dir / "payload-dumper-go.tar.gz"
    run_command(
        f"curl -fsSL {shlex.quote(asset_url)} -o {shlex.quote(str(archive))} && "
        f"tar -xzf {shlex.quote(str(archive))} -C {shlex.quote(str(tools_dir))} && "
        f"chmod +x {shlex.quote(str(bin_path))}",
        label=">>> Installing payload-dumper-go into /mnt/port-rom/.tools",
    )
    archive.unlink(missing_ok=True)
    return str(bin_path)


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
            raise ValueError(f"No default donor presets configured for {oem_cfg.get('name', 'this OEM')}; pass --donor <url_or_path>.")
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


def _resolve_scheme_url(spec: str, fallback: str = "") -> tuple[str, str]:
    """Resolve dynamic donor schemes (danielspringer://, xmfirmware://, pixelota://, lolinet://).

    Returns ``(download_url, cache_filename_hint)``.
    """
    if spec.startswith("danielspringer://"):
        model = spec.split("://", 1)[1].strip()
        try:
            payload = json.loads(_http_get_text(f"{_DANIELE_OTA_API}?model={urllib.parse.quote(model)}&latest=1"))
            rels = payload.get("releases") or []
            a16 = [r for r in rels if "_16." in str(r.get("version", ""))] or rels
            if not a16:
                raise RuntimeError(f"No releases returned by danielspringer API for {model}")
            rel = a16[0]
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
            matches = re.findall(rf"https://[^\s]+{re.escape(codename)}[^\s]*-16\.0-[^\s]+\.zip", yml)
            if matches:
                return matches[-1], ""
        except Exception as exc:
            print(f">>> [WARN] XiaomiFirmwareUpdater lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find Android 16 HyperOS build for '{codename}'.")

    if spec.startswith("pixelota://"):
        codename = spec.split("://", 1)[1].strip()
        try:
            html = _http_get_text(_PIXEL_OTA_INDEX, headers={"Cookie": "devsite_wall_acks=nexus-ota-tos"}, timeout=25)
            urls = re.findall(rf"https://dl\.google\.com/dl/android/aosp/{re.escape(codename)}-ota-[^\"<>]+\.zip", html)
            a16 = [u for u in urls if any(k in u.lower() for k in ("-bp2a.", "-bp3a.", "-bp4a."))] or urls
            if a16:
                return a16[-1], ""
        except Exception as exc:
            print(f">>> [WARN] Pixel OTA lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find Android 16 Pixel OTA URL for '{codename}'.")

    if spec.startswith("lolinet://"):
        rel_path = spec.split("://", 1)[1].strip("/")
        try:
            html = _http_get_text(f"{_LOLINET_BASE}/{rel_path}/", timeout=20)
            zips = re.findall(r'href="([^"]+_16_[^"]+\.zip)"', html)
            if zips:
                href = zips[-1]
                full = href if href.startswith("http") else f"https://mirrors.lolinet.com{href}"
                return full, ""
        except Exception as exc:
            print(f">>> [WARN] lolinet index lookup failed ({exc}).", flush=True)
        if fallback:
            return fallback, ""
        raise RuntimeError(f"Could not find Android 16 Moto package under '{rel_path}'.")

    return spec, ""


def _clone_git_donor(git_spec: str, donor_dir: Path) -> Path:
    """Shallow-clone an Android-Dumps Git repository (with Git LFS support)."""
    raw_url = git_spec.removeprefix("git+").strip()
    branch = ""
    if "#" in raw_url:
        raw_url, branch = raw_url.split("#", 1)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_url.rstrip("/").split("/")[-2:] and "_".join(raw_url.rstrip("/").split("/")[-2:])).removesuffix("_git")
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


def _fetch_or_resolve_donor(donor_input: str, donor_dir: Path, oem_cfg: dict | None = None) -> Path:
    donor_dir.mkdir(parents=True, exist_ok=True)
    spec, fallback, label = resolve_donor_preset(donor_input, oem_cfg or {})
    print(f">>> Donor target: {label}", flush=True)

    if spec.startswith("git+") or (spec.startswith(("http://", "https://")) and spec.rstrip("/").endswith(".git")):
        return _clone_git_donor(spec, donor_dir)

    resolved_url, fname_hint = _resolve_scheme_url(spec, fallback=fallback)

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

    for cand in (Path(resolved_url), Path("/mnt/port-rom/donors") / resolved_url, donor_dir / resolved_url):
        if cand.exists():
            return cand
    raise FileNotFoundError(f"Donor ROM path not found on VM: {resolved_url}")


def _sdat2img(transfer_list: Path, new_dat: Path, output_img: Path) -> Path:
    """Convert Android sparse data (.new.dat + .transfer.list) to a raw ext4 image."""
    BLOCK_SIZE = 4096
    lines = transfer_list.read_text(encoding="utf-8", errors="ignore").splitlines()
    if len(lines) < 2:
        raise RuntimeError(f"Invalid transfer list: {transfer_list}")
    version = int(lines[0].strip())
    idx = 4 if version >= 2 else 2

    def _rangeset(src: str) -> list[tuple[int, int]]:
        parts = [int(x) for x in src.split(",")]
        return [(parts[i], parts[i + 1]) for i in range(1, len(parts), 2)]

    max_block = 0
    commands: list[tuple[str, list[tuple[int, int]]]] = []
    for line in lines[idx:]:
        tokens = line.strip().split(" ", 1)
        cmd = tokens[0]
        if cmd in ("erase", "new", "zero") and len(tokens) == 2:
            ranges = _rangeset(tokens[1])
            commands.append((cmd, ranges))
            for _, end in ranges:
                if end > max_block:
                    max_block = end

    with new_dat.open("rb") as src_f, output_img.open("wb") as out_f:
        out_f.truncate(max_block * BLOCK_SIZE)
        for cmd, ranges in commands:
            if cmd != "new":
                continue
            for begin, end in ranges:
                out_f.seek(begin * BLOCK_SIZE)
                blocks = end - begin
                while blocks > 0:
                    chunk = min(blocks, 1024)
                    data = src_f.read(chunk * BLOCK_SIZE)
                    out_f.write(data)
                    blocks -= chunk
    return output_img


def _unsparse_if_needed(img_path: Path, work_dir: Path) -> Path:
    with img_path.open("rb") as fh:
        header = fh.read(4)
    if len(header) == 4 and struct.unpack("<I", header)[0] == SPARSE_HEADER_MAGIC:
        simg2img = _locate_host_tool("simg2img", work_dir)
        if not simg2img:
            raise RuntimeError(f"{img_path.name} is Android sparse image but simg2img was not found.")
        raw_path = img_path.with_suffix(".raw.img")
        run_command(
            f"{shlex.quote(simg2img)} {shlex.quote(str(img_path))} {shlex.quote(str(raw_path))}",
            label=f">>> Converting sparse image: {img_path.name}",
        )
        img_path.unlink(missing_ok=True)
        raw_path.rename(img_path)
    return img_path


def _detect_fs_type(img_path: Path) -> str:
    size = img_path.stat().st_size
    with img_path.open("rb") as fh:
        if size >= 2048:
            fh.seek(1024)
            erofs_buf = fh.read(4)
            if len(erofs_buf) == 4 and struct.unpack("<I", erofs_buf)[0] == EROFS_SUPER_MAGIC:
                return "erofs"
            fh.seek(1024 + 0x38)
            ext4_buf = fh.read(2)
            if len(ext4_buf) == 2 and struct.unpack("<H", ext4_buf)[0] == EXT4_SUPER_MAGIC:
                return "ext4"
    return "unknown"


def _unpack_donor(donor_path: Path, raw_dir: Path, oem_cfg: dict, work_dir: Path) -> dict[str, Path]:
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    wanted = set(oem_cfg.get("donor_partitions") or ["system", "system_ext", "product"])
    found: dict[str, Path] = {}

    if donor_path.is_dir():
        for name in wanted:
            cand_img = donor_path / f"{name}.img"
            cand_dir = donor_path / name
            if cand_img.is_file():
                dst = raw_dir / f"{name}.img"
                shutil.copy2(cand_img, dst)
                found[name] = _unsparse_if_needed(dst, work_dir)
            elif cand_dir.is_dir() and any(cand_dir.iterdir()):
                # Pre-extracted Git dump directory (e.g. Android-Dumps samsung/iqoo/honor)
                found[name] = cand_dir
    elif donor_path.suffix.lower() == ".img" and "super" in donor_path.name.lower():
        super_copy = raw_dir / "super.img"
        shutil.copy2(donor_path, super_copy)
        _unsparse_if_needed(super_copy, work_dir)
        lpunpack = _locate_host_tool("lpunpack", work_dir)
        if not lpunpack:
            raise RuntimeError("super.img supplied but lpunpack was not found on VM.")
        run_command(f"{shlex.quote(lpunpack)} {shlex.quote(str(super_copy))} {shlex.quote(str(raw_dir))}", label=">>> Unpacking super.img")
        super_copy.unlink(missing_ok=True)
    else:
        with zipfile.ZipFile(donor_path, "r") as zf:
            names = set(zf.namelist())
            if "payload.bin" in names:
                payload_bin = raw_dir / "payload.bin"
                print(">>> Extracting payload.bin from donor OTA zip...", flush=True)
                with zf.open("payload.bin") as src, payload_bin.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
                dumper = _ensure_payload_dumper(Path("/mnt/port-rom/.tools"))
                parts_csv = ",".join(sorted(wanted))
                run_command(
                    f"{shlex.quote(dumper)} -o {shlex.quote(str(raw_dir))} -p {shlex.quote(parts_csv)} {shlex.quote(str(payload_bin))}",
                    label=f">>> Dumping donor partitions ({parts_csv})",
                )
                payload_bin.unlink(missing_ok=True)
            else:
                sparse_chunks: list[str] = []
                for entry in sorted(names):
                    base_name = Path(entry).name
                    stem = Path(base_name).stem.split(".")[0]
                    if re.search(r"super\.img_sparsechunk\.\d+$", base_name):
                        zf.extract(entry, raw_dir)
                        src_file = raw_dir / entry
                        dst_chunk = raw_dir / base_name
                        if src_file != dst_chunk:
                            src_file.rename(dst_chunk)
                        sparse_chunks.append(base_name)
                    elif entry.endswith(".img") and (stem in wanted or base_name == "super.img"):
                        zf.extract(entry, raw_dir)
                        src_file = raw_dir / entry
                        if src_file != raw_dir / base_name:
                            src_file.rename(raw_dir / base_name)

                if sparse_chunks and not (raw_dir / "super.img").is_file():
                    simg2img = _locate_host_tool("simg2img", work_dir)
                    if not simg2img:
                        raise RuntimeError("Motorola super.img_sparsechunk.* found but simg2img is missing.")
                    sparse_chunks.sort(key=lambda s: int(s.rsplit(".", 1)[-1]))
                    chunk_args = " ".join(shlex.quote(str(raw_dir / c)) for c in sparse_chunks)
                    run_command(
                        f"{shlex.quote(simg2img)} {chunk_args} {shlex.quote(str(raw_dir / 'super.img'))}",
                        label=f">>> Merging {len(sparse_chunks)} super sparse chunks",
                    )
                    for c in sparse_chunks:
                        (raw_dir / c).unlink(missing_ok=True)

                if (raw_dir / "super.img").is_file():
                    lpunpack = _locate_host_tool("lpunpack", work_dir)
                    if not lpunpack:
                        raise RuntimeError("Donor super.img found inside zip but lpunpack was not found.")
                    _unsparse_if_needed(raw_dir / "super.img", work_dir)
                    run_command(f"{shlex.quote(lpunpack)} {shlex.quote(str(raw_dir / 'super.img'))} {shlex.quote(str(raw_dir))}", label=">>> Unpacking super.img")
                    (raw_dir / "super.img").unlink(missing_ok=True)

                for part in wanted:
                    if (raw_dir / f"{part}.img").is_file():
                        continue
                    br_name = next((n for n in names if Path(n).name == f"{part}.new.dat.br"), "")
                    tr_name = next((n for n in names if Path(n).name == f"{part}.transfer.list"), "")
                    dat_name = next((n for n in names if Path(n).name == f"{part}.new.dat"), "")
                    if tr_name and (br_name or dat_name):
                        zf.extract(tr_name, raw_dir)
                        tr_path = raw_dir / tr_name
                        if br_name:
                            zf.extract(br_name, raw_dir)
                            br_path = raw_dir / br_name
                            dat_path = raw_dir / f"{part}.new.dat"
                            run_command(f"brotli -d {shlex.quote(str(br_path))} -o {shlex.quote(str(dat_path))}", label=f">>> Decompressing {part}.new.dat.br")
                            br_path.unlink(missing_ok=True)
                        else:
                            zf.extract(dat_name, raw_dir)
                            dat_path = raw_dir / dat_name
                        _sdat2img(tr_path, dat_path, raw_dir / f"{part}.img")
                        tr_path.unlink(missing_ok=True)
                        dat_path.unlink(missing_ok=True)

    for cand in sorted(raw_dir.glob("*.img")):
        part_name = cand.stem.removesuffix("_a").removesuffix("_b")
        if part_name in wanted and cand.stat().st_size > 0:
            norm = raw_dir / f"{part_name}.img"
            if cand != norm:
                cand.rename(norm)
            found[part_name] = _unsparse_if_needed(norm, work_dir)

    if "system" not in found:
        raise RuntimeError(f"Donor system.img / system/ tree was not found after unpacking {donor_path.name}.")
    return found


def _find_updater_binary(device: str, work_dir: Path, base_dir: Path) -> Path | None:
    """Locate an ARM64 static Edify ``updater`` ELF binary from A16 base builds/zips."""
    dest = base_dir / "update-binary.elf"
    if dest.is_file() and dest.stat().st_size > 100_000:
        return dest

    elf_candidates = [
        work_dir / "update-binary.elf",
        *sorted(Path("/mnt/rom").glob(f"*/out/target/product/{device}/install/bin/updater")),
        *sorted(Path("/mnt/rom").glob(f"*/out/target/product/{device}/obj/EXECUTABLES/updater_intermediates/updater")),
    ]
    for cand in elf_candidates:
        if cand.is_file() and cand.stat().st_size > 100_000:
            shutil.copy2(cand, dest)
            return dest

    for zpath in sorted(Path("/mnt/rom").glob(f"*/out/target/product/{device}/*.zip")):
        if zpath.stat().st_size < 100_000_000:
            continue
        try:
            with zipfile.ZipFile(zpath, "r") as zf:
                if "META-INF/com/google/android/update-binary" in zf.namelist():
                    data = zf.read("META-INF/com/google/android/update-binary")
                    if data[:4] == b"\x7fELF":
                        dest.write_bytes(data)
                        return dest
        except Exception:
            pass
    return None


def _resolve_or_build_base(
    base_arg: str,
    oem_cfg: dict,
    device: str,
    dev_cfg: dict,
    variant: str,
    base_dir: Path,
    *,
    permissive: bool = True,
) -> dict[str, Path]:
    """Locate RMX2170 A16 base partitions (boot, dtbo, vendor, odm) or compile them from A16 ROM source."""
    if base_dir.exists():
        shutil.rmtree(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    req = (base_arg or "auto").strip()
    found: dict[str, Path] = {}

    if req not in ("", "auto") and Path(req).exists():
        src = Path(req)
        if src.is_dir():
            for name in BASE_PARTITIONS:
                if (src / name).is_file():
                    shutil.copy2(src / name, base_dir / name)
                    found[name] = base_dir / name
        elif src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src, "r") as zf:
                if "META-INF/com/google/android/update-binary" in zf.namelist():
                    ub = zf.read("META-INF/com/google/android/update-binary")
                    if ub[:4] == b"\x7fELF":
                        (base_dir / "update-binary.elf").write_bytes(ub)
                if "payload.bin" in zf.namelist():
                    pbin = base_dir / "payload.bin"
                    with zf.open("payload.bin") as s, pbin.open("wb") as d:
                        shutil.copyfileobj(s, d, 4 * 1024 * 1024)
                    dumper = _ensure_payload_dumper(Path("/mnt/port-rom/.tools"))
                    run_command(
                        f"{shlex.quote(dumper)} -o {shlex.quote(str(base_dir))} -p boot,dtbo,vendor,odm,vbmeta {shlex.quote(str(pbin))}",
                        label=">>> Extracting RMX2170 A16 base partitions from zip",
                    )
                    pbin.unlink(missing_ok=True)
                else:
                    for entry in zf.namelist():
                        bname = Path(entry).name
                        if bname in BASE_PARTITIONS:
                            zf.extract(entry, base_dir)
                            if (base_dir / entry) != (base_dir / bname):
                                (base_dir / entry).rename(base_dir / bname)
                    for part in ("vendor", "odm"):
                        if (base_dir / f"{part}.img").is_file():
                            continue
                        tr = next((n for n in zf.namelist() if Path(n).name == f"{part}.transfer.list"), "")
                        br = next((n for n in zf.namelist() if Path(n).name == f"{part}.new.dat.br"), "")
                        if tr and br:
                            zf.extract(tr, base_dir)
                            zf.extract(br, base_dir)
                            dat = base_dir / f"{part}.new.dat"
                            run_command(f"brotli -d {shlex.quote(str(base_dir / br))} -o {shlex.quote(str(dat))}")
                            _sdat2img(base_dir / tr, dat, base_dir / f"{part}.img")
                            dat.unlink(missing_ok=True)
            for name in BASE_PARTITIONS:
                if (base_dir / name).is_file():
                    found[name] = base_dir / name
        if all(n in found for n in ("boot.img", "dtbo.img", "vendor.img")):
            if permissive and "boot.img" in found:
                _patch_boot_permissive(found["boot.img"], base_dir)
            return found
        raise FileNotFoundError(f"Base path '{req}' is missing required RMX2170 boot/dtbo/vendor images.")

    rom_key = req if req not in ("", "auto") else dev_cfg.get("default_base_rom", "evolution")
    rom_data = load_config("rom")
    canon_rom = resolve_entry(rom_data, rom_key, "base A16 ROM")
    ver_cfg = rom_data[canon_rom]["versions"][dev_cfg.get("default_base_ver", "16")]
    rom_work = Path(ver_cfg["work_dir"])

    search_roots = [rom_work / "out" / "target" / "product" / device]
    search_roots.extend(sorted(Path("/mnt/rom").glob(f"*/out/target/product/{device}")))
    for out_root in search_roots:
        if all((out_root / req_img).is_file() and (out_root / req_img).stat().st_size > 0 for req_img in ("boot.img", "dtbo.img", "vendor.img")):
            print(f">>> Reusing existing RMX2170 A16 base images from {out_root}", flush=True)
            for name in BASE_PARTITIONS:
                if (out_root / name).is_file() and (out_root / name).stat().st_size > 0:
                    shutil.copy2(out_root / name, base_dir / name)
                    found[name] = base_dir / name
            if permissive and "boot.img" in found:
                _patch_boot_permissive(found["boot.img"], base_dir)
            return found

    # Compile minimal RMX2170 A16 base targets + updater ELF directly when prebuilt images aren't cached yet.
    dev_info = ver_cfg["devices"][device]
    rom_work.mkdir(parents=True, exist_ok=True)
    repo_init(rom_work, ver_cfg["rom_manifest_url"], ver_cfg["rom_manifest_branch"], git_lfs=True)
    clone_local_manifest(rom_work, dev_info["manifest_url"], dev_info["manifest_branch"])
    clean_sources(rom_work)
    sync_sources(rom_work)
    invoke_helper("patch.py", ["--target", "16", "--rom", rom_data[canon_rom]["name"], "--dev", device], rom_work)
    compile_rom(rom_work, rom_lunch_targets(ver_cfg, device, variant), "bootimage dtboimage vendorimage odmimage")
    try:
        compile_rom(rom_work, rom_lunch_targets(ver_cfg, device, variant), "updater")
    except Exception as exc:
        print(f">>> [INFO] Optional Edify updater build skipped ({exc}); recovery shell fallback remains active.", flush=True)

    prod_out = rom_work / "out" / "target" / "product" / device
    for name in BASE_PARTITIONS:
        if (prod_out / name).is_file() and (prod_out / name).stat().st_size > 0:
            shutil.copy2(prod_out / name, base_dir / name)
            found[name] = base_dir / name
    if not all(n in found for n in ("boot.img", "dtbo.img", "vendor.img")):
        raise RuntimeError(f"Failed to produce RMX2170 A16 base boot/dtbo/vendor images in {prod_out}")
    if permissive and "boot.img" in found:
        _patch_boot_permissive(found["boot.img"], base_dir)
    return found


def _patch_boot_permissive(boot_img: Path, work_dir: Path) -> Path:
    """Append ``androidboot.selinux=permissive`` to boot.img kernel cmdline for initial port bring-up."""
    unpack_tool = _locate_host_tool("unpack_bootimg", work_dir)
    mkboot_tool = _locate_host_tool("mkbootimg", work_dir)
    if not unpack_tool or not mkboot_tool:
        print(">>> [WARN] unpack_bootimg/mkbootimg not found on VM; leaving boot.img cmdline unchanged.", flush=True)
        return boot_img

    unpacked = work_dir / ".boot_unpack"
    if unpacked.exists():
        shutil.rmtree(unpacked)
    unpacked.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            [unpack_tool, "--boot_img", str(boot_img), "--out", str(unpacked), "--format=mkbootimg", "-0"],
            capture_output=True, check=False,
        )
        if res.returncode != 0 or not res.stdout:
            print(">>> [WARN] unpack_bootimg did not emit mkbootimg args; skipping SELinux permissive boot patch.", flush=True)
            return boot_img
        tokens = [t.decode("utf-8", errors="ignore") for t in res.stdout.split(b"\x00") if t]
        for idx, tok in enumerate(tokens):
            if tok == "--cmdline" and idx + 1 < len(tokens):
                parts = [p for p in tokens[idx + 1].split() if not p.startswith("androidboot.selinux=")]
                parts.append("androidboot.selinux=permissive")
                tokens[idx + 1] = " ".join(parts)
                break
        else:
            tokens.extend(["--cmdline", "androidboot.selinux=permissive"])

        patched = work_dir / "boot.permissive.img"
        subprocess.run([mkboot_tool, *tokens, "--output", str(patched)], check=True)
        shutil.move(patched, boot_img)
        print(">>> Patched boot.img kernel cmdline with androidboot.selinux=permissive.", flush=True)
    except Exception as exc:
        print(f">>> [WARN] Boot permissive patch failed ({exc}); keeping stock boot.img.", flush=True)
    finally:
        shutil.rmtree(unpacked, ignore_errors=True)
    return boot_img


def _extract_image_tree(src_path: Path, dest_dir: Path, work_dir: Path) -> None:
    if dest_dir.exists():
        run_command(f"sudo rm -rf {shlex.quote(str(dest_dir))}", check=True)
    dest_dir.mkdir(parents=True, exist_ok=True)

    if src_path.is_dir():
        run_command(
            f"sudo rsync -a --exclude='.git' --exclude='.gitattributes' {shlex.quote(str(src_path))}/ {shlex.quote(str(dest_dir))}/",
            label=f">>> Copying extracted partition tree: {src_path.name}",
        )
        return

    fs_type = _detect_fs_type(src_path)
    if fs_type == "erofs":
        fsck_erofs = _locate_host_tool("fsck.erofs", work_dir)
        if fsck_erofs:
            run_command(
                f"sudo {shlex.quote(fsck_erofs)} --extract={shlex.quote(str(dest_dir))} {shlex.quote(str(src_path))}",
                label=f">>> Extracting EROFS image: {src_path.name}",
            )
            return

    mnt_tmp = work_dir / f".mnt_{src_path.stem}"
    mnt_tmp.mkdir(parents=True, exist_ok=True)
    try:
        run_command(f"sudo mount -o ro,loop {shlex.quote(str(src_path))} {shlex.quote(str(mnt_tmp))}")
        run_command(f"sudo rsync -a {shlex.quote(str(mnt_tmp))}/ {shlex.quote(str(dest_dir))}/")
    finally:
        subprocess.run(["sudo", "umount", str(mnt_tmp)], check=False)
        mnt_tmp.rmdir()


def _collect_file_contexts(extracted: dict[str, Path], stage_root: Path) -> Path | None:
    """Gather SELinux file_contexts from staged donor trees for e2fsdroid labeling."""
    lines: list[str] = []
    seen_rules: set[str] = set()
    rel_candidates = (
        "etc/selinux/plat_file_contexts",
        "system/etc/selinux/plat_file_contexts",
        "etc/selinux/system_ext_file_contexts",
        "etc/selinux/product_file_contexts",
    )
    for part, tree in extracted.items():
        for rel in rel_candidates:
            fc = tree / rel
            if not fc.is_file():
                continue
            for raw in fc.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = raw.strip()
                if s and not s.startswith("#") and s not in seen_rules:
                    seen_rules.add(s)
                    lines.append(s)
        # Also include merged OEM subpartition file_contexts relocated under /system/<subpart>.
        for extra_fc in tree.glob("**/etc/selinux/*file_contexts*"):
            if extra_fc.is_file():
                for raw in extra_fc.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = raw.strip()
                    if s and not s.startswith("#") and s not in seen_rules:
                        seen_rules.add(s)
                        lines.append(s)
    if not lines:
        return None
    out_fc = stage_root / "merged_file_contexts"
    out_fc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_fc


def _patch_prop_file(prop_path: Path, updates: dict[str, str]) -> None:
    if not prop_path.is_file():
        return
    lines = prop_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in updates:
                if key not in seen:
                    new_lines.append(f"{key}={updates[key]}")
                    seen.add(key)
                continue
        new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    tmp = prop_path.with_suffix(".prop.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    run_command(f"sudo mv {shlex.quote(str(tmp))} {shlex.quote(str(prop_path))}", check=True)


def _stage_and_patch(
    donor_imgs: dict[str, Path],
    oem_cfg: dict,
    device: str,
    dev_cfg: dict,
    work_dir: Path,
) -> dict[str, Path]:
    stage_root = work_dir / "stage"
    repacked_dir = work_dir / "out" / "target" / "product" / device / "port_images"
    if repacked_dir.exists():
        run_command(f"sudo rm -rf {shlex.quote(str(repacked_dir))}", check=True)
    repacked_dir.mkdir(parents=True, exist_ok=True)

    extracted: dict[str, Path] = {}
    for part, img_path in donor_imgs.items():
        dest = stage_root / part
        _extract_image_tree(img_path, dest, work_dir)
        extracted[part] = dest

    # Clean donor globs to trim bloat for RMX2170's 8.48GB super budget.
    for glob_pat in oem_cfg.get("debloat_globs") or []:
        part_prefix, _, rel = glob_pat.partition("/")
        if part_prefix in extracted and rel:
            for match in extracted[part_prefix].glob(rel):
                run_command(f"sudo rm -rf {shlex.quote(str(match))}", check=False)

    density = str(dev_cfg.get("density", 440))
    common_props = {
        "ro.sf.lcd_density": density,
        "ro.product.vendor.device": device,
        "ro.control_privapp_permissions": "log",
        "persist.sys.fuse.passthrough.enable": "true",
    }
    if oem_cfg.get("oem_family") == "oplus":
        common_props["ro.oplus.display.fod.enable"] = "1"
    elif oem_cfg.get("oem_family") == "xiaomi":
        common_props["ro.product.mod_device"] = device

    for part_name, tree in extracted.items():
        for rel in ("build.prop", "system/build.prop", "etc/build.prop"):
            _patch_prop_file(tree / rel, common_props if part_name in ("system", "product", "system_ext") else {})

    # Merge OEM dynamic sub-partitions (my_*, mi_ext, prism, optics, vgc, cust) into system root
    # so RMX2170's 5-partition fstab.default (system/system_ext/product/vendor/odm) boots without device/vendor edits.
    if oem_cfg.get("merge_extra_partitions", True) and "system" in extracted:
        sys_root = extracted["system"] / "system" if (extracted["system"] / "system").is_dir() else extracted["system"]
        for extra_part in list(extracted.keys()):
            if extra_part in ("system", "system_ext", "product"):
                continue
            extra_tree = extracted.pop(extra_part)
            mount_dest = sys_root / extra_part
            run_command(
                f"sudo mkdir -p {shlex.quote(str(mount_dest))} && "
                f"sudo rsync -a {shlex.quote(str(extra_tree))}/ {shlex.quote(str(mount_dest))}/ && "
                f"sudo rm -rf {shlex.quote(str(extra_tree))}",
                label=f">>> Merging {extra_part} into system/{extra_part}",
            )

    invoke_helper("patch.py", ["--target", "oem-port", "--rom", oem_cfg["oem_family"], "--dev", device], work_dir)

    merged_fc = _collect_file_contexts(extracted, stage_root)
    mke2fs = _locate_host_tool("mke2fs", work_dir) or "mke2fs"
    e2fsdroid = _locate_host_tool("e2fsdroid", work_dir)
    if merged_fc and e2fsdroid:
        print(f">>> Using e2fsdroid + merged SELinux file_contexts ({merged_fc.name})", flush=True)
    else:
        print(">>> [WARN] e2fsdroid or file_contexts unavailable; falling back to mke2fs -d.", flush=True)

    repacked: dict[str, Path] = {}
    total_bytes = 0
    for part, tree in extracted.items():
        size_res = subprocess.run(["sudo", "du", "-sb", str(tree)], capture_output=True, text=True, check=True)
        raw_bytes = int(size_res.stdout.strip().split()[0])
        alloc_mb = max(48, int((raw_bytes * 1.15) // (1024 * 1024)) + 48)
        out_img = repacked_dir / f"{part}.img"
        mnt_point = "/" if part == "system" else f"/{part}"

        labeled = False
        if merged_fc and e2fsdroid:
            rc_mk = run_command(
                f"sudo truncate -s {alloc_mb}M {shlex.quote(str(out_img))} && "
                f"sudo {shlex.quote(mke2fs)} -O ^has_journal -t ext4 -b 4096 -L {shlex.quote(part)} {shlex.quote(str(out_img))}",
                label=f">>> Initializing ext4 image for e2fsdroid: {part}.img",
                check=False,
            )
            rc_dr = 1
            if rc_mk == 0:
                rc_dr = run_command(
                    f"sudo {shlex.quote(e2fsdroid)} -e -S {shlex.quote(str(merged_fc))} -a {shlex.quote(mnt_point)} "
                    f"-f {shlex.quote(str(tree))} {shlex.quote(str(out_img))}",
                    label=f">>> Stamping SELinux contexts via e2fsdroid: {part}.img",
                    check=False,
                )
            if rc_mk == 0 and rc_dr == 0:
                run_command(
                    f"sudo e2fsck -fy {shlex.quote(str(out_img))} || true; "
                    f"sudo resize2fs -M {shlex.quote(str(out_img))} && sudo chown $(id -u):$(id -g) {shlex.quote(str(out_img))}",
                    label=f">>> Shrinking labeled ext4 image: {part}.img",
                )
                labeled = True
            else:
                out_img.unlink(missing_ok=True)
                print(f">>> [WARN] e2fsdroid failed for {part}; falling back to mke2fs -d.", flush=True)

        if not labeled:
            run_command(
                f"sudo {shlex.quote(mke2fs)} -t ext4 -d {shlex.quote(str(tree))} -b 4096 -L {shlex.quote(part)} {shlex.quote(str(out_img))} {alloc_mb}M && "
                f"sudo resize2fs -M {shlex.quote(str(out_img))} && sudo chown $(id -u):$(id -g) {shlex.quote(str(out_img))}",
                label=f">>> Building ext4 partition image: {part}.img",
            )
        repacked[part] = out_img
        total_bytes += out_img.stat().st_size

    budget = int(dev_cfg.get("group_size", 8472494080))
    print(f">>> Repacked donor partitions total size: {total_bytes / (1024 ** 3):.2f} GiB (RMX2170 super limit: {budget / (1024 ** 3):.2f} GiB)", flush=True)
    if total_bytes > budget:
        print(f">>> [WARN] Repacked partitions exceed {budget} bytes by {(total_bytes - budget) // (1024 * 1024)} MB; add debloat globs before flashing!", flush=True)
    return repacked


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _img2sdat(raw_img: Path, out_dir: Path, part_name: str, *, compress_brotli: bool = True) -> tuple[Path, Path, Path]:
    """Convert a raw partition image to Android OTA v4 ``.transfer.list``, ``.new.dat(.br)``, and ``.patch.dat``."""
    BLOCK_SIZE = 4096
    ZERO_BLOCK = b"\x00" * BLOCK_SIZE
    file_size = raw_img.stat().st_size
    total_blocks = (file_size + BLOCK_SIZE - 1) // BLOCK_SIZE

    tr_path = out_dir / f"{part_name}.transfer.list"
    dat_path = out_dir / f"{part_name}.new.dat"
    patch_path = out_dir / f"{part_name}.patch.dat"
    patch_path.write_bytes(b"")

    ranges: list[tuple[int, int]] = []
    cur_start: int | None = None
    with raw_img.open("rb") as src_f, dat_path.open("wb") as dat_f:
        for blk_idx in range(total_blocks):
            chunk = src_f.read(BLOCK_SIZE)
            if len(chunk) < BLOCK_SIZE:
                chunk = chunk.ljust(BLOCK_SIZE, b"\x00")
            if chunk != ZERO_BLOCK:
                dat_f.write(chunk)
                if cur_start is None:
                    cur_start = blk_idx
            elif cur_start is not None:
                ranges.append((cur_start, blk_idx))
                cur_start = None
        if cur_start is not None:
            ranges.append((cur_start, total_blocks))

    tr_lines = [
        "4",
        str(total_blocks),
        "0",
        "0",
        f"erase 2,0,{total_blocks}",
    ]
    if ranges:
        flat: list[str] = []
        for b, e in ranges:
            flat.extend((str(b), str(e)))
        tr_lines.append(f"new {len(flat)},{','.join(flat)}")
    tr_path.write_text("\n".join(tr_lines) + "\n", encoding="utf-8")

    payload_path = dat_path
    if compress_brotli and shutil.which("brotli"):
        br_path = out_dir / f"{part_name}.new.dat.br"
        run_command(
            f"brotli -q 5 -f {shlex.quote(str(dat_path))} -o {shlex.quote(str(br_path))}",
            label=f">>> Compressing {part_name}.new.dat.br",
        )
        dat_path.unlink(missing_ok=True)
        payload_path = br_path

    return tr_path, payload_path, patch_path


def _align_4k(size_bytes: int) -> int:
    return ((size_bytes + 4095) // 4096) * 4096


def _build_dynamic_op_list(logical_sizes: dict[str, int], group_name: str, group_size: int) -> str:
    total = sum(logical_sizes.values())
    if total > group_size:
        raise RuntimeError(
            f"Combined logical partitions ({total} bytes) exceed {group_name} limit ({group_size} bytes) by {(total - group_size) // (1024 * 1024)} MiB."
        )
    lines = [
        f"# Update dynamic partitions for {group_name}",
        "remove_all_groups",
        f"add_group {group_name} {group_size}",
    ]
    for part, sz in logical_sizes.items():
        lines.append(f"add {part} {group_name}")
        lines.append(f"resize {part} {sz}")
    return "\n".join(lines) + "\n"


def _build_shell_update_binary(
    oem_name: str,
    device: str,
    logical_sizes: dict[str, int],
    group_name: str,
    group_size: int,
    raw_imgs: list[str],
    *,
    permissive: bool,
) -> str:
    """Fallback recovery updater script (``#!/sbin/sh``) when AOSP ELF ``updater`` is unavailable."""
    lp_cmds = "\n".join(
        f'  lptools unmap {p} 2>/dev/null || true\n'
        f'  lptools remove {p} 2>/dev/null || true\n'
        f'  lptools create {p} {sz} {group_name} || abort "Failed to create dynamic partition {p}"\n'
        f'  lptools map {p} || abort "Failed to map {p}"'
        for p, sz in logical_sizes.items()
    )
    flash_lp = "\n".join(
        f'ui_print "- Flashing {p}..."\n'
        f'unzip -p "$ZIPFILE" "images/{p}.img" > "/dev/block/mapper/{p}" || abort "Failed flashing {p}"'
        for p in logical_sizes
    )
    flash_raw = "\n".join(
        f'if unzip -l "$ZIPFILE" | grep -q "images/{p}.img"; then\n'
        f'  ui_print "- Flashing {p}..."\n'
        f'  unzip -p "$ZIPFILE" "images/{p}.img" > "/dev/block/bootdevice/by-name/{p}" || true\n'
        f'fi'
        for p in raw_imgs
    )
    return (
        "#!/sbin/sh\n"
        "OUTFD=$2\n"
        "ZIPFILE=$3\n"
        "ui_print() { echo \"ui_print $1\" > /proc/self/fd/$OUTFD; echo \"ui_print\" > /proc/self/fd/$OUTFD; }\n"
        "abort() { ui_print \"! ERROR: $1\"; exit 1; }\n"
        f'ui_print "========================================"\n'
        f'ui_print "  {oem_name} A16 Port ({device})"\n'
        f'ui_print "  SELinux: {"permissive (bring-up)" if permissive else "enforcing"}"\n'
        f'ui_print "========================================"\n'
        "command -v lptools >/dev/null 2>&1 || abort \"Recovery lacks lptools; use OrangeFox A12+/fastbootd\"\n"
        f"{lp_cmds}\n"
        f"{flash_lp}\n"
        f"{flash_raw}\n"
        'ui_print "- Done! Wipe Dalvik/Cache (and Format Data on first install) before reboot."\n'
        "exit 0\n"
    )


def _package_oem_release(
    base_imgs: dict[str, Path],
    donor_imgs: dict[str, Path],
    oem_cfg: dict,
    oem_key: str,
    device: str,
    dev_cfg: dict,
    donor_input: str,
    work_dir: Path,
    base_dir: Path,
    *,
    permissive: bool = True,
) -> Path:
    prod_out = work_dir / "out" / "target" / "product" / device
    prod_out.mkdir(parents=True, exist_ok=True)
    prefix = oem_cfg.get("archive_prefix") or f"{oem_key.upper()}-Port"
    stamp = time.strftime("%Y%m%d-%H%M")
    bundle_path = prod_out / f"{prefix}-{device.upper()}-OTA-{stamp}.zip"

    for old in prod_out.glob(f"{prefix}-{device.upper()}*.zip*"):
        old.unlink(missing_ok=True)

    group_name = dev_cfg.get("group_name", "qti_dynamic_partitions")
    group_size = int(dev_cfg.get("group_size", 8472494080))

    logical_imgs: dict[str, Path] = {}
    for k in ("vendor", "odm"):
        fname = f"{k}.img"
        if fname in base_imgs:
            logical_imgs[k] = base_imgs[fname]
    for part, p_path in donor_imgs.items():
        logical_imgs[part] = p_path

    logical_sizes = {part: _align_4k(p.stat().st_size) for part, p in logical_imgs.items()}
    op_list_text = _build_dynamic_op_list(logical_sizes, group_name, group_size)

    raw_boot_imgs = {k.removesuffix(".img"): base_imgs[k] for k in ("boot.img", "dtbo.img", "vbmeta.img") if k in base_imgs}

    flash_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        "fastboot reboot fastboot || true",
        "sleep 3",
    ]
    for k, p in raw_boot_imgs.items():
        flash_lines.append(f'fastboot flash {k} "$SCRIPT_DIR/images/{k}.img"')
    for part, sz in logical_sizes.items():
        flash_lines.append(f"fastboot resize-logical-partition {part} {sz} || true")
        flash_lines.append(f'fastboot flash {part} "$SCRIPT_DIR/images/{part}.img"')

    updater_elf = _find_updater_binary(device, work_dir, base_dir)
    sha_lines: list[str] = []
    manifest_meta = {
        "oem": oem_key,
        "name": oem_cfg["name"],
        "device": device,
        "donor": donor_input,
        "selinux_permissive": permissive,
        "recovery_mode": "edify_sdat_br" if updater_elf else "shell_lptools",
        "dynamic_group": group_name,
        "logical_partitions": logical_sizes,
    }

    if updater_elf:
        print(f">>> Packaging native OrangeFox/TWRP Edify OTA zip ({bundle_path.name})...", flush=True)
        ota_stage = work_dir / "ota_stage"
        if ota_stage.exists():
            shutil.rmtree(ota_stage)
        ota_stage.mkdir(parents=True, exist_ok=True)

        script_lines = [
            'ui_print("========================================");',
            f'ui_print("  {oem_cfg["name"]} A16 Port ({device})");',
            f'ui_print("  SELinux: {"permissive (bring-up)" if permissive else "enforcing"}");',
            'ui_print("========================================");',
            'assert(update_dynamic_partitions(package_extract_file("dynamic_partitions_op_list")));',
        ]
        sdat_files: list[Path] = []
        frac = 0.70 / max(1, len(logical_imgs))
        for part, img_path in logical_imgs.items():
            tr_p, dat_p, patch_p = _img2sdat(img_path, ota_stage, part, compress_brotli=True)
            sdat_files.extend([tr_p, dat_p, patch_p])
            sha_lines.append(f"{_sha256_file(dat_p)}  {dat_p.name}")
            script_lines.append(f'ui_print("Flashing {part}...");')
            script_lines.append(f"show_progress({frac:.6f}, 0);")
            script_lines.append(
                f'block_image_update(map_partition("{part}"), package_extract_file("{tr_p.name}"), "{dat_p.name}", "{patch_p.name}") || '
                f'abort("E1001: Failed to update {part} image.");'
            )

        for part, bpath in raw_boot_imgs.items():
            sha_lines.append(f"{_sha256_file(bpath)}  {part}.img")
            script_lines.append(f'ui_print("Flashing {part}...");')
            script_lines.append(f'package_extract_file("{part}.img", "/dev/block/bootdevice/by-name/{part}");')
        script_lines.append("set_progress(1.000000);")

        meta_text = f"ota-type=BLOCK\npre-device={device}\npost-build={prefix}/{device}/16\n"
        with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as zf:
            zi = zipfile.ZipInfo("META-INF/com/google/android/update-binary")
            zi.external_attr = 0o755 << 16
            zf.writestr(zi, updater_elf.read_bytes())
            zf.writestr("META-INF/com/google/android/updater-script", "\n".join(script_lines) + "\n")
            zf.writestr("META-INF/com/android/metadata", meta_text)
            zf.writestr("dynamic_partitions_op_list", op_list_text)
            for sf in sdat_files:
                zf.write(sf, arcname=sf.name)
            for part, bpath in raw_boot_imgs.items():
                zf.write(bpath, arcname=f"{part}.img")
            zf.writestr("SHA256SUMS", "\n".join(sha_lines) + "\n")
            zf.writestr("PORT_MANIFEST.json", json.dumps(manifest_meta, indent=2) + "\n")
        shutil.rmtree(ota_stage, ignore_errors=True)
        return bundle_path

    # Fallback: shell lptools recovery update-binary + raw images + fastbootd script
    print(f">>> Packaging recovery+fastbootd hybrid zip ({bundle_path.name})...", flush=True)
    all_imgs = [(f"{k}.img", p) for k, p in raw_boot_imgs.items()] + [(f"{k}.img", p) for k, p in logical_imgs.items()]
    for fname, img_path in all_imgs:
        sha_lines.append(f"{_sha256_file(img_path)}  images/{fname}")
    shell_updater = _build_shell_update_binary(
        oem_cfg["name"], device, logical_sizes, group_name, group_size, list(raw_boot_imgs.keys()), permissive=permissive,
    )
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as zf:
        zi = zipfile.ZipInfo("META-INF/com/google/android/update-binary")
        zi.external_attr = 0o755 << 16
        zf.writestr(zi, shell_updater)
        zf.writestr("META-INF/com/google/android/updater-script", "# Dummy updater-script for shell update-binary\n")
        zf.writestr("dynamic_partitions_op_list", op_list_text)
        for fname, img_path in all_imgs:
            zf.write(img_path, arcname=f"images/{fname}")
        zf.writestr("flash_port_fastbootd.sh", "\n".join(flash_lines) + "\n")
        zf.writestr("SHA256SUMS", "\n".join(sha_lines) + "\n")
        zf.writestr("PORT_MANIFEST.json", json.dumps(manifest_meta, indent=2) + "\n")
    return bundle_path


def dry_run_oem_port(
    oem_cfg: dict,
    oem_key: str,
    devices: list[str],
    variant: str,
    *,
    donor_input: str = "",
    base_source: str = "auto",
    permissive: bool = True,
) -> None:
    """Validate and print resolved OEM A16 Port Kitchen settings without running builds."""
    banner(f"=== [DRY-RUN] OEM Port Kitchen Valid: {oem_cfg['name']} ===")
    print(f" Port Key : {oem_key} (family: {oem_cfg.get('oem_family', '')})")
    print(f" Work Dir : {oem_cfg['work_dir']}")
    try:
        spec, fallback, label = resolve_donor_preset(donor_input or "auto", oem_cfg)
        print(f" Donor    : {label} [{spec}]" + (f" (fallback: {fallback})" if fallback else ""))
    except Exception as exc:
        print(f" Donor    : {donor_input or f'<unavailable: {exc}>'}")
    print(f" Base ROM : {base_source or 'auto'} ({variant}) | SELinux={'permissive' if permissive else 'enforcing'}")
    print(f" Parts    : {', '.join(oem_cfg.get('donor_partitions', []))}")
    for device in devices:
        dcfg = oem_cfg.get("devices", {}).get(device, {})
        print(f"  - {device}: base={dcfg.get('default_base_rom', 'evolution')} A{dcfg.get('default_base_ver', '16')} | super={dcfg.get('super_size', 8476688384)} -> Upload {device.upper()}/{oem_cfg['upload_subdir']}")


def build_oem_port(
    oem_cfg: dict,
    oem_key: str,
    devices: list[str],
    variant: str,
    *,
    donor_input: str,
    base_source: str = "auto",
    permissive: bool = True,
    sf_upload: bool,
    gofile_upload: bool,
) -> tuple[list[str], list[str]]:
    """Run the full OEM Port Kitchen pipeline and upload the packaged recovery-flashable archive."""
    work_dir = Path(oem_cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    banner(
        f"OEM Port Kitchen: {oem_cfg['name']} ({', '.join(devices)})\n"
        f" Workspace : {work_dir}\n"
        f" Donor     : {donor_input or 'auto'}\n"
        f" Base ROM  : {base_source or 'auto'} ({variant}) | SELinux={'permissive' if permissive else 'enforcing'}"
    )

    donor_path = _fetch_or_resolve_donor(donor_input or "auto", Path("/mnt/port-rom/donors"), oem_cfg=oem_cfg)
    raw_donor_imgs = _unpack_donor(donor_path, work_dir / "donor_raw", oem_cfg, work_dir)

    successes: list[str] = []
    failures: list[str] = []
    for device in devices:
        dev_cfg = oem_cfg.get("devices", {}).get(device, {})
        base_dir = work_dir / f"base_{device}"
        try:
            base_imgs = _resolve_or_build_base(
                base_source, oem_cfg, device, dev_cfg, variant, base_dir, permissive=permissive,
            )
            patched_imgs = _stage_and_patch(raw_donor_imgs, oem_cfg, device, dev_cfg, work_dir)
            bundle = _package_oem_release(
                base_imgs, patched_imgs, oem_cfg, oem_key, device, dev_cfg,
                donor_input or "auto", work_dir, base_dir, permissive=permissive,
            )
            remote_subdir = f"{device.upper()}/{oem_cfg['upload_subdir']}"
            if not upload_artifacts(
                work_dir, remote_subdir, device, "port-rom",
                sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=bundle,
            ):
                raise RuntimeError("upload failed")
            successes.append(device)
            print(f"\n>>> [SUCCESS] {oem_cfg['name']} recovery-flashable port succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {oem_cfg['name']} for {device}: {exc}", flush=True)
            break

    return successes, failures

"""Donor image unpacking, configured base partition building/extraction, and boot patching."""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import urllib.request
import zipfile
from pathlib import Path

from builders.common import clean_sources, clone_local_manifest, invoke_helper, repo_init, run_command, sync_sources
from builders.port_rom.package import sdat2img
from builders.rom import compile_rom, rom_lunch_targets
from shared.config import get_configured_workspaces, load_config, resolve_entry

BASE_PARTITIONS = ("boot.img", "dtbo.img", "vendor.img", "odm.img", "vbmeta.img")
SPARSE_HEADER_MAGIC = 0xED26FF3A
EXT4_SUPER_MAGIC = 0xEF53
EROFS_SUPER_MAGIC = 0xE0F5E1E2
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_TARGET_TYPE_LINEAR = 0
LP_TARGET_TYPE_ZERO = 1
LP_SECTOR_SIZE = 512
_PAYLOAD_DUMPER_RELEASES = "https://api.github.com/repos/ssut/payload-dumper-go/releases/latest"


def locate_host_tool(name: str, work_dir: Path | None = None) -> str | None:
    """Locate a binary on PATH, the configured tool cache, or compiled AOSP host tools."""
    found = shutil.which(name)
    if found:
        return found
    if work_dir:
        candidates = [work_dir.parent / ".tools" / name, work_dir / ".tools" / name]
    else:
        candidates = []
    candidates.append(Path("/usr/local/bin") / name)
    for workspace in sorted(get_configured_workspaces()):
        candidates.append(Path(workspace) / "out" / "host" / "linux-x86" / "bin" / name)
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _ensure_payload_dumper(tools_dir: Path) -> str:
    existing = locate_host_tool("payload-dumper-go", tools_dir.parent)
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
        (a["browser_download_url"] for a in release.get("assets", []) if f"linux_{arch}.tar.gz" in a.get("name", "").lower()),
        "",
    )
    if not asset_url:
        raise RuntimeError(f"Could not find payload-dumper-go Linux {arch} release asset.")

    archive = tools_dir / "payload-dumper-go.tar.gz"
    run_command(
        f"curl -fsSL {shlex.quote(asset_url)} -o {shlex.quote(str(archive))} && "
        f"tar -xzf {shlex.quote(str(archive))} -C {shlex.quote(str(tools_dir))} && "
        f"chmod +x {shlex.quote(str(bin_path))}",
        label=f">>> Installing payload-dumper-go into {tools_dir}",
    )
    archive.unlink(missing_ok=True)
    return str(bin_path)


def unsparse_if_needed(img_path: Path, work_dir: Path) -> Path:
    """Convert an Android sparse image in-place to raw format if needed."""
    with img_path.open("rb") as fh:
        header = fh.read(4)
    if len(header) == 4 and struct.unpack("<I", header)[0] == SPARSE_HEADER_MAGIC:
        simg2img = locate_host_tool("simg2img", work_dir)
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


def detect_fs_type(img_path: Path) -> str:
    """Detect ``erofs`` vs ``ext4`` filesystem magic in a raw partition image."""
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


def _unpack_super_py(super_path: Path, out_dir: Path, wanted: set[str] | None = None) -> list[Path]:
    """Read Android ``liblp`` metadata from raw ``super.img`` and extract partition images in pure Python."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with super_path.open("rb") as fh:
        fh.seek(4096)
        geom = fh.read(52)
        if len(geom) < 52 or struct.unpack_from("<I", geom, 0)[0] != LP_METADATA_GEOMETRY_MAGIC:
            raise RuntimeError(f"Invalid Android super.img geometry header: {super_path}")

        header_off = 4096 + 2 * 4096  # LP_PARTITION_RESERVED_BYTES + 2 * LP_METADATA_GEOMETRY_SIZE
        fh.seek(header_off)
        hdr = fh.read(128)
        if len(hdr) < 128 or struct.unpack_from("<I", hdr, 0)[0] != LP_METADATA_HEADER_MAGIC:
            raise RuntimeError(f"Invalid Android liblp metadata header in {super_path}")

        header_size = struct.unpack_from("<I", hdr, 8)[0]
        p_off, p_num, p_entry_sz = struct.unpack_from("<III", hdr, 80)
        e_off, e_num, e_entry_sz = struct.unpack_from("<III", hdr, 92)
        tables_base = header_off + header_size

        fh.seek(tables_base + e_off)
        extents_buf = fh.read(e_num * e_entry_sz)

        fh.seek(tables_base + p_off)
        part_buf = fh.read(p_num * p_entry_sz)

        extracted: list[Path] = []
        written_bases: set[str] = set()
        for idx in range(p_num):
            base = idx * p_entry_sz
            raw_name = part_buf[base : base + 36].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
            if not raw_name:
                continue
            first_ext, num_ext = struct.unpack_from("<II", part_buf, base + 40)
            if num_ext == 0:
                continue
            base_name = raw_name.removesuffix("_a").removesuffix("_b")
            if wanted is not None and base_name not in wanted:
                continue
            if base_name in written_bases and raw_name.endswith("_b"):
                continue

            dest = out_dir / f"{raw_name}.img"
            written_bases.add(base_name)
            with dest.open("wb") as out_f:
                for ext_i in range(first_ext, first_ext + num_ext):
                    e_pos = ext_i * e_entry_sz
                    num_sectors, tgt_type, tgt_data = struct.unpack_from("<QIQ", extents_buf, e_pos)
                    byte_len = num_sectors * LP_SECTOR_SIZE
                    if tgt_type == LP_TARGET_TYPE_LINEAR:
                        fh.seek(tgt_data * LP_SECTOR_SIZE)
                        rem = byte_len
                        while rem > 0:
                            chunk = fh.read(min(rem, 4 * 1024 * 1024))
                            if not chunk:
                                break
                            out_f.write(chunk)
                            rem -= len(chunk)
                    elif tgt_type == LP_TARGET_TYPE_ZERO:
                        out_f.seek(byte_len, 1)
                cur_end = out_f.tell()
                out_f.truncate(cur_end)
            extracted.append(dest)
    return extracted


def _unpack_super_image(super_path: Path, out_dir: Path, wanted: set[str], work_dir: Path) -> None:
    """Unpack ``super.img`` via native ``lpunpack`` if installed, else built-in pure-Python reader."""
    unsparse_if_needed(super_path, work_dir)
    lpunpack = locate_host_tool("lpunpack", work_dir)
    if lpunpack:
        run_command(f"{shlex.quote(lpunpack)} {shlex.quote(str(super_path))} {shlex.quote(str(out_dir))}", label=">>> Unpacking super.img")
        return
    print(">>> [PORT] lpunpack binary not present; using built-in liblp super.img extractor...", flush=True)
    _unpack_super_py(super_path, out_dir, wanted)


def unpack_donor(donor_path: Path, raw_dir: Path, oem_cfg: dict, work_dir: Path) -> dict[str, Path]:
    """Extract donor partitions (`.img` or pre-extracted dump trees) from zip, super, or git dir."""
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
                found[name] = unsparse_if_needed(dst, work_dir)
            elif cand_dir.is_dir() and any(cand_dir.iterdir()):
                found[name] = cand_dir
    elif donor_path.suffix.lower() == ".img" and "super" in donor_path.name.lower():
        super_copy = raw_dir / "super.img"
        shutil.copy2(donor_path, super_copy)
        _unpack_super_image(super_copy, raw_dir, wanted, work_dir)
        super_copy.unlink(missing_ok=True)
    else:
        with zipfile.ZipFile(donor_path, "r") as zf:
            names = set(zf.namelist())
            if "payload.bin" in names:
                payload_bin = raw_dir / "payload.bin"
                print(">>> Extracting payload.bin from donor OTA zip...", flush=True)
                with zf.open("payload.bin") as src, payload_bin.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
                dumper = _ensure_payload_dumper(work_dir.parent / ".tools")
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
                    simg2img = locate_host_tool("simg2img", work_dir)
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
                    _unpack_super_image(raw_dir / "super.img", raw_dir, wanted, work_dir)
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
                        sdat2img(tr_path, dat_path, raw_dir / f"{part}.img")
                        tr_path.unlink(missing_ok=True)
                        dat_path.unlink(missing_ok=True)

    for cand in sorted(raw_dir.glob("*.img")):
        part_name = cand.stem.removesuffix("_a").removesuffix("_b")
        if part_name in wanted and cand.stat().st_size > 0:
            norm = raw_dir / f"{part_name}.img"
            if cand != norm:
                cand.rename(norm)
            found[part_name] = unsparse_if_needed(norm, work_dir)

    if "system" not in found:
        raise RuntimeError(f"Donor system.img / system/ tree was not found after unpacking {donor_path.name}.")
    return found


def find_updater_binary(device: str, work_dir: Path, base_dir: Path) -> Path | None:
    """Locate an ARM64 static Edify ``updater`` ELF binary from configured base builds/zips."""
    dest = base_dir / "update-binary.elf"
    if dest.is_file() and dest.stat().st_size > 100_000:
        return dest

    product_dirs = [
        Path(workspace) / "out" / "target" / "product" / device
        for workspace in sorted(get_configured_workspaces())
    ]
    elf_candidates = [work_dir / "update-binary.elf"]
    for product_dir in product_dirs:
        elf_candidates.extend((
            product_dir / "install" / "bin" / "updater",
            product_dir / "obj" / "EXECUTABLES" / "updater_intermediates" / "updater",
        ))
    for cand in elf_candidates:
        if cand.is_file() and cand.stat().st_size > 100_000:
            shutil.copy2(cand, dest)
            return dest

    for product_dir in product_dirs:
        for zpath in sorted(product_dir.glob("*.zip")):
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


def patch_boot_permissive(boot_img: Path, work_dir: Path) -> Path:
    """Append ``androidboot.selinux=permissive`` to boot.img kernel cmdline for initial bring-up."""
    unpack_tool = locate_host_tool("unpack_bootimg", work_dir)
    mkboot_tool = locate_host_tool("mkbootimg", work_dir)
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


def resolve_or_build_base(
    base_arg: str,
    oem_cfg: dict,
    device: str,
    dev_cfg: dict,
    variant: str,
    base_dir: Path,
    *,
    permissive: bool = True,
) -> dict[str, Path]:
    """Locate the configured device's base partitions or compile them from ROM source."""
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
                    dumper = _ensure_payload_dumper(work_dir.parent / ".tools")
                    run_command(
                        f"{shlex.quote(dumper)} -o {shlex.quote(str(base_dir))} -p boot,dtbo,vendor,odm,vbmeta {shlex.quote(str(pbin))}",
                        label=f">>> Extracting {device} Android {dev_cfg['default_base_ver']} base partitions from zip",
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
                            sdat2img(base_dir / tr, dat, base_dir / f"{part}.img")
                            dat.unlink(missing_ok=True)
            for name in BASE_PARTITIONS:
                if (base_dir / name).is_file():
                    found[name] = base_dir / name
        if all(n in found for n in ("boot.img", "dtbo.img", "vendor.img")):
            if permissive and "boot.img" in found:
                patch_boot_permissive(found["boot.img"], base_dir)
            return found
        raise FileNotFoundError(f"Base path '{req}' is missing required {device} boot/dtbo/vendor images.")

    rom_key = req if req not in ("", "auto") else dev_cfg["default_base_rom"]
    rom_data = load_config("rom")
    canon_rom = resolve_entry(rom_data, rom_key, "base ROM")
    base_version = str(dev_cfg["default_base_ver"])
    ver_cfg = rom_data[canon_rom]["versions"][base_version]
    rom_work = Path(rom_data[canon_rom]["work_dir"])

    search_roots = [rom_work / "out" / "target" / "product" / device]
    search_roots.extend(
        Path(workspace) / "out" / "target" / "product" / device
        for workspace in sorted(get_configured_workspaces())
    )
    for out_root in search_roots:
        if all((out_root / req_img).is_file() and (out_root / req_img).stat().st_size > 0 for req_img in ("boot.img", "dtbo.img", "vendor.img")):
            print(f">>> Reusing existing {device} Android {base_version} base images from {out_root}", flush=True)
            for name in BASE_PARTITIONS:
                if (out_root / name).is_file() and (out_root / name).stat().st_size > 0:
                    shutil.copy2(out_root / name, base_dir / name)
                    found[name] = base_dir / name
            if permissive and "boot.img" in found:
                patch_boot_permissive(found["boot.img"], base_dir)
            return found

    dev_info = ver_cfg["devices"][device]
    rom_work.mkdir(parents=True, exist_ok=True)
    repo_init(rom_work, ver_cfg["base_manifest_url"], ver_cfg["base_manifest_branch"], git_lfs=True)
    clone_local_manifest(rom_work, dev_info["device_manifest_url"], dev_info["device_manifest_branch"])
    clean_sources(rom_work)
    sync_sources(rom_work)
    invoke_helper("patch.py", ["--target", base_version, "--rom", rom_data[canon_rom]["name"], "--dev", device], rom_work)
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
        raise RuntimeError(f"Failed to produce {device} Android {base_version} base boot/dtbo/vendor images in {prod_out}")
    if permissive and "boot.img" in found:
        patch_boot_permissive(found["boot.img"], base_dir)
    return found

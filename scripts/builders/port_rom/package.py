"""Recovery-flashable dynamic partition ZIP packaging (.new.dat.br Edify + lptools/fastbootd fallback)."""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import time
import zipfile
from pathlib import Path

from builders.common import run_command


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def sdat2img(transfer_list: Path, new_dat: Path, output_img: Path) -> Path:
    """Convert Android sparse data (``.new.dat`` + ``.transfer.list``) to a raw ext4 image."""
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
                    out_f.write(src_f.read(chunk * BLOCK_SIZE))
                    blocks -= chunk
    return output_img


def img2sdat(raw_img: Path, out_dir: Path, part_name: str, *, compress_brotli: bool = True) -> tuple[Path, Path, Path]:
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


def build_dynamic_op_list(logical_sizes: dict[str, int], group_name: str, group_size: int) -> str:
    """Generate ``dynamic_partitions_op_list`` enforcing ``group_size``."""
    total = sum(logical_sizes.values())
    if total > group_size:
        raise RuntimeError(
            f"Combined logical partitions ({total} bytes) exceed {group_name} limit ({group_size} bytes) by "
            f"{(total - group_size) // (1024 * 1024)} MiB."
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


def build_shell_update_binary(
    oem_name: str,
    device: str,
    logical_sizes: dict[str, int],
    group_name: str,
    raw_imgs: list[str],
    *,
    permissive: bool,
    android_version: str = "",
) -> str:
    """Fallback recovery updater script (``#!/sbin/sh``) when AOSP ELF ``updater`` is unavailable."""
    version_label = f"A{android_version} " if android_version else ""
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
        f'ui_print "  {oem_name} {version_label}Port ({device})"\n'
        f'ui_print "  SELinux: {"permissive (bring-up)" if permissive else "enforcing"}"\n'
        f'ui_print "========================================"\n'
        "command -v lptools >/dev/null 2>&1 || abort \"Recovery lacks lptools; use a compatible recovery or fastbootd\"\n"
        f"{lp_cmds}\n"
        f"{flash_lp}\n"
        f"{flash_raw}\n"
        'ui_print "- Done! Wipe Dalvik/Cache (and Format Data on first install) before reboot."\n'
        "exit 0\n"
    )


def package_oem_release(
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
    updater_elf: Path | None = None,
) -> Path:
    """Bundle repacked donor + base partitions into a recovery-flashable dynamic OTA zip."""
    if updater_elf is None:
        from builders.port_rom.unpack import find_updater_binary
        updater_elf = find_updater_binary(device, work_dir, base_dir)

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
    op_list_text = build_dynamic_op_list(logical_sizes, group_name, group_size)
    raw_boot_imgs = {k.removesuffix(".img"): base_imgs[k] for k in ("boot.img", "dtbo.img", "vbmeta.img") if k in base_imgs}

    flash_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        "fastboot reboot fastboot || true",
        "sleep 3",
    ]
    for k in raw_boot_imgs:
        flash_lines.append(f'fastboot flash {k} "$SCRIPT_DIR/images/{k}.img"')
    for part, sz in logical_sizes.items():
        flash_lines.append(f"fastboot resize-logical-partition {part} {sz} || true")
        flash_lines.append(f'fastboot flash {part} "$SCRIPT_DIR/images/{part}.img"')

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
        print(f">>> Packaging native recovery Edify OTA zip ({bundle_path.name})...", flush=True)
        ota_stage = work_dir / "ota_stage"
        if ota_stage.exists():
            shutil.rmtree(ota_stage)
        ota_stage.mkdir(parents=True, exist_ok=True)

        script_lines = [
            'ui_print("========================================");',
            f'ui_print("  {oem_cfg["name"]} A{oem_cfg["android_version"]} Port ({device})");',
            f'ui_print("  SELinux: {"permissive (bring-up)" if permissive else "enforcing"}");',
            'ui_print("========================================");',
            'assert(update_dynamic_partitions(package_extract_file("dynamic_partitions_op_list")));',
        ]
        sdat_files: list[Path] = []
        frac = 0.70 / max(1, len(logical_imgs))
        for part, img_path in logical_imgs.items():
            tr_p, dat_p, patch_p = img2sdat(img_path, ota_stage, part, compress_brotli=True)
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

    print(f">>> Packaging recovery+fastbootd hybrid zip ({bundle_path.name})...", flush=True)
    all_imgs = [(f"{k}.img", p) for k, p in raw_boot_imgs.items()] + [(f"{k}.img", p) for k, p in logical_imgs.items()]
    for fname, img_path in all_imgs:
        sha_lines.append(f"{_sha256_file(img_path)}  images/{fname}")
    shell_updater = build_shell_update_binary(
        oem_cfg["name"], device, logical_sizes, group_name, list(raw_boot_imgs.keys()),
        permissive=permissive, android_version=oem_cfg["android_version"],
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

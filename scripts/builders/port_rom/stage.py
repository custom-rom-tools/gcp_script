"""Staging, debloating, prop patching, extra partition merging, SELinux labeling, and ext4 repacking."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

from builders.common import invoke_helper, run_command
from builders.port_rom.unpack import detect_fs_type, locate_host_tool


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

    fs_type = detect_fs_type(src_path)
    if fs_type == "erofs":
        fsck_erofs = locate_host_tool("fsck.erofs", work_dir)
        if fsck_erofs:
            rc = run_command(
                f"sudo {shlex.quote(fsck_erofs)} --extract={shlex.quote(str(dest_dir))} {shlex.quote(str(src_path))}",
                label=f">>> Extracting EROFS image: {src_path.name}",
                check=False,
            )
            if rc == 0 and any(dest_dir.iterdir()):
                return
            print(f">>> [WARN] fsck.erofs --extract unavailable/failed for {src_path.name}; falling back to loop mount.", flush=True)

    mnt_tmp = work_dir / f".mnt_{src_path.stem}"
    mnt_tmp.mkdir(parents=True, exist_ok=True)
    mount_opts = "-t erofs -o ro,loop" if fs_type == "erofs" else "-o ro,loop"
    try:
        run_command(f"sudo mount {mount_opts} {shlex.quote(str(src_path))} {shlex.quote(str(mnt_tmp))}")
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
    for tree in extracted.values():
        for rel in rel_candidates:
            fc = tree / rel
            if not fc.is_file():
                continue
            for raw in fc.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = raw.strip()
                if s and not s.startswith("#") and s not in seen_rules:
                    seen_rules.add(s)
                    lines.append(s)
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
    if not prop_path.is_file() or not updates:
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


def stage_and_patch(
    donor_imgs: dict[str, Path],
    oem_cfg: dict,
    device: str,
    dev_cfg: dict,
    work_dir: Path,
) -> dict[str, Path]:
    """Extract donor partitions, debloat, merge OEM subpartitions, label SELinux, and pack ext4."""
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
    mke2fs = locate_host_tool("mke2fs", work_dir) or "mke2fs"
    e2fsdroid = locate_host_tool("e2fsdroid", work_dir)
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
    print(
        f">>> Repacked donor partitions total size: {total_bytes / (1024 ** 3):.2f} GiB "
        f"(RMX2170 super limit: {budget / (1024 ** 3):.2f} GiB)",
        flush=True,
    )
    if total_bytes > budget:
        print(
            f">>> [WARN] Repacked partitions exceed {budget} bytes by {(total_bytes - budget) // (1024 * 1024)} MB; add debloat globs before flashing!",
            flush=True,
        )
    return repacked

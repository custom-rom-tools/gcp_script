"""Linux mobile OS builder."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import struct
import time
import zipfile
from pathlib import Path

from builders.common import (
    announce_batch_start,
    announce_stage,
    banner,
    build_disk_banner_line,
    build_target_session,
    clean_sources,
    clone_local_manifest,
    invoke_helper,
    repo_init,
    run_command,
    shell_join,
    sync_sources,
    upload_artifacts,
)
from builders.locks import soong_build_lock
from shared.config import ccache_shell_commands, rebase_work_dir

LINUX_IMAGES = (
    "boot.img",
    "dtbo.img",
    "system.img",
    "vendor.img",
    "odm.img",
    "vbmeta.img",
)


def linux_lunch_targets(linux_cfg: dict, device: str, variant: str) -> list[str]:
    """Expand configured lunch targets for a Linux Mobile device and variant."""
    dev_cfg = linux_cfg.get("devices", {}).get(device, {})
    templates = list(dev_cfg.get("lunch") or linux_cfg["lunch_targets"])
    targets: list[str] = []
    for tpl in templates:
        expanded = str(tpl)
        if "{device}" in expanded or "{variant}" in expanded:
            expanded = expanded.format(device=device, variant=variant)
        elif not expanded.endswith(f"-{variant}"):
            expanded = f"{expanded}-{variant}"
        if expanded not in targets:
            targets.append(expanded)
    return targets


def _device_manifest_url(linux_cfg: dict, device: str) -> str:
    """Resolve per-device manifest URL template (e.g. {device}-manifest.git)."""
    return str(linux_cfg["device_manifest_url"]).format(device=device)


def dry_run_linux(linux_cfg: dict, linux_key: str, devices: list[str], variant: str) -> None:
    """Print validated configuration summary for a Linux OS target without building."""
    banner(f"=== [DRY-RUN] Linux OS Configuration Valid: {linux_cfg['name']} ===")
    print(f" OS Key   : {linux_key} ({linux_cfg.get('os_type', '')})")
    print(f" Variant  : {variant}")
    print(f" Work Dir : {linux_cfg['work_dir']}")
    print(f" Base     : {linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]")
    print(f" Manifest : {linux_cfg['device_manifest_url']} [{linux_cfg['device_manifest_branch']}]")
    print(f" Targets  : {' '.join(linux_cfg.get('build_targets', []))}")
    if linux_cfg.get("optional_targets"):
        print(f" Optional : {' '.join(linux_cfg['optional_targets'])}")
    for device in devices:
        lunches = ", ".join(linux_lunch_targets(linux_cfg, device, variant))
        print(f"  - {device}: lunch={lunches} | Upload -> {device.upper()}/{linux_cfg['upload_subdir']}")


def _apply_linux_patches(work_dir: Path, linux_cfg: dict) -> None:
    """Run configured Linux tree patches and shared adaptation repo patches when present."""
    patch_script_path = linux_cfg.get("patch_script")
    if patch_script_path:
        patch_script = work_dir / patch_script_path
        if patch_script.is_file():
            script_text = patch_script.read_text(encoding="utf-8", errors="ignore")
            cmd = f"bash {shlex.quote(str(patch_script))} --mb" if "--mb" in script_text else f"bash {shlex.quote(str(patch_script))}"
            run_command(cmd, cwd=work_dir, label=">>> Applying configured Linux patches")

    vendor = linux_cfg.get("device_vendor", "")
    common = linux_cfg.get("shared_common_device", "")
    if vendor and common:
        adapt_patch_script = work_dir / f"ubuntu-touch-{vendor}-{common}" / "patches" / "apply-patches.sh"
        if adapt_patch_script.is_file():
            run_command(
                f"bash {shlex.quote(str(adapt_patch_script))} {shlex.quote(str(work_dir))}",
                cwd=work_dir,
                label=">>> Applying shared Ubuntu Touch adaptation patches",
            )


def _check_linux_kernel_config(work_dir: Path, linux_cfg: dict, device: str) -> None:
    """Run bundled kernel config verifier in non-fatal diagnostic mode if present."""
    dev_cfg = linux_cfg.get("devices", {}).get(device, {})
    defconfig_rel = dev_cfg.get("kernel_config")
    if not defconfig_rel:
        return
    defconfig = work_dir / linux_cfg["kernel_config_path"].format(
        vendor=linux_cfg["device_vendor"],
        shared_device=linux_cfg["shared_device"],
        config=defconfig_rel,
    )
    if not defconfig.is_file():
        return
    for verifier_rel in linux_cfg.get("kernel_config_verifiers", []):
        verifier = work_dir / verifier_rel
        if verifier.is_file():
            cmd = f"{shlex.quote(str(verifier))} {shlex.quote(str(defconfig))}"
            if verifier.suffix != ".sh" and not os.access(verifier, os.X_OK):
                cmd = f"bash {cmd}"
            run_command(cmd, cwd=work_dir, label=f">>> Preflight kernel defconfig check ({verifier_rel})", check=False)
            break


def _compile_linux(
    work_dir: Path,
    linux_cfg: dict,
    lunch_targets: list[str],
) -> None:
    """Compile Android HAL and boot images for the selected Linux OS target."""
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    targets = list(linux_cfg.get("build_targets") or [])
    target_args = " ".join(shlex.quote(t) for t in targets)

    env_cmds = [
        "set -o pipefail",
        "export ALLOW_MISSING_DEPENDENCIES=true",
        'export LC_ALL="C.UTF-8"',
    ]
    vendor = linux_cfg.get("device_vendor", "")
    common = linux_cfg.get("shared_common_device", "")
    if vendor and common:
        bootanim = work_dir / f"ubuntu-touch-{vendor}-{common}" / "bootanimation" / "bootanimation.zip"
        if bootanim.is_file():
            env_cmds.append(f"export TARGET_BOOTANIMATION={shlex.quote(str(bootanim))}")
    env_cmds.extend([
        *ccache_shell_commands(),
        "set +e; source build/envsetup.sh; set -e",
        f"{{ {lunch_chain}; }}",
    ])
    with soong_build_lock(f"{linux_cfg['name']} ({target_args})", work_dir):
        announce_stage("compile", f"Compile {linux_cfg['name']} ({target_args})")
        run_command(
            shell_join([*env_cmds, "echo '>>> [SOONG_FINAL_BUILD]'", f"m -j{nproc} {target_args}"]),
            cwd=work_dir,
            label=f">>> Compiling {linux_cfg['name']} ({target_args}) [{lunch_targets[0]}]",
            pty=True,
        )

        for opt in linux_cfg.get("optional_targets") or []:
            if opt in targets:
                continue
            optional_path = linux_cfg.get("optional_target_paths", {}).get(opt)
            if optional_path and not (work_dir / optional_path).is_dir():
                continue
            rc = run_command(
                shell_join([*env_cmds, f"m -j{nproc} {shlex.quote(opt)}"]),
                cwd=work_dir,
                label=f">>> Building optional Linux target: {opt}",
                check=False,
                pty=True,
            )
            if rc != 0:
                print(f">>> [WARN] Optional target '{opt}' did not build cleanly; continuing.", flush=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _parse_deviceinfo(path: Path) -> dict[str, str]:
    """Parse simple key=\"value\" entries from a UBports deviceinfo file."""
    info: dict[str, str] = {}
    if not path.is_file():
        return info
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        info[k.strip()] = v.strip().strip('"').strip("'")
    return info


def _download_cached(url: str, dest: Path, label: str) -> Path:
    """Download a file into the cache directory if not already present."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        print(f">>> Using cached {label}: {dest}", flush=True)
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    run_command(f"curl -sSL --fail -o {shlex.quote(str(tmp))} {shlex.quote(url)}", cwd=dest.parent, label=f">>> Downloading {label}")
    tmp.replace(dest)
    return dest


def _parse_size_mb(deviceinfo: dict[str, str], linux_cfg: dict) -> int:
    """Resolve rootfs image size in MiB from deviceinfo_system_partition_size (e.g. '5120M') or config fallback."""
    raw = str(deviceinfo.get("deviceinfo_system_partition_size") or "").strip().upper()
    if raw.endswith("G") and raw[:-1].isdigit():
        return int(raw[:-1]) * 1024
    if raw.endswith("M") and raw[:-1].isdigit():
        return int(raw[:-1])
    if raw.isdigit():
        val = int(raw)
        return val // (1024 * 1024) if val > 1048576 else val
    return int(linux_cfg.get("rootfs_size_mb") or 5120)


def _format_os_version(raw: str) -> str:
    s = (raw or "11").strip()
    return f"{s}.0.0" if s.isdigit() else s


def _resolve_adaptation_dir(work_dir: Path, dev_tree: Path, linux_cfg: dict, device: str = "") -> Path:
    """Locate standalone ubuntu-touch-<vendor>-<common> repo or fallback to dev_tree/halium."""
    vendor = linux_cfg.get("device_vendor", "")
    common = linux_cfg.get("shared_common_device", "")
    if vendor and common:
        cand = work_dir / f"ubuntu-touch-{vendor}-{common}"
        if (device and (cand / f"deviceinfo-{device}").is_file()) or (cand / "deviceinfo").is_file():
            return cand
    return dev_tree / "halium"


def _resolve_deviceinfo_path(adaptation_dir: Path, device: str) -> Path:
    """Prefer upstream multi-device deviceinfo-<codename>, falling back to deviceinfo."""
    per_dev = adaptation_dir / f"deviceinfo-{device}"
    return per_dev if per_dev.is_file() else adaptation_dir / "deviceinfo"


def _resolve_archive_prefix(linux_cfg: dict, deviceinfo: dict[str, str], dev_tree: Path) -> str:
    """Derive archive prefix dynamically from Ubuntu Touch / Sailfish OS metadata."""
    configured = str(linux_cfg.get("archive_prefix") or "").strip()
    if configured:
        return configured

    os_type = str(linux_cfg.get("os_type") or "").lower()
    base_branch = str(linux_cfg.get("base_manifest_branch") or "")
    if os_type == "halium":
        ut_rel = str(deviceinfo.get("deviceinfo_ubuntu_touch_release") or "").strip()
        hal_ver = str(deviceinfo.get("deviceinfo_halium_version") or "").strip()
        if not hal_ver and base_branch.lower().startswith("halium-"):
            hal_ver = base_branch.split("-", 1)[1].split(".", 1)[0]
        parts = ["UbuntuTouch"]
        if ut_rel:
            parts.append(ut_rel)
        if hal_ver:
            parts.append(f"Halium{hal_ver}")
        return "-".join(parts)

    if os_type == "hybris":
        sf_rel = ""
        hadk = dev_tree / "hybris" / "hadk.env"
        if hadk.is_file():
            for line in hadk.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("RELEASE="):
                    sf_rel = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        hyb_ver = base_branch.split("-", 1)[1] if base_branch.lower().startswith("hybris-") else ""
        parts = ["SailfishOS"]
        if sf_rel:
            parts.append(sf_rel)
        if hyb_ver:
            parts.append(f"Hybris{hyb_ver}")
        return "-".join(parts)

    return str(linux_cfg.get("name") or "Linux").replace(" ", "")


def _build_halium_bootimg(
    work_dir: Path,
    out_dir: Path,
    linux_cfg: dict,
    deviceinfo: dict[str, str],
    dev_tree: Path,
    cache_dir: Path,
    stage_dir: Path,
    adaptation_dir: Path | None = None,
) -> Path:
    """Repack kernel + official Halium dynparts initrd (+ ramdisk-overlay) + dtb into boot.img."""
    initrd_url = deviceinfo.get("deviceinfo_prebuilt_boot_ramdisk_source") or linux_cfg.get("halium_initrd_url", "")
    initrd_name = "halium-boot-ramdisk-lvm.img" if "dynparts-lvm" in initrd_url else "halium-boot-ramdisk.img"
    initrd = _download_cached(initrd_url, cache_dir / initrd_name, "Halium dynparts initrd")
    ramdisk_for_boot = initrd
    adapt_root = adaptation_dir or _resolve_adaptation_dir(work_dir, dev_tree, linux_cfg)
    ramdisk_overlay = adapt_root / "ramdisk-overlay"
    if ramdisk_overlay.is_dir():
        ramdisk_for_boot = stage_dir / "halium-boot-ramdisk-merged.img"
        run_command(
            f"cp {shlex.quote(str(initrd))} {shlex.quote(str(ramdisk_for_boot))} && "
            f"(cd {shlex.quote(str(ramdisk_overlay))} && find . | cpio -o -H newc | gzip -9 >> {shlex.quote(str(ramdisk_for_boot))})",
            cwd=stage_dir,
            label=">>> Applying ramdisk-overlay to initrd (official cpio append)",
        )
    kernel = out_dir / "obj" / "KERNEL_OBJ" / "arch" / "arm64" / "boot" / "Image.gz"
    dtb = out_dir / "dtb.img"
    mkbootimg = work_dir / "out" / "host" / "linux-x86" / "bin" / "mkbootimg"
    for req in (kernel, dtb, mkbootimg):
        if not req.is_file():
            raise RuntimeError(f"missing required file for Halium boot.img: {req}")

    dest = stage_dir / "boot.img"
    cmdline = deviceinfo.get("deviceinfo_kernel_cmdline", "")
    args = [
        str(mkbootimg),
        "--kernel", str(kernel),
        "--ramdisk", str(ramdisk_for_boot),
        "--dtb", str(dtb),
        "--header_version", deviceinfo.get("deviceinfo_bootimg_header_version", "2"),
        "--pagesize", deviceinfo.get("deviceinfo_flash_pagesize") or deviceinfo.get("deviceinfo_bootimg_pagesize", "4096"),
        "--base", deviceinfo.get("deviceinfo_flash_offset_base") or deviceinfo.get("deviceinfo_bootimg_base", "0x00000000"),
        "--kernel_offset", deviceinfo.get("deviceinfo_flash_offset_kernel") or deviceinfo.get("deviceinfo_bootimg_kernel_offset", "0x00008000"),
        "--ramdisk_offset", deviceinfo.get("deviceinfo_flash_offset_ramdisk") or deviceinfo.get("deviceinfo_bootimg_ramdisk_offset", "0x01000000"),
        "--tags_offset", deviceinfo.get("deviceinfo_flash_offset_tags") or deviceinfo.get("deviceinfo_bootimg_tags_offset", "0x00000100"),
        "--dtb_offset", deviceinfo.get("deviceinfo_flash_offset_dtb") or deviceinfo.get("deviceinfo_bootimg_dtb_offset", "0x01f00000"),
        "--os_version", _format_os_version(deviceinfo.get("deviceinfo_bootimg_os_version") or str(linux_cfg.get("boot_os_version") or "11")),
        "--os_patch_level", str(deviceinfo.get("deviceinfo_bootimg_os_patch_level") or linux_cfg.get("boot_patch_level") or "2024-02"),
        "--board", deviceinfo.get("deviceinfo_bootimg_board", ""),
        "--cmdline", cmdline,
        "-o", str(dest),
    ]
    run_command(" ".join(shlex.quote(a) for a in args), cwd=stage_dir, label=">>> Building bootable Halium boot.img")
    max_bytes = int(deviceinfo.get("deviceinfo_bootimg_partition_size") or 0)
    if max_bytes and dest.stat().st_size > max_bytes:
        raise RuntimeError(f"Halium boot.img ({dest.stat().st_size} bytes) exceeds partition size ({max_bytes} bytes)")
    return dest


def _build_ut_rootfs_img(
    out_dir: Path,
    linux_cfg: dict,
    device: str,
    deviceinfo_path: Path,
    cache_dir: Path,
    stage_dir: Path,
) -> Path:
    """Create sparse ext4 Ubuntu Touch system.img containing android-rootfs.img."""
    deviceinfo = _parse_deviceinfo(deviceinfo_path)
    rootfs_url = deviceinfo.get("deviceinfo_rootfs_url") or linux_cfg.get("rootfs_url", "")
    rootfs_tar = _download_cached(rootfs_url, cache_dir / Path(rootfs_url).name, "Ubuntu Touch rootfs")
    android_sys = out_dir / "system.img"
    if not android_sys.is_file():
        raise RuntimeError(f"missing Android container image: {android_sys}")

    size_mb = _parse_size_mb(deviceinfo, linux_cfg)
    ota_channel = str(deviceinfo.get("deviceinfo_ota_channel") or linux_cfg.get("ota_channel") or "24.04-2.x/arm64/android9plus/daily")
    raw_img = stage_dir / "ubuntu-raw.img"
    sparse_img = stage_dir / "system.img"
    mnt = stage_dir / "mnt_rootfs"
    script = "\n".join([
        "set -euo pipefail",
        f"rm -f {shlex.quote(str(raw_img))} {shlex.quote(str(sparse_img))}",
        f"truncate -s {size_mb}M {shlex.quote(str(raw_img))}",
        f"mkfs.ext4 -F -b 4096 -L ubuntu {shlex.quote(str(raw_img))} >/dev/null",
        f"if dumpe2fs -h {shlex.quote(str(raw_img))} 2>/dev/null | grep -q orphan_file; then tune2fs -O '^orphan_file' {shlex.quote(str(raw_img))} >/dev/null; fi",
        f"sudo mkdir -p {shlex.quote(str(mnt))}",
        f"sudo mount -o loop {shlex.quote(str(raw_img))} {shlex.quote(str(mnt))}",
        f"trap 'sudo umount {shlex.quote(str(mnt))} 2>/dev/null || true' EXIT",
        f"sudo tar --numeric-owner -xpf {shlex.quote(str(rootfs_tar))} -C {shlex.quote(str(mnt))}",
        f"sudo mkdir -p {shlex.quote(str(mnt))}/var/lib/lxc/android {shlex.quote(str(mnt))}/etc/default {shlex.quote(str(mnt))}/etc/system-image/config.d {shlex.quote(str(mnt))}/etc/deviceinfo",
        f"sudo cp {shlex.quote(str(android_sys))} {shlex.quote(str(mnt))}/var/lib/lxc/android/android-rootfs.img",
        f"sudo chmod 0644 {shlex.quote(str(mnt))}/var/lib/lxc/android/android-rootfs.img",
        f"printf 'ADBD_SECURE=0\\n' | sudo tee {shlex.quote(str(mnt))}/etc/default/adbd >/dev/null",
        f"printf '[service]\\nbase: system-image.ubports.com\\nhttp_port: 80\\nhttps_port: 443\\nchannel: {ota_channel}\\ndevice: {device}\\nbuild_number: 1\\n' | sudo tee {shlex.quote(str(mnt))}/etc/system-image/channel.ini >/dev/null",
        f"sudo ln -sf ../client.ini {shlex.quote(str(mnt))}/etc/system-image/config.d/00_default.ini",
        f"sudo ln -sf ../channel.ini {shlex.quote(str(mnt))}/etc/system-image/config.d/01_channel.ini",
        f"if [ -f {shlex.quote(str(mnt))}/usr/lib/python3/dist-packages/systemimage/helpers.py ]; then sudo sed -i 's/delta = timedelta(seconds=get_android_offset())/delta = timedelta(seconds=get_android_offset()) if timestamp.year < 2020 else timedelta(0)/' {shlex.quote(str(mnt))}/usr/lib/python3/dist-packages/systemimage/helpers.py; fi",
        f"sudo cp {shlex.quote(str(deviceinfo_path))} {shlex.quote(str(mnt))}/etc/deviceinfo/halium.deviceinfo",
        f"OVERLAY_SRC={shlex.quote(str(deviceinfo_path.parent / 'overlay' / 'system'))}; "
        f"if [ -d \"$OVERLAY_SRC\" ]; then "
        f"if grep -q '^deviceinfo_use_overlaystore=\"true\"' {shlex.quote(str(deviceinfo_path))}; then "
        f"sudo mkdir -p {shlex.quote(str(mnt))}/opt/halium-overlay && sudo cp -a \"$OVERLAY_SRC\"/. {shlex.quote(str(mnt))}/opt/halium-overlay/ && sudo chown -R root:root {shlex.quote(str(mnt))}/opt/halium-overlay; "
        f"else "
        f"sudo tar -C \"$OVERLAY_SRC\" -cf - . | sudo tar --keep-directory-symlink -C {shlex.quote(str(mnt))} -xpf -; "
        f"fi; fi",
        "sync",
        f"sudo umount {shlex.quote(str(mnt))}",
        "trap - EXIT",
        f"e2fsck -fy {shlex.quote(str(raw_img))} >/dev/null 2>&1 || true",
        f"img2simg {shlex.quote(str(raw_img))} {shlex.quote(str(sparse_img))}",
        f"rm -f {shlex.quote(str(raw_img))}",
    ])
    run_command(f"bash -c {shlex.quote(script)}", cwd=stage_dir, label=f">>> Building bootable Ubuntu Touch rootfs system.img ({size_mb}M)")
    return sparse_img


def _raw_image_size(path: Path) -> int:
    """Return uncompressed byte size for Android sparse or raw partition images."""
    with path.open("rb") as fh:
        hdr = fh.read(28)
    if len(hdr) == 28:
        magic, _maj, _min, _file_hdr_sz, _chunk_hdr_sz, blk_sz, total_blks = struct.unpack("<IHHHHII", hdr[:20])
        if magic == 0xED26FF3A:
            return int(blk_sz) * int(total_blks)
    return path.stat().st_size


def _build_recovery_update_binary(
    linux_cfg: dict,
    device: str,
    image_sizes: dict[str, int],
    *,
    boot_img_name: str,
    max_file_bytes: int | None = None,
) -> str:
    """Generate a POSIX shell update-binary for OrangeFox/TWRP dynamic-partition flashing."""
    logical_parts = [p for p in ("system", "vendor", "odm") if f"{p}.img" in image_sizes]
    size_vars = "\n".join(f"SIZE_{p.upper()}={image_sizes[f'{p}.img']}" for p in logical_parts)
    scratch_bytes = max_file_bytes if max_file_bytes is not None else max((s for s in image_sizes.values()), default=0)
    max_file_mb = scratch_bytes // (1024 * 1024) + 256
    # Use the largest single compressed/sparse entry for scratch space requirement
    # (exact check uses actual zip size at runtime too).
    flash_logical_cmds = []
    for part in logical_parts:
        flash_logical_cmds.append(f'flash_img "images/{part}.img" "/dev/block/mapper/{part}" "{part}"')
    flash_logical_block = "\n".join(flash_logical_cmds)

    raw_part_cmds = []
    if boot_img_name in image_sizes:
        raw_part_cmds.append(f'flash_img "images/{boot_img_name}" "/dev/block/by-name/boot" "boot"')
    for raw_name, target in (("dtbo.img", "dtbo"), ("vbmeta.img", "vbmeta")):
        if raw_name in image_sizes:
            raw_part_cmds.append(
                f'if [ -e "/dev/block/by-name/{target}" ]; then '
                f'flash_img "images/{raw_name}" "/dev/block/by-name/{target}" "{target}"; fi'
            )
    flash_raw_block = "\n".join(raw_part_cmds)

    resize_cmds = []
    for part in logical_parts:
        var = f"$SIZE_{part.upper()}"
        resize_cmds.extend([
            f'lptools remove "{part}" >/dev/null 2>&1 || true',
            f'lptools create "{part}" {var} || abort "Failed to create logical partition {part} ({var} bytes)"',
            f'[ -e "/dev/block/mapper/{part}" ] || lptools map "{part}" || abort "Failed to map logical partition {part}"',
            f'[ -e "/dev/block/mapper/{part}" ] || abort "Mapped device /dev/block/mapper/{part} missing"',
        ])
    resize_block = "\n".join(resize_cmds)

    return f"""#!/sbin/sh
OUTFD="$2"
ZIPFILE="$3"

ui_print() {{
    echo "ui_print $1" >> "/proc/self/fd/$OUTFD"
    echo "ui_print" >> "/proc/self/fd/$OUTFD"
}}

abort() {{
    ui_print "ERROR: $1"
    cleanup
    exit 1
}}

WORK=""
cleanup() {{
    if [ -n "$WORK" ] && [ -d "$WORK" ]; then
        rm -rf "$WORK"
    fi
}}
trap cleanup EXIT

ui_print "========================================"
ui_print " {linux_cfg['name']}"
ui_print " Device: {device} (Recovery Installer)"
ui_print "========================================"

for tool in unzip dd lptools simg2img od df; do
    command -v "$tool" >/dev/null 2>&1 || abort "Missing required recovery tool: $tool"
done

[ -e "/dev/block/by-name/boot" ] || abort "Missing /dev/block/by-name/boot"
[ -e "/dev/block/by-name/super" ] || abort "Missing /dev/block/by-name/super (dynamic partitions required)"

# Pick a writable staging directory with enough free space for extracting one image at a time.
MIN_KB={max(1024 * 512, min(max_file_mb, 6144) * 1024)}
for cand in /tmp /data/local/tmp /cache /sdcard; do
    mkdir -p "$cand" 2>/dev/null || continue
    AVAIL_KB=$(df -k "$cand" 2>/dev/null | awk 'NR==2 {{print $4}}')
    case "$AVAIL_KB" in
        ''|*[!0-9]*) continue ;;
    esac
    if [ "$AVAIL_KB" -ge "$MIN_KB" ]; then
        WORK="$cand/.linux_flash_$$"
        break
    fi
done
[ -n "$WORK" ] || abort "Need at least $((MIN_KB / 1024)) MB free in /tmp, /data/local/tmp, /cache, or /sdcard"
mkdir -p "$WORK" || abort "Failed to create staging dir $WORK"
ui_print "- Staging dir: $WORK"

{size_vars}

ui_print "- Unmounting partitions..."
for mp in /system_root /system /vendor /odm /product /system_ext /my_product /my_engineering /my_stock /my_heytap /my_company /my_carrier /my_region /my_preload; do
    umount "$mp" >/dev/null 2>&1 || true
done

if [ -n "{ ' '.join(logical_parts) }" ]; then
    ui_print "- Preparing dynamic super partition layout..."
    for p in system system_ext product vendor odm my_product my_engineering my_stock my_heytap my_company my_carrier my_region my_preload; do
        lptools unmap "$p" >/dev/null 2>&1 || true
    done
    # Remove extra Android dynamic partitions so Linux rootfs fits inside super.
    for p in product system_ext my_product my_engineering my_stock my_heytap my_company my_carrier my_region my_preload; do
        lptools remove "$p" >/dev/null 2>&1 || true
    done
    {resize_block}
fi

flash_img() {{
    ARC="$1"
    DEST="$2"
    LABEL="$3"
    TMP_IMG="$WORK/$(basename "$ARC")"
    rm -f "$TMP_IMG"
    ui_print "- Extracting $LABEL..."
    unzip -p "$ZIPFILE" "$ARC" > "$TMP_IMG" || abort "Failed to extract $ARC"
    MAGIC=$(od -An -tx4 -N4 "$TMP_IMG" 2>/dev/null | tr -d ' \\n')
    if [ "$MAGIC" = "ed26ff3a" ]; then
        ui_print "- Flashing sparse $LABEL -> $DEST..."
        simg2img "$TMP_IMG" "$DEST" || abort "simg2img failed for $LABEL"
    else
        ui_print "- Flashing raw $LABEL -> $DEST..."
        dd if="$TMP_IMG" of="$DEST" bs=4M conv=fsync || abort "dd failed for $LABEL"
    fi
    rm -f "$TMP_IMG"
    sync
}}

{flash_logical_block}
{flash_raw_block}

ui_print "========================================"
ui_print " Install complete!"
ui_print " Note: First install from Android?"
ui_print "       Format Data (type 'yes') before reboot."
ui_print "       Updates over same OS keep user data."
ui_print "========================================"
exit 0
"""


def _package_linux_artifacts(work_dir: Path, linux_cfg: dict, device: str) -> list[Path]:
    """Bundle built images into both a fastboot zip and a recovery-flashable zip."""
    out_dir = work_dir / "out" / "target" / "product" / device
    if not out_dir.is_dir():
        raise RuntimeError(f"Output directory not found: {out_dir}")

    built_images = [
        out_dir / img_name
        for img_name in (linux_cfg["boot_image"], *LINUX_IMAGES)
        if (out_dir / img_name).is_file() and (out_dir / img_name).stat().st_size > 0
    ]
    if not any(p.name in (linux_cfg["boot_image"], "boot.img") for p in built_images):
        raise RuntimeError("no boot image was produced")

    dev_tree = work_dir / "device" / linux_cfg["device_vendor"] / device
    adaptation_dir = _resolve_adaptation_dir(work_dir, dev_tree, linux_cfg, device)
    deviceinfo_path = _resolve_deviceinfo_path(adaptation_dir, device)
    stage_dir: Path | None = None
    fastboot_extra_files: list[tuple[Path, str]] = []
    final_images = list(built_images)

    deviceinfo = _parse_deviceinfo(deviceinfo_path)
    initrd_url = deviceinfo.get("deviceinfo_prebuilt_boot_ramdisk_source") or linux_cfg.get("halium_initrd_url")
    rootfs_url = deviceinfo.get("deviceinfo_rootfs_url") or linux_cfg.get("rootfs_url")

    if initrd_url and rootfs_url and deviceinfo_path.is_file():
        cache_dir = work_dir.parent / "ut-cache"
        stage_dir = work_dir.parent / f"ut-stage-{device.lower()}"
        shutil.rmtree(stage_dir, ignore_errors=True)
        stage_dir.mkdir(parents=True, exist_ok=True)

        halium_boot = _build_halium_bootimg(
            work_dir, out_dir, linux_cfg, deviceinfo, dev_tree, cache_dir, stage_dir, adaptation_dir=adaptation_dir
        )
        ut_system = _build_ut_rootfs_img(out_dir, linux_cfg, device, deviceinfo_path, cache_dir, stage_dir)

        size_mb = _parse_size_mb(deviceinfo, linux_cfg)
        size_bytes = size_mb * 1024 * 1024
        flash_notes = stage_dir / "FLASH_INSTRUCTIONS.txt"
        flash_notes.write_text(
            f"{linux_cfg['name']} - {device} (Fastboot)\n"
            f"Bootable package built with Halium dynparts initrd and UBports rootfs.\n\n"
            f"Clean Flash (first install / from Android, WIPES userdata, unlocked bootloader):\n"
            f"  fastboot flash boot boot.img\n"
            f"  fastboot flash dtbo dtbo.img\n"
            f"  fastboot reboot fastboot\n"
            f"  fastboot delete-logical-partition product\n"
            f"  fastboot delete-logical-partition system_ext\n"
            f"  fastboot resize-logical-partition system {size_bytes}\n"
            f"  fastboot flash system system.img\n"
            f"  fastboot flash vendor vendor.img\n"
            f"  fastboot flash odm odm.img\n"
            f"  # Wipe userdata (choose one):\n"
            f"  fastboot format:ext4 userdata   # format as ext4 (recommended for Halium)\n"
            f"  # fastboot -w                   # default/normal wipe (f2fs)\n"
            f"  fastboot reboot\n\n"
            f"Dirty Flash (updating existing {linux_cfg['name']} install, keeps userdata):\n"
            f"  fastboot flash boot boot.img\n"
            f"  fastboot flash dtbo dtbo.img\n"
            f"  fastboot reboot fastboot\n"
            f"  fastboot resize-logical-partition system {size_bytes}\n"
            f"  fastboot flash system system.img\n"
            f"  fastboot flash vendor vendor.img\n"
            f"  fastboot flash odm odm.img\n"
            f"  fastboot reboot\n",
            encoding="utf-8",
        )
        fastboot_extra_files.append((flash_notes, "FLASH_INSTRUCTIONS.txt"))
        replaced = {"boot.img": halium_boot, "halium-boot.img": halium_boot, "system.img": ut_system}
        final_images = []
        seen_names: set[str] = set()
        for img in built_images:
            cand = replaced.get(img.name, img)
            if cand.name not in seen_names:
                seen_names.add(cand.name)
                final_images.append(cand)

    prefix = _resolve_archive_prefix(linux_cfg, deviceinfo, dev_tree)
    stamp = time.strftime("%Y%m%d")
    fastboot_zip = out_dir / f"{prefix}-{device.upper()}-{stamp}-fastboot.zip"
    recovery_zip = out_dir / f"{prefix}-{device.upper()}-{stamp}-recovery.zip"

    meta_entries: list[tuple[Path, str]] = []
    for meta_rel in linux_cfg.get("metadata_files", []):
        meta_path = dev_tree / meta_rel
        if meta_path.is_file():
            meta_entries.append((meta_path, f"{meta_path.parent.name}/{meta_path.name}"))

    sha_map = {img.name: _sha256_file(img) for img in final_images}
    meta_sha = {arc: _sha256_file(src) for src, arc in meta_entries}
    image_raw_sizes = {img.name: _raw_image_size(img) for img in final_images}
    boot_img_name = "boot.img" if "boot.img" in image_raw_sizes else linux_cfg["boot_image"]

    try:
        print(f">>> Packaging fastboot bundle: {fastboot_zip.name}...", flush=True)
        fb_sha_lines = [f"{sha_map[img.name]}  {img.name}" for img in final_images]
        fb_sha_lines.extend(f"{meta_sha[arc]}  {arc}" for _, arc in meta_entries)
        with zipfile.ZipFile(fastboot_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as zf:
            for img in final_images:
                zf.write(img, arcname=img.name)
            for src, arc in meta_entries:
                zf.write(src, arcname=arc)
            for src, arc in fastboot_extra_files:
                zf.write(src, arcname=arc)
            zf.writestr("SHA256SUMS", "\n".join(fb_sha_lines) + "\n")

        print(f">>> Packaging recovery-flashable zip: {recovery_zip.name}...", flush=True)
        rec_sha_lines = [f"{sha_map[img.name]}  images/{img.name}" for img in final_images]
        rec_sha_lines.extend(f"{meta_sha[arc]}  {arc}" for _, arc in meta_entries)
        max_packed_bytes = max((img.stat().st_size for img in final_images), default=0)
        update_binary = _build_recovery_update_binary(
            linux_cfg,
            device,
            image_raw_sizes,
            boot_img_name=boot_img_name,
            max_file_bytes=max_packed_bytes,
        )
        with zipfile.ZipFile(recovery_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as zf:
            zi = zipfile.ZipInfo("META-INF/com/google/android/update-binary")
            zi.external_attr = 0o755 << 16
            zf.writestr(zi, update_binary)
            zf.writestr("META-INF/com/google/android/updater-script", "# Linux OS Recovery Installer\n")
            for img in final_images:
                zf.write(img, arcname=f"images/{img.name}")
            for src, arc in meta_entries:
                zf.write(src, arcname=arc)
            zf.writestr("SHA256SUMS", "\n".join(rec_sha_lines) + "\n")
    finally:
        if stage_dir is not None:
            shutil.rmtree(stage_dir, ignore_errors=True)
    return [recovery_zip, fastboot_zip]


def build_linux(
    linux_cfg: dict,
    linux_key: str,
    devices: list[str],
    variant: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    batch_offset: int = 0,
    batch_total: int = 1,
) -> tuple[list[str], list[str]]:
    """Sync, patch, compile, package, and upload a Linux mobile OS build."""
    work_dir = rebase_work_dir(linux_cfg["work_dir"], linux_cfg["disk_mount"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    linux_name = linux_cfg["name"]
    banner(
        f"Building {linux_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f"{build_disk_banner_line()}"
        f" Base Repo : {linux_cfg['base_manifest_url']} [{linux_cfg['base_manifest_branch']}]\n"
        f" Manifest  : {linux_cfg['device_manifest_url']} [{linux_cfg['device_manifest_branch']}]\n"
        f" Variant   : {variant}",
        show_options=True,
    )

    successes: list[str] = []
    failures: list[str] = []
    for dev_idx, device in enumerate(devices):
        preset = None if dev_idx == 0 else {"init": "shared", "sync": "shared", "patch": "shared"}
        target_desc = f"--linux {linux_key} --dev {device}"
        try:
            with build_target_session(
                target_desc,
                display_label=f"{linux_name} - {device}",
                variant=variant,
                work_dir=work_dir,
                batch_index=batch_offset + dev_idx + 1,
                batch_total=batch_total,
                preset_stages=preset,
            ):
                if dev_idx == 0:
                    device_root = work_dir / "device" / linux_cfg["device_vendor"]
                    for rel in (
                        ".repo/local_manifests",
                        f"device/{linux_cfg['device_vendor']}/{linux_cfg['shared_device']}",
                        f"device/{linux_cfg['device_vendor']}/{linux_cfg['shared_common_device']}",
                    ):
                        shutil.rmtree(work_dir / rel, ignore_errors=True)
                    for configured_device in linux_cfg["devices"]:
                        shutil.rmtree(device_root / configured_device, ignore_errors=True)

                    repo_init(work_dir, linux_cfg["base_manifest_url"], linux_cfg["base_manifest_branch"], git_lfs=True)
                    clone_local_manifest(work_dir, _device_manifest_url(linux_cfg, device), linux_cfg["device_manifest_branch"])
                    clean_sources(work_dir)
                    sync_sources(work_dir)
                    _apply_linux_patches(work_dir, linux_cfg)
                    invoke_helper("patch.py", ["--target", "linux", "--flavor", linux_key, "--dev", "all"], work_dir)
                elif "{device}" in str(linux_cfg.get("device_manifest_url", "")):
                    shutil.rmtree(work_dir / ".repo" / "local_manifests", ignore_errors=True)
                    clone_local_manifest(work_dir, _device_manifest_url(linux_cfg, device), linux_cfg["device_manifest_branch"])
                    sync_sources(work_dir)

                _check_linux_kernel_config(work_dir, linux_cfg, device)
                out_dir = work_dir / "out" / "target" / "product" / device
                if out_dir.is_dir():
                    for stale_img in LINUX_IMAGES:
                        candidate = out_dir / stale_img
                        if candidate.is_file():
                            candidate.unlink()
                    dev_tree = work_dir / "device" / linux_cfg["device_vendor"] / device
                    adapt_dir = _resolve_adaptation_dir(work_dir, dev_tree, linux_cfg, device)
                    dinfo = _parse_deviceinfo(_resolve_deviceinfo_path(adapt_dir, device))
                    prefix = _resolve_archive_prefix(linux_cfg, dinfo, dev_tree)
                    if prefix:
                        for stale_zip in out_dir.glob(f"{prefix}-{device.upper()}-*.zip*"):
                            if stale_zip.is_file():
                                stale_zip.unlink()

                lunch_targets = linux_lunch_targets(linux_cfg, device, variant)
                _compile_linux(work_dir, linux_cfg, lunch_targets)
                announce_stage("package", f"Package Linux Archives ({device})")
                bundles = _package_linux_artifacts(work_dir, linux_cfg, device)

                remote_subdir = f"{device.upper()}/{linux_cfg['upload_subdir']}"
                if not upload_artifacts(
                    work_dir, remote_subdir, device, "linux",
                    sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_paths=bundles,
                ):
                    raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [SUCCESS] {linux_name} build succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {linux_name} for {device}: {exc}", flush=True)
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    return successes, failures


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run a Linux OS build from parsed CLI arguments."""
    from shared.config import load_config, resolve_entry, select_devices

    successes: list[str] = []
    failures: list[str] = []
    linux_data = load_config("linux")
    target_arg = getattr(args, "linux", None) or getattr(args, "port", None) or ""
    if target_arg.lower() == "all":
        linux_keys = list(linux_data.keys())
    else:
        linux_keys = [
            resolve_entry(linux_data, item.strip(), "Linux OS")
            for item in target_arg.split(",") if item.strip()
        ]

    plan = []
    for l_key in linux_keys:
        cfg = linux_data[l_key]
        devices = select_devices(cfg.get("devices", {}), args.dev)
        variant = args.variant or os.environ.get("BUILD_VARIANT") or cfg["default_variant"]
        plan.append((l_key, cfg, devices, variant))

    if args.dry_run:
        for l_key, cfg, devices, variant in plan:
            dry_run_linux(cfg, l_key, devices, variant)
        return successes, failures, True

    batch_items = [f"{cfg['name']} • {d}" for _, cfg, devs, _ in plan for d in devs]
    batch_total = len(batch_items)
    if batch_total > 1:
        first_key, first_cfg, first_devs, first_var = plan[0]
        os_sel = "all" if target_arg.lower() == "all" else ",".join(k for k, _, _, _ in plan)
        all_devs = list(dict.fromkeys(d for _, _, devs, _ in plan for d in devs))
        announce_batch_start(
            batch_items,
            f"--linux {os_sel} --dev {','.join(all_devs)}",
            variant=first_var,
            work_dir=first_cfg["work_dir"],
        )

    offset = 0
    for l_key, cfg, devices, variant in plan:
        os.environ["BUILD_VARIANT"] = variant
        ok, failed = build_linux(
            cfg, l_key, devices, variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
            batch_offset=offset, batch_total=batch_total,
        )
        offset += len(devices)
        successes.extend(f"{cfg['name']} - {d}" for d in ok)
        failures.extend(f"{cfg['name']} - {d}" for d in failed)
        if failures:
            break
    return successes, failures, False

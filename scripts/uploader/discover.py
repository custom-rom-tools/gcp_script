"""Artifact discovery, sorting, companion matching, and recovery normalization."""

from __future__ import annotations

import re
import time
from pathlib import Path

from shared.config import load_config, load_rom_flavor_names
from uploader.metadata import (
    detect_twrp_version,
    generate_md5sum,
    generate_sha256sum,
    get_workspace_roots,
)


def _load_config_devices() -> tuple[list[str], str]:
    """Load device codes and default recovery device from JSON configs."""
    devices: list[str] = []
    default_recovery = ""
    try:
        for rom_cfg in load_config("rom").values():
            for ver_cfg in (rom_cfg.get("versions") or {}).values():
                for code in ver_cfg.get("devices") or {}:
                    if code not in devices:
                        devices.append(code)
    except Exception:
        pass
    try:
        for rec_cfg in load_config("recovery").values():
            for code in rec_cfg.get("devices") or {}:
                if code not in devices:
                    devices.append(code)
                if not default_recovery:
                    default_recovery = code
    except Exception:
        pass
    try:
        for port_cfg in load_config("port").values():
            for code in port_cfg.get("devices") or {}:
                if code not in devices:
                    devices.append(code)
    except Exception:
        pass
    try:
        for oem_cfg in load_config("oem_port").values():
            for code in oem_cfg.get("devices") or {}:
                if code not in devices:
                    devices.append(code)
    except Exception:
        pass
    return devices, default_recovery


def get_build_sort_key(file_path: Path) -> tuple[str, float]:
    """Sort key: 8-digit date (YYYYMMDD) then file modification time."""
    date_match = re.search(r"(20\d{6})", file_path.name)
    date_str = date_match.group(1) if date_match else "00000000"
    return (date_str, file_path.stat().st_mtime)


def find_companions(artifact: Path) -> list[Path]:
    """Find companion checksum/manifest/changelog files (.sha256sum, .md5sum, .json, .txt)."""
    companions: list[Path] = []
    parent = artifact.parent
    name = artifact.name
    stem = artifact.stem

    has_sha = any(
        (parent / f"{name}{ext}").is_file() and (parent / f"{name}{ext}").stat().st_size > 0
        for ext in (".sha256sum", ".sha256")
    )

    for cand in sorted(parent.iterdir()):
        if not cand.is_file() or cand.stat().st_size == 0 or cand == artifact:
            continue

        cand_suffix = cand.suffix.lower()
        if cand_suffix in {".img", ".zip", ".tar", ".gz", ".br", ".lz4"}:
            continue

        if artifact.suffix.lower() == ".zip" and ".img." in cand.name.lower():
            continue
        if artifact.suffix.lower() == ".img" and ".zip." in cand.name.lower():
            continue

        is_match = (
            "changelog" in cand.name.lower()
            or cand.name.startswith(name)
            or cand.stem == stem
        )
        if not is_match:
            continue

        if has_sha and cand_suffix in {".md5sum", ".md5"}:
            continue

        if cand_suffix in {".sha256sum", ".sha256", ".md5sum", ".md5", ".json"}:
            if cand not in companions:
                companions.append(cand)
        elif cand_suffix == ".txt" and ("changelog" in cand.name.lower() or cand.stem == stem):
            if cand not in companions:
                companions.append(cand)

    return companions


def resolve_target_path(item: str) -> Path:
    """Resolve an input item to a Path, checking direct path, cwd, or workspace mounts."""
    p = Path(item)
    if p.exists():
        return p

    cwd = Path.cwd().resolve()
    if cwd.name.lower() == item.lower():
        return cwd

    base = Path("out/target/product")
    for cand in (base / item, base / item.lower(), base / item.upper()):
        if cand.is_dir():
            return cand

    cur = cwd
    while cur != cur.parent:
        cand = cur / "out" / "target" / "product" / item
        if cand.is_dir():
            return cand
        cand = cur / item
        if cand.is_dir() and (cur / "out").is_dir():
            return cand
        cur = cur.parent

    for mnt_base in get_workspace_roots():
        for cand in (mnt_base / "out" / "kernel", mnt_base / "out" / "target" / "product" / item):
            if cand.is_dir():
                return cand

    return p


def is_rom_zip(p: Path) -> bool:
    """Validate whether a zip file is a cooked ROM installer."""
    name = p.name.lower()
    stem = p.stem.lower()
    if any(ign in name for ign in ("target_files", "target-files", "symbols", "orangefox", "ofrp", "twrp")):
        return False
    if any(ign in stem for ign in ("incremental", "ota_update", "ota-package")):
        return False
    return True


def _glob_product_files(search_dir: Path, suffix: str) -> list[Path]:
    files = list(search_dir.glob(f"*{suffix}"))
    if not files and search_dir.name == "product":
        files = list(search_dir.glob(f"*/*{suffix}"))
    return files


def discover_candidates(search_dir: Path, build_type: str, remote_subdir: str = "") -> list[Path]:
    """Discover target artifacts in output directory based on build type."""
    candidates: list[Path] = []
    sub_lower = remote_subdir.lower()

    match build_type.lower():
        case "recovery":
            all_zips = _glob_product_files(search_dir, ".zip")
            rec_flavor = ""
            if any(k in sub_lower for k in ("orangefox", "ofrp")):
                rec_flavor = "orangefox"
            elif "twrp" in sub_lower:
                rec_flavor = "twrp"

            flavor_keys = ("orangefox", "ofrp") if rec_flavor == "orangefox" else ("twrp",)
            zips = [
                z for z in all_zips
                if any(k in z.name.lower() for k in ("orangefox", "ofrp", "twrp", "recovery"))
                and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
            ]
            if rec_flavor:
                zips = [z for z in zips if any(fk in z.name.lower() for fk in flavor_keys)] or zips
            if zips:
                zips.sort(key=get_build_sort_key, reverse=True)
                candidates.append(zips[0])

            all_imgs = _glob_product_files(search_dir, ".img")
            imgs = [i for i in all_imgs if any(k in i.name.lower() for k in ("orangefox", "ofrp", "twrp", "recovery"))]
            if rec_flavor:
                imgs = [i for i in imgs if any(fk in i.name.lower() for fk in flavor_keys)] or imgs
            if imgs:
                branded = [i for i in imgs if any(k in i.name.lower() for k in ("orangefox", "ofrp", "twrp"))]
                chosen = branded or imgs
                chosen.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                candidates.append(chosen[0])

        case "kernel":
            all_zips = _glob_product_files(search_dir, ".zip")
            kernel_zips = [
                z for z in all_zips
                if not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
            ]
            if kernel_zips:
                kernel_zips.sort(key=get_build_sort_key, reverse=True)
                candidates.append(kernel_zips[0])
            else:
                all_imgs = _glob_product_files(search_dir, ".img")
                imgs = [
                    i for i in all_imgs
                    if i.name.lower() == "boot.img"
                    or i.stem.lower().startswith(("boot-", "boot_"))
                ]
                if not imgs:
                    skip = ("recovery", "dtbo", "logo", "vbmeta", "super", "vendor_boot", "init_boot")
                    imgs = [i for i in all_imgs if not any(s in i.name.lower() for s in skip)]
                if imgs:
                    imgs.sort(key=get_build_sort_key, reverse=True)
                    candidates.append(imgs[0])
                dtbo_imgs = [i for i in all_imgs if i.name.lower() == "dtbo.img"]
                if dtbo_imgs:
                    dtbo_imgs.sort(key=get_build_sort_key, reverse=True)
                    candidates.append(dtbo_imgs[0])

        case "port":
            all_zips = _glob_product_files(search_dir, ".zip")
            port_zips = [
                z for z in all_zips
                if any(k in z.name.lower() for k in ("ubuntutouch", "halium", "sailfish", "hybris"))
                and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
            ]
            if port_zips:
                port_zips.sort(key=get_build_sort_key, reverse=True)
                candidates.append(port_zips[0])
            else:
                for img_name in ("halium-boot.img", "hybris-boot.img", "boot.img", "dtbo.img"):
                    img_path = search_dir / img_name
                    if img_path.is_file() and img_path.stat().st_size > 0:
                        candidates.append(img_path)

        case "port-rom":
            all_zips = _glob_product_files(search_dir, ".zip")
            oem_zips = [
                z for z in all_zips
                if any(k in z.name.lower() for k in ("oxygenos", "coloros", "realmeui", "hyperos", "oneui", "nothingos", "originos", "pixelui", "helloui", "magicos", "-port-"))
                and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
            ]
            chosen_zips = oem_zips or [z for z in all_zips if is_rom_zip(z)]
            if chosen_zips:
                chosen_zips.sort(key=get_build_sort_key, reverse=True)
                candidates.append(chosen_zips[0])

        case "rom" | _:
            all_zips = _glob_product_files(search_dir, ".zip")
            zips = [z for z in all_zips if is_rom_zip(z)]
            compact_sub = sub_lower.replace(" ", "")
            rom_flavor = next((r.replace(" ", "") for r in load_rom_flavor_names() if r.replace(" ", "") in compact_sub), "")
            if rom_flavor:
                zips = [z for z in zips if rom_flavor in z.name.lower()] or zips
            if zips:
                branded = [z for z in zips if not any(ota in z.stem.lower() for ota in ("-ota", "_ota"))]
                chosen = branded or zips
                chosen.sort(key=get_build_sort_key, reverse=True)
                candidates.append(chosen[0])

    return candidates


def normalize_recovery_artifact(artifact: Path, remote_subdir: str = "", target_device: str = "") -> Path:
    """Ensure OFRP and TWRP recovery artifacts have an 8-digit timestamp (YYYYMMDD)."""
    if not artifact.is_file() or artifact.suffix.lower() not in {".img", ".zip"}:
        return artifact
    if re.search(r"(20\d{6})", artifact.name) and "TWRP-12.1" not in artifact.name:
        return artifact

    sub_lower = remote_subdir.lower()
    name_lower = artifact.name.lower()
    if any(k in sub_lower or k in name_lower for k in ("orangefox", "ofrp")):
        flavor = "OrangeFox"
    elif "twrp" in sub_lower or "twrp" in name_lower:
        flavor = "TWRP"
    else:
        return artifact

    known_devs, default_recovery = _load_config_devices()
    search_space = f"{remote_subdir} {target_device} {artifact.parent.name} {artifact.name}"
    dev = next((d for d in known_devs if re.search(rf"\b{re.escape(d)}\b", search_space, re.IGNORECASE)), default_recovery)

    try:
        ts = time.strftime("%Y%m%d", time.localtime(artifact.stat().st_mtime))
    except Exception:
        ts = time.strftime("%Y%m%d")

    suffix = artifact.suffix.lower()
    if flavor == "OrangeFox":
        ver_match = re.search(r"(?:OrangeFox|OFRP)[_-]?(R\d+\.\d+)", artifact.name, re.IGNORECASE)
        version = ver_match.group(1).upper() if ver_match else "R12.0"
        target_name = f"OrangeFox-{version}-{ts}-Unofficial-{dev}{suffix}"
    else:
        ver_match = re.search(r"TWRP[_-]?(\d+\.\d+(?:\.\d+)?)", artifact.name, re.IGNORECASE)
        version = ver_match.group(1) if ver_match else ""
        if not version or version == "12.1":
            version = detect_twrp_version()
        target_name = f"TWRP-{version}_{ts}-Unofficial-{dev}{suffix}"

    new_path = artifact.with_name(target_name)
    if new_path == artifact:
        return artifact

    print(f">>> [RECOVERY RENAME] Renaming {artifact.name} -> {target_name} (added timestamp)")
    parent = artifact.parent
    old_stem, old_name = artifact.stem, artifact.name
    companions_to_rename = []
    for cand in parent.iterdir():
        if not cand.is_file() or cand == artifact or cand.suffix.lower() in {".img", ".zip"}:
            continue
        if artifact.suffix.lower() == ".zip" and ".img." in cand.name.lower():
            continue
        if artifact.suffix.lower() == ".img" and ".zip." in cand.name.lower():
            continue
        if cand.name.startswith(old_name):
            companions_to_rename.append((cand, parent / f"{new_path.name}{cand.name[len(old_name):]}"))
        elif cand.stem == old_stem:
            companions_to_rename.append((cand, parent / f"{new_path.stem}{cand.suffix}"))

    try:
        if new_path.exists():
            new_path.unlink()
        artifact.rename(new_path)
        for old_comp, new_comp in companions_to_rename:
            try:
                if new_comp.exists() and new_comp != old_comp:
                    new_comp.unlink()
                old_comp.rename(new_comp)
                print(f">>> [COMPANION RENAME] Renamed {old_comp.name} -> {new_comp.name}")
            except Exception:
                pass
        return new_path
    except Exception as exc:
        print(f">>> [WARN] Could not rename {artifact.name} to {target_name}: {exc}")
        return artifact


def _collect_artifact_and_companions(path: Path, targets: list[Path], is_rec: bool, remote_subdir: str, target_dev: str) -> None:
    if is_rec:
        path = normalize_recovery_artifact(path, remote_subdir=remote_subdir, target_device=target_dev)
    if not path.is_file() or path in targets:
        return
    targets.append(path)
    sha_comp = generate_sha256sum(path)
    if sha_comp and sha_comp.is_file() and sha_comp not in targets:
        targets.append(sha_comp)
    elif not sha_comp:
        md5_comp = generate_md5sum(path)
        if md5_comp and md5_comp.is_file() and md5_comp not in targets:
            targets.append(md5_comp)
    for comp in find_companions(path):
        if comp.is_file() and comp not in targets:
            targets.append(comp)


def resolve_artifacts(raw_inputs: list[str], build_type: str = "rom", remote_subdir: str = "") -> list[Path]:
    """Resolve cooked artifacts and companions from devices, dirs, or file paths."""
    targets: list[Path] = []
    target_dev = raw_inputs[0] if raw_inputs else ""
    is_rec = build_type.lower() == "recovery" or any(
        k in remote_subdir.lower() for k in ("recovery", "orangefox", "ofrp", "twrp")
    )

    for item in raw_inputs:
        if not item:
            continue
        p = resolve_target_path(item)
        if p.is_dir():
            for cand in discover_candidates(p, build_type, remote_subdir=remote_subdir):
                if cand.is_file():
                    _collect_artifact_and_companions(cand, targets, is_rec, remote_subdir, target_dev)
        elif p.is_file() and p.stat().st_size > 0:
            _collect_artifact_and_companions(p, targets, is_rec, remote_subdir, target_dev)

    valid_targets = [
        t for t in targets
        if t.is_file() and t.stat().st_size > 0
    ]

    def _upload_order_key(path: Path) -> int:
        suf = path.suffix.lower()
        if suf in {".sha256sum", ".sha256", ".md5sum", ".md5"}:
            return 1
        if suf in {".json", ".txt"}:
            return 2
        return 0

    return sorted(valid_targets, key=_upload_order_key)

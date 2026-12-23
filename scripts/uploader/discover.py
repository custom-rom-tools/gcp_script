"""Artifact discovery, sorting, companion matching, and recovery normalization."""

from __future__ import annotations

import re
import time
from pathlib import Path

from shared.config import collect_configured_devices, load_config, load_rom_flavor_names
from uploader.metadata import detect_recovery_version, get_workspace_roots


def _load_config_devices() -> tuple[list[str], str]:
    """Load device codes and default recovery device from JSON configs."""
    return collect_configured_devices()


def _kernel_artifact_tokens() -> set[str]:
    tokens = {"kernel", "anykernel"}
    for key, cfg in load_config("kernel").items():
        tokens.update((key.lower(), str(cfg.get("name", "")).lower()))
        tokens.update(str(alias).lower() for alias in cfg.get("aliases", []))
        for version in (cfg.get("versions") or {}).values():
            for flavor_key, flavor in (version.get("flavors") or {}).items():
                tokens.update((flavor_key.lower(), str(flavor.get("name", "")).lower()))
                tokens.update(str(alias).lower() for alias in flavor.get("aliases", []))
                if flavor.get("zip_prefix"):
                    tokens.add(str(flavor["zip_prefix"]).lower())
    return {token for token in tokens if token}


KERNEL_ARTIFACT_TOKENS = _kernel_artifact_tokens()
RECOVERY_CATALOG = load_config("recovery")
LINUX_ARTIFACT_TOKENS = {
    str(token).lower()
    for cfg in load_config("linux").values()
    for token in (cfg.get("archive_prefix"), cfg.get("os_type"))
    if token
}
PORT_ROM_ARTIFACT_TOKENS = {
    str(cfg["archive_prefix"]).lower()
    for cfg in load_config("port_rom").values()
    if cfg.get("archive_prefix")
}


def _recovery_tokens(recovery_key: str) -> set[str]:
    cfg = RECOVERY_CATALOG.get(recovery_key, {})
    return {
        str(token).strip().lower()
        for token in (
            recovery_key,
            cfg.get("name", ""),
            cfg.get("archive_prefix", ""),
            *(alias for alias in (cfg.get("aliases") or []) if len(str(alias)) >= 4),
        )
        if token
    }


def _recovery_key_for(text: str) -> str:
    lowered = text.lower()
    return next(
        (key for key in RECOVERY_CATALOG if any(token in lowered for token in _recovery_tokens(key))),
        "",
    )


RECOVERY_ARTIFACT_TOKENS = {
    token for key in RECOVERY_CATALOG for token in _recovery_tokens(key)
}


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


ROM_EXTRA_ARTIFACT_NAMES = (
    "boot.img",
    "dtbo.img",
    "vendor_boot.img",
    "init_boot.img",
    "recovery.img",
    "vbmeta.img",
    "vbmeta_system.img",
    "vbmeta_vendor.img",
)

KERNEL_EXTRA_ARTIFACT_NAMES = (
    "boot.img",
    "dtbo.img",
)


def find_named_artifacts(search_dir: Path, names: tuple[str, ...] | list[str]) -> list[Path]:
    """Return existing non-empty named files from ``search_dir``, preserving name order."""
    extras: list[Path] = []
    seen: set[str] = set()
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        candidate = search_dir / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                extras.append(candidate)
        except OSError:
            continue
    return extras


def find_rom_extra_artifacts(search_dir: Path) -> list[Path]:
    """Find additional small flashable outputs produced alongside a full ROM zip."""
    return find_named_artifacts(search_dir, ROM_EXTRA_ARTIFACT_NAMES)


def find_kernel_extra_artifacts(search_dir: Path) -> list[Path]:
    """Find separate boot/dtbo images produced alongside a kernel zip."""
    return find_named_artifacts(search_dir, KERNEL_EXTRA_ARTIFACT_NAMES)


def linux_extra_artifact_names(linux_cfg: dict | None = None) -> tuple[str, ...]:
    """Small flashable Linux images that are useful alongside the release archive."""
    names: list[str] = []
    for cfg in ([linux_cfg] if linux_cfg else list(load_config("linux").values())):
        if not isinstance(cfg, dict):
            continue
        names.append(str(cfg.get("boot_image") or ""))
    names.extend(("boot.img", "dtbo.img", "vbmeta.img"))
    return tuple(dict.fromkeys(name for name in names if name))


def find_linux_extra_artifacts(search_dir: Path, linux_cfg: dict | None = None) -> list[Path]:
    """Find separate boot/dtbo/vbmeta images produced alongside a Linux OS archive."""
    return find_named_artifacts(search_dir, linux_extra_artifact_names(linux_cfg))


def find_related_artifacts(artifact: Path) -> list[Path]:
    """Find sibling flashable artifacts sharing the same stem (for example recovery .zip/.img pairs)."""
    if artifact.suffix.lower() not in {".zip", ".img"}:
        return []
    parent = artifact.parent
    stem = artifact.stem.lower()
    related: list[Path] = []
    try:
        entries = sorted(parent.iterdir())
    except OSError:
        return related
    for cand in entries:
        if cand == artifact or not cand.is_file():
            continue
        try:
            if cand.stat().st_size <= 0:
                continue
        except OSError:
            continue
        if cand.suffix.lower() not in {".zip", ".img"}:
            continue
        if cand.stem.lower() != stem:
            continue
        if any(ign in cand.name.lower() for ign in ("target_files", "target-files", "symbols")):
            continue
        if cand not in related:
            related.append(cand)
    return related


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
    if any(ign in name for ign in ("target_files", "target-files", "symbols", *RECOVERY_ARTIFACT_TOKENS)):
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

    b_type = build_type.lower()

    if b_type == "recovery":
            all_zips = _glob_product_files(search_dir, ".zip")
            rec_flavor = _recovery_key_for(sub_lower)
            zips = [
                z for z in all_zips
                if (_recovery_key_for(z.name) or "recovery" in z.name.lower())
                and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
            ]
            if rec_flavor:
                flavor_zips = [z for z in zips if _recovery_key_for(z.name) == rec_flavor]
                zips = flavor_zips or zips
            if zips:
                zips.sort(key=get_build_sort_key, reverse=True)
                candidates.append(zips[0])

            all_imgs = _glob_product_files(search_dir, ".img")
            imgs = [i for i in all_imgs if _recovery_key_for(i.name) or "recovery" in i.name.lower()]
            if rec_flavor:
                flavor_imgs = [i for i in imgs if _recovery_key_for(i.name) == rec_flavor]
                imgs = flavor_imgs or imgs
            if imgs:
                branded = [i for i in imgs if _recovery_key_for(i.name)]
                chosen = branded or imgs
                chosen.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                candidates.append(chosen[0])

    elif b_type == "kernel":
        all_zips = _glob_product_files(search_dir, ".zip")
        kernel_zips = [
            z for z in all_zips
            if not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
        ]
        kernel_branded = [
            z for z in kernel_zips
            if any(k in z.name.lower() for k in KERNEL_ARTIFACT_TOKENS)
        ]
        chosen_kernel_zips = kernel_branded
        if chosen_kernel_zips:
            chosen_kernel_zips.sort(key=get_build_sort_key, reverse=True)
            candidates.append(chosen_kernel_zips[0])
            candidates.extend(find_kernel_extra_artifacts(search_dir))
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

    elif b_type == "linux":
        all_zips = _glob_product_files(search_dir, ".zip")
        linux_zips = [
            z for z in all_zips
            if any(k in z.name.lower() for k in LINUX_ARTIFACT_TOKENS)
            and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
        ]
        if linux_zips:
            linux_zips.sort(key=get_build_sort_key, reverse=True)
            candidates.append(linux_zips[0])
            candidates.extend(find_linux_extra_artifacts(search_dir))
        else:
            image_names = [
                *(f"{cfg['os_type']}-boot.img" for cfg in load_config("linux").values()),
                "boot.img", "dtbo.img",
            ]
            for img_name in image_names:
                img_path = search_dir / img_name
                if img_path.is_file() and img_path.stat().st_size > 0:
                    candidates.append(img_path)

    elif b_type in ("port_rom", "port-rom"):
        all_zips = _glob_product_files(search_dir, ".zip")
        oem_tokens = tuple(PORT_ROM_ARTIFACT_TOKENS)
        oem_zips = [
            z for z in all_zips
            if any(k in z.name.lower() for k in oem_tokens)
            and not any(ign in z.name.lower() for ign in ("target_files", "target-files", "symbols", "ota_update"))
        ]
        chosen_zips = oem_zips or [z for z in all_zips if is_rom_zip(z)]
        if chosen_zips:
            chosen_zips.sort(key=get_build_sort_key, reverse=True)
            candidates.append(chosen_zips[0])
            # Port ROM zips already bundle the required images; upload only the archive.

    else:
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
        # Full ROM builds also emit boot/dtbo/vbmeta/recovery images next to the zip.
        # Include those build-produced additional files; upload ordering keeps the ROM zip first.
        candidates.extend(find_rom_extra_artifacts(search_dir))

    return candidates


def normalize_recovery_artifact(artifact: Path, remote_subdir: str = "", target_device: str = "") -> Path:
    """Normalize recovery artifact names using the configured artifact metadata."""
    if not artifact.is_file() or artifact.suffix.lower() not in {".img", ".zip"}:
        return artifact

    recovery_key = _recovery_key_for(remote_subdir) or _recovery_key_for(artifact.name)
    if not recovery_key:
        return artifact
    rec_cfg = RECOVERY_CATALOG[recovery_key]
    timestamp_match = re.search(r"(20\d{6})", artifact.name)
    version_match = re.search(rec_cfg["artifact_version_regex"], artifact.name, re.IGNORECASE)
    version = version_match.group(0) if version_match else ""
    if version in rec_cfg.get("artifact_version_ignored", []):
        version = ""
    if timestamp_match and version:
        return artifact

    known_devs, default_recovery = _load_config_devices()
    search_space = f"{remote_subdir} {target_device} {artifact.parent.name} {artifact.name}"
    dev = next((d for d in known_devs if re.search(rf"\b{re.escape(d)}\b", search_space, re.IGNORECASE)), default_recovery)

    try:
        ts = time.strftime("%Y%m%d", time.localtime(artifact.stat().st_mtime))
    except Exception:
        ts = time.strftime("%Y%m%d")

    suffix = artifact.suffix.lower()
    version = version or rec_cfg.get("artifact_release") or detect_recovery_version(
        recovery_config=rec_cfg
    )
    target_name = rec_cfg["artifact_name_template"].format(
        prefix=rec_cfg["archive_prefix"],
        version=version,
        timestamp=ts,
        device=dev,
        suffix=suffix,
    )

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


_CHECKSUM_SUFFIXES = {".sha256sum", ".sha256", ".md5sum", ".md5"}
_CHECKSUM_ORDER = {".sha256sum": 0, ".sha256": 1, ".md5sum": 2, ".md5": 3}


def _is_checksum_file(path: Path) -> bool:
    return path.suffix.lower() in _CHECKSUM_SUFFIXES


def _upload_artifact_order_key(path: Path) -> tuple[int, int]:
    """Primary artifact order: ROM/install zip, other zips, images, other extras, json/txt."""
    suf = path.suffix.lower()
    if suf == ".zip":
        stem_lower = path.stem.lower()
        is_main_zip = is_rom_zip(path) and not any(
            ota in stem_lower for ota in ("-ota", "_ota")
        )
        return (0, 0) if is_main_zip else (0, 1)
    if suf == ".img":
        return (1, 0)
    if suf in {".json", ".txt"}:
        return (4, 0)
    return (2, 0)


def _checksum_parent(path: Path, artifacts: list[Path]) -> int | None:
    """Match ``foo.zip.sha256sum`` or ``foo.sha256sum`` back to its artifact index."""
    lowered = path.name.lower()
    for idx, artifact in enumerate(artifacts):
        if lowered.startswith(artifact.name.lower() + "."):
            return idx
    stem_lower = path.stem.lower()
    for idx, artifact in enumerate(artifacts):
        if stem_lower in (artifact.stem.lower(), artifact.name.lower()):
            return idx
    return None


def sort_upload_files(files: list[Path]) -> list[Path]:
    """Order uploads as: artifact, its sha/md5, next artifact, its sha/md5, etc.

    Main ROM/install zip is first, then other zips, images, other extras, and json/txt.
    Checksum files immediately follow the artifact they belong to.
    """
    artifacts = [path for path in files if not _is_checksum_file(path)]
    checksums = [path for path in files if _is_checksum_file(path)]
    artifacts.sort(key=_upload_artifact_order_key)
    checksums.sort(key=lambda path: (_CHECKSUM_ORDER.get(path.suffix.lower(), 9), path.name.lower()))

    attached: list[list[Path]] = [[] for _ in artifacts]
    unmatched_checksums: list[Path] = []
    for checksum in checksums:
        parent_idx = _checksum_parent(checksum, artifacts)
        if parent_idx is None:
            unmatched_checksums.append(checksum)
        else:
            attached[parent_idx].append(checksum)

    ordered: list[Path] = []
    for idx, artifact in enumerate(artifacts):
        ordered.append(artifact)
        ordered.extend(attached[idx])
    ordered.extend(unmatched_checksums)
    return ordered


def _add_valid_target(targets: list[Path], path: Path) -> None:
    if path.is_file() and path.stat().st_size > 0 and path not in targets:
        targets.append(path)


def _collect_artifact_and_companions(path: Path, targets: list[Path], is_rec: bool, remote_subdir: str, target_dev: str) -> None:
    if is_rec:
        path = normalize_recovery_artifact(path, remote_subdir=remote_subdir, target_device=target_dev)
    _add_valid_target(targets, path)
    if not path.is_file():
        return
    # Include same-stem sibling artifacts (e.g. recovery .img next to .zip) so re-uploading
    # either file uploads the complete release bundle with the zip first.
    for sibling in find_related_artifacts(path):
        _add_valid_target(targets, sibling)
    # Only upload checksums/manifests that the build already produced; never create them here.
    for comp in find_companions(path):
        _add_valid_target(targets, comp)


def resolve_artifacts(raw_inputs: list[str], build_type: str = "rom", remote_subdir: str = "") -> list[Path]:
    """Resolve cooked artifacts and companions from devices, dirs, or file paths."""
    targets: list[Path] = []
    target_dev = raw_inputs[0] if raw_inputs else ""
    is_rec = build_type.lower() == "recovery" or bool(_recovery_key_for(remote_subdir))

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
    # A sibling artifact can expose companions that were skipped when the sibling itself was
    # already collected by directory discovery; collect companions for every final artifact too.
    for artifact in list(valid_targets):
        if artifact.suffix.lower() in {".img", ".zip"}:
            for comp in find_companions(artifact):
                _add_valid_target(valid_targets, comp)
    return sort_upload_files(valid_targets)

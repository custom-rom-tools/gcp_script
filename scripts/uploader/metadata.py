"""Checksum generation, TWRP version detection, and GCP metadata persistence."""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.request
from pathlib import Path

from shared.config import get_configured_workspaces as _shared_workspaces

_COMPANION_SUFFIXES = {".sha256sum", ".sha256", ".md5sum", ".md5", ".json", ".txt"}


def get_workspace_roots() -> list[Path]:
    """Return configured work_dir paths plus active mount roots in stable order."""
    paths: list[Path] = []
    seen: set[Path] = set()

    def add(p: Path) -> None:
        if p not in seen:
            seen.add(p)
            paths.append(p)

    for ws in sorted(_shared_workspaces()):
        add(Path(ws))

    for mount_root in (Path("/mnt/kernel"), Path("/mnt/rom"), Path("/mnt/recovery"), Path("/mnt/linux"), Path("/mnt/port_rom")):
        if mount_root.is_dir():
            try:
                for sub in sorted(mount_root.iterdir()):
                    if sub.is_dir() and sub.name not in ("lost+found", "logs"):
                        add(sub)
            except OSError:
                pass
        add(mount_root)

    return paths


def detect_twrp_version(
    work_dir: Path | None = None,
    out_dir: Path | None = None,
) -> str:
    """Detect TWRP version dynamically from recovery source or ramdisk props."""
    search_bases: list[Path] = []
    if work_dir:
        search_bases.append(work_dir)
    search_bases.extend([Path("."), *get_workspace_roots(), Path.home() / "twrp"])

    seen_bases: set[Path] = set()
    for base in search_bases:
        if base in seen_bases:
            continue
        seen_bases.add(base)

        for rel in ("bootable/recovery/variables.h", "bootable/recovery-twrp/variables.h"):
            vh = base / rel
            if not vh.is_file():
                continue
            try:
                for line in vh.read_text(errors="ignore").splitlines():
                    if "TW_MAIN_VERSION_STR" in line and "#define" in line:
                        m = re.search(r'"([^"]+)"', line)
                        if m:
                            vm = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", m.group(1))
                            if vm:
                                return vm.group(1)
            except OSError:
                pass

        prop_candidates: list[Path] = []
        if out_dir and base == work_dir:
            prop_candidates.extend([
                out_dir / "recovery" / "root" / "prop.default",
                out_dir / "recovery" / "root" / "default.prop",
            ])
        prop_candidates.extend(base.glob("out/target/product/*/recovery/root/*prop*"))

        for prop in prop_candidates:
            if not prop.is_file():
                continue
            try:
                for line in prop.read_text(errors="ignore").splitlines():
                    if line.startswith("ro.twrp.version="):
                        vm = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", line.split("=", 1)[1])
                        if vm:
                            return vm.group(1)
            except OSError:
                pass

    return "3.7.1"


def _write_hash_companion(file_path: Path, algorithm: str, suffix: str) -> Path | None:
    sum_file = file_path.with_name(f"{file_path.name}{suffix}")
    if sum_file.exists() and sum_file.stat().st_size > 0:
        return sum_file
    try:
        h = hashlib.new(algorithm)
        with file_path.open("rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        sum_file.write_text(f"{h.hexdigest()}  {file_path.name}\n", encoding="utf-8")
        return sum_file
    except Exception as exc:
        print(f">>> [WARN] Could not generate {suffix.lstrip('.')} for {file_path.name}: {exc}")
        return None


def generate_sha256sum(file_path: Path) -> Path | None:
    """Generate <file_path>.sha256sum companion if not already present."""
    if not file_path.is_file() or file_path.stat().st_size == 0:
        return None
    if file_path.suffix.lower() in _COMPANION_SUFFIXES:
        return None
    return _write_hash_companion(file_path, "sha256", ".sha256sum")


def generate_md5sum(file_path: Path) -> Path | None:
    """Generate <file_path>.md5sum companion only if no sha256sum exists."""
    if not file_path.is_file() or file_path.stat().st_size == 0:
        return None
    if file_path.suffix.lower() in _COMPANION_SUFFIXES:
        return None

    for ext in (".sha256sum", ".sha256"):
        sha_file = file_path.with_name(f"{file_path.name}{ext}")
        if sha_file.exists() and sha_file.stat().st_size > 0:
            return None

    for ext in (".md5sum", ".md5"):
        existing = file_path.with_name(f"{file_path.name}{ext}")
        if existing.exists() and existing.stat().st_size > 0:
            return existing

    return _write_hash_companion(file_path, "md5", ".md5sum")


def _meta_get(path: str) -> str:
    req = urllib.request.Request(
        f"http://metadata.google.internal/computeMetadata/v1/{path}",
        headers={"Metadata-Flavor": "Google"},
    )
    return urllib.request.urlopen(req, timeout=4).read().decode().strip()


def _load_instance_metadata() -> tuple[str, str, str, list[dict]]:
    token = json.loads(_meta_get("instance/service-accounts/default/token"))["access_token"]
    project = _meta_get("project/project-id")
    instance = _meta_get("instance/name")
    zone = _meta_get("instance/zone").split("/")[-1]
    inst_url = f"https://compute.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{instance}"
    req = urllib.request.Request(inst_url, headers={"Authorization": f"Bearer {token}"})
    meta = json.loads(urllib.request.urlopen(req, timeout=6).read().decode()).get("metadata", {})
    return inst_url, token, meta.get("fingerprint", ""), meta.get("items", []) or []


def _save_instance_metadata(inst_url: str, token: str, fingerprint: str, items: list[dict]) -> None:
    body = json.dumps({"fingerprint": fingerprint, "items": items}).encode("utf-8")
    req = urllib.request.Request(
        f"{inst_url}/setMetadata",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=10)


def _update_gcp_metadata_links(lines: list[str]) -> bool:
    """Save upload links to GCP instance metadata so they survive shutdown."""
    if not lines:
        return False
    try:
        inst_url, token, fp, items = _load_instance_metadata()
        existing: list[str] = []
        for it in items:
            if it.get("key") == "upload-links":
                existing = (it.get("value") or "").splitlines()
                break

        combined: list[str] = []
        seen: set[str] = set()
        for line in existing + lines:
            clean = line.strip()
            if clean and clean not in seen:
                seen.add(clean)
                combined.append(clean)

        new_val = "\n".join(combined[-100:]) + ("\n" if combined else "")
        new_items = [it for it in items if it.get("key") != "upload-links"]
        new_items.append({"key": "upload-links", "value": new_val})
        _save_instance_metadata(inst_url, token, fp, new_items)
        print(">>> [GCP] Upload links successfully synchronized to cloud instance metadata.")
        return True
    except Exception:
        return False


def _update_gcp_metadata_build_status(status: str, error: str = "") -> bool:
    """Save build status & root error to GCP instance metadata so they survive shutdowns."""
    if not status:
        return False
    try:
        inst_url, token, fp, items = _load_instance_metadata()
        keys_to_replace = {"last-build-status", "last-build-error", "last-build-timestamp"}
        new_items = [it for it in items if it.get("key") not in keys_to_replace]
        new_items.append({"key": "last-build-status", "value": status.strip()})
        if error:
            new_items.append({"key": "last-build-error", "value": error.strip()})
        new_items.append({"key": "last-build-timestamp", "value": time.strftime("%Y-%m-%d %H:%M:%S %Z")})
        _save_instance_metadata(inst_url, token, fp, new_items)
        return True
    except Exception:
        return False


def record_links(entries: list[tuple[str, str, str]], remote_subdir: str) -> None:
    """Persist upload links on the VM and GCP instance metadata."""
    if not entries:
        return

    seen_urls: set[str] = set()
    deduped: list[tuple[str, str, str]] = []
    for prov, name, url in entries:
        if url not in seen_urls:
            seen_urls.add(url)
            deduped.append((prov, name, url))

    ts = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [f"[{ts}] [{remote_subdir}] [{prov}] {name} -> {url}" for prov, name, url in deduped]

    print("\n=== UPLOAD LINKS SUMMARY ===")
    for line in lines:
        print(f" {line}")
    print("============================")

    vm_log = Path.home() / ".upload_links.log"
    try:
        with vm_log.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print(f">>> Upload links saved to {vm_log}.")
    except Exception as exc:
        print(f">>> [WARN] Failed to write {vm_log}: {exc}")

    for extra_dest in (
        Path("/mnt/rom/.upload_links.log"),
        Path("/mnt/recovery/.upload_links.log"),
        Path("/mnt/kernel/.upload_links.log"),
        Path("/mnt/linux/.upload_links.log"),
        Path("/mnt/port_rom/.upload_links.log"),
        Path("/mnt/port/.upload_links.log"),
        Path("/mnt/port-rom/.upload_links.log"),
        Path("/tmp/.upload_links.log"),
    ):
        try:
            if extra_dest.parent.is_dir():
                with extra_dest.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
        except Exception:
            pass

    _update_gcp_metadata_links(lines)

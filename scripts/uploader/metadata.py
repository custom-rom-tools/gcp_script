"""Checksum generation, recovery version detection, and GCP metadata persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from shared.config import get_build_defaults, get_configured_workspaces as _shared_workspaces, load_config

_COMPANION_SUFFIXES = {".sha256sum", ".sha256", ".md5sum", ".md5", ".json", ".txt"}
_RETRYABLE_METADATA_ERRORS = {408, 412, 429, 500, 502, 503, 504}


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

    mount_roots = (
        Path(get_build_defaults(target)["disk_mount"])
        for target in ("kernel", "rom", "recovery", "linux", "port_rom")
    )
    for mount_root in mount_roots:
        if mount_root.is_dir():
            try:
                for sub in sorted(mount_root.iterdir()):
                    if sub.is_dir() and sub.name not in ("lost+found", "logs"):
                        add(sub)
            except OSError:
                pass
        add(mount_root)

    return paths


def detect_recovery_version(
    work_dir: Path | None = None,
    out_dir: Path | None = None,
    recovery_config: dict | None = None,
) -> str:
    """Detect a configured recovery version from source headers or ramdisk properties."""
    recovery_configs = load_config("recovery")
    configs = [recovery_config] if recovery_config else list(recovery_configs.values())
    detection_configs = [cfg for cfg in configs if cfg.get("version_detection")]
    search_bases: list[Path] = []
    if work_dir:
        search_bases.append(work_dir)
    search_bases.extend([Path("."), *get_workspace_roots()])

    seen_bases: set[Path] = set()
    for base in search_bases:
        if base in seen_bases:
            continue
        seen_bases.add(base)

        for cfg in detection_configs:
            detection = cfg.get("version_detection") or {}
            if not detection:
                continue
            for rel in detection.get("header_paths", []):
                header = base / rel
                if not header.is_file():
                    continue
                try:
                    for line in header.read_text(errors="ignore").splitlines():
                        if detection["macro"] in line and "#define" in line:
                            match = re.search(r'"([^"]+)"', line)
                            if match:
                                version = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", match.group(1))
                                if version:
                                    return version.group(1)
                except OSError:
                    pass

            prop_candidates: list[Path] = []
            if out_dir and base == work_dir:
                prop_candidates.extend(out_dir / rel for rel in detection.get("property_paths", []))
            property_glob = detection.get("property_glob")
            if property_glob:
                prop_candidates.extend(base.glob(property_glob))

            for prop in prop_candidates:
                if not prop.is_file():
                    continue
                try:
                    for line in prop.read_text(errors="ignore").splitlines():
                        if line.startswith(f"{detection['property']}="):
                            version = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", line.split("=", 1)[1])
                            if version:
                                return version.group(1)
                except OSError:
                    pass

    for cfg in detection_configs:
        if cfg.get("artifact_version_fallback"):
            return str(cfg["artifact_version_fallback"])
    return ""


def detect_twrp_version(work_dir: Path | None = None, out_dir: Path | None = None) -> str:
    """Backward-compatible alias for :func:`detect_recovery_version`."""
    return detect_recovery_version(work_dir, out_dir)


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


def _read_instance_metadata(inst_url: str, token: str, *, timeout: float = 6) -> dict:
    req = urllib.request.Request(inst_url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response).get("metadata", {})


def _load_instance_metadata(api_access: tuple[str, str] | None = None) -> tuple[str, str, str, list[dict]]:
    if api_access is None:
        token = json.loads(_meta_get("instance/service-accounts/default/token"))["access_token"]
        project = _meta_get("project/project-id")
        instance = _meta_get("instance/name")
        zone = _meta_get("instance/zone").split("/")[-1]
        inst_url = f"https://compute.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{instance}"
    else:
        inst_url, token = api_access
    meta = _read_instance_metadata(inst_url, token)
    return inst_url, token, meta.get("fingerprint", ""), meta.get("items", []) or []


def _save_instance_metadata(inst_url: str, token: str, fingerprint: str, items: list[dict]) -> None:
    body = json.dumps({"fingerprint": fingerprint, "items": items}).encode("utf-8")
    req = urllib.request.Request(
        f"{inst_url}/setMetadata",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        operation = json.load(response)
    if operation.get("error"):
        code = operation.get("httpErrorStatusCode", 0)
        raise urllib.error.HTTPError(req.full_url, code, "Metadata update failed", None, None)


def _confirm_instance_metadata(
    inst_url: str, token: str, lines: list[str], *, result_json: str | None = None,
) -> None:
    # setMetadata is asynchronous. Read back the values using the same permissions as the initial read.
    deadline = time.monotonic() + 8
    while (remaining := deadline - time.monotonic()) > 0:
        metadata = _read_instance_metadata(inst_url, token, timeout=min(4, remaining))
        values = {item["key"]: item.get("value", "") for item in metadata.get("items") or []}
        if (result_json is None or values.get("last-build-result") == result_json) and set(lines).issubset(
            values.get("upload-links", "").splitlines()
        ):
            return
        time.sleep(0.5)
    raise TimeoutError("Google Cloud did not confirm the upload links")


def _update_gcp_metadata_links(lines: list[str], *, api_access: tuple[str, str] | None = None) -> bool:
    """Save upload links to GCP instance metadata so they survive shutdown."""
    if not lines:
        return False
    for attempt in range(2):
        try:
            inst_url, token, fp, items = _load_instance_metadata(api_access)
            history = next((item["value"] for item in items if item["key"] == "upload-links"), "")
            if not set(lines).issubset(history.splitlines()):
                _save_instance_metadata(inst_url, token, fp, _with_upload_links(items, lines))
                _confirm_instance_metadata(inst_url, token, lines)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code not in _RETRYABLE_METADATA_ERRORS or attempt:
                return False
        except (TimeoutError, urllib.error.URLError):
            if attempt:
                return False
        except Exception:
            return False
    return False


def _with_upload_links(items: list[dict], lines: list[str]) -> list[dict]:
    history = next((it.get("value") or "" for it in items if it.get("key") == "upload-links"), "")
    combined = list(dict.fromkeys(line.strip() for line in history.splitlines() + lines if line.strip()))
    return [
        *(it for it in items if it.get("key") != "upload-links"),
        {"key": "upload-links", "value": "\n".join(combined[-100:]) + "\n"},
    ]


def _update_gcp_metadata_build_status(status: str, error: str = "", *, result: dict | None = None) -> bool:
    """Save build status & root error to GCP instance metadata so they survive shutdowns."""
    if not status:
        return False
    for attempt in range(2):
        try:
            inst_url, token, fp, items = _load_instance_metadata()
            keys_to_replace = {"last-build-status", "last-build-error", "last-build-timestamp"}
            if result is not None:
                keys_to_replace.add("last-build-result")
            new_items = [it for it in items if it.get("key") not in keys_to_replace]
            new_items.append({"key": "last-build-status", "value": status.strip()})
            if error:
                new_items.append({"key": "last-build-error", "value": error.strip()})
            new_items.append({"key": "last-build-timestamp", "value": time.strftime("%Y-%m-%d %I:%M:%S %p %Z")})
            if result is not None:
                result_json = json.dumps(result)
                new_items.append({"key": "last-build-result", "value": result_json})
                if result["links"]:
                    new_items = _with_upload_links(new_items, result["links"])
            _save_instance_metadata(inst_url, token, fp, new_items)
            if result is not None and result["links"]:
                _confirm_instance_metadata(inst_url, token, result["links"], result_json=result_json)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code not in _RETRYABLE_METADATA_ERRORS or attempt:
                return False
        except (TimeoutError, urllib.error.URLError):
            if attempt:
                return False
        except Exception:
            return False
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

    ts = time.strftime("%Y-%m-%d %H:%M:%S %z")
    lines = [f"[{ts}] [{remote_subdir}] [{prov}] {name} -> {url}" for prov, name, url in deduped]

    print("\n=== UPLOAD LINKS SUMMARY ===")
    for line in lines:
        print(f" {line}")
    print("============================")

    build_log = os.environ.get("GCP_BUILD_UPLOAD_LOG")
    if build_log:
        try:
            with Path(build_log).open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as exc:
            print(f">>> [WARN] Could not save links for the current build: {exc}")

    vm_log = Path.home() / ".upload_links.log"
    try:
        with vm_log.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print(f">>> Upload links saved to {vm_log}.")
    except Exception as exc:
        print(f">>> [WARN] Failed to write {vm_log}: {exc}")

    for extra_dest in (
        *(Path(get_build_defaults(target)["disk_mount"]) / ".upload_links.log"
          for target in ("rom", "recovery", "kernel", "linux", "port_rom")),
        Path("/tmp/.upload_links.log"),
    ):
        try:
            if extra_dest.parent.is_dir():
                with extra_dest.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
        except Exception:
            pass

    if _update_gcp_metadata_links(lines):
        print(">>> [GCP] Upload links successfully synchronized to cloud instance metadata.")

#!/usr/bin/env python3
"""
GCP Artifact Uploader CLI (scripts/upload.py)
Uploads cooked ROM/recovery/kernel builds and companions (.sha256sum, .md5sum, .json, .txt)
to SourceForge (when enabled) and Gofile.io (with Filebin fallback).

Usage:
  upload.py <remote_subdir> <device_or_path> [build_type] [extra_files...] [--sf|--no-sf] [--gofile|--no-gofile]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_FARM_ROOT = Path.home() / ".gcp_farm"
for _p in (
    str(_SCRIPT_DIR.parent),
    str(_SCRIPT_DIR),
    str(_FARM_ROOT),
    str(_FARM_ROOT / "scripts"),
    "/tmp",
    "/tmp/scripts",
):
    if _p not in sys.path:
        sys.path.append(_p)

from shared.config import env_truthy, find_repo_root, load_config_tokens, load_env_files  # noqa: E402
from shared.notify import notify_upload_result  # noqa: E402
from uploader.discover import (  # noqa: E402
    find_companions,
    normalize_recovery_artifact,
    resolve_artifacts,
    resolve_target_path,
)
from uploader.metadata import (  # noqa: E402
    _update_gcp_metadata_build_status,
    detect_recovery_version,
    detect_twrp_version,
    generate_md5sum,
    generate_sha256sum,
    record_links,
)
from uploader.providers import get_sf_key, upload_fallback, upload_sf  # noqa: E402

__all__ = [
    "_update_gcp_metadata_build_status",
    "detect_recovery_version",
    "detect_twrp_version",
    "find_companions",
    "generate_md5sum",
    "generate_sha256sum",
    "get_sf_key",
    "normalize_recovery_artifact",
    "record_links",
    "resolve_artifacts",
    "resolve_target_path",
    "upload_fallback",
    "upload_sf",
]


def main() -> None:
    repo_root = find_repo_root()
    load_env_files((Path.home() / ".build_env", repo_root / ".env", Path.cwd() / ".env"))
    args = sys.argv[1:]
    do_sf: bool | None = None
    do_gofile: bool | None = None

    filtered_args: list[str] = []
    for arg in args:
        if arg == "--sf":
            do_sf = True
        elif arg == "--no-sf":
            do_sf = False
        elif arg == "--gofile":
            do_gofile = True
        elif arg == "--no-gofile":
            do_gofile = False
        else:
            filtered_args.append(arg)

    if len(filtered_args) < 2:
        print(
            f"Usage: {sys.argv[0]} <remote_subdir> <device_or_path> "
            "[build_type] [extra_files...] [--sf|--no-sf] [--gofile|--no-gofile]"
        )
        sys.exit(1)

    remote_subdir = filtered_args[0].strip("/")
    target_arg = filtered_args[1]

    explicit_type = ""
    extra_start = 2
    if len(filtered_args) > 2 and filtered_args[2].lower() in ("rom", "recovery", "kernel", "linux", "port_rom", "port-rom"):
        explicit_type = filtered_args[2].lower()
        extra_start = 3

    if explicit_type:
        build_type = "port_rom" if explicit_type == "port-rom" else explicit_type
    else:
        sub_lower = remote_subdir.lower()
        if "recovery" in sub_lower or any(
            k in sub_lower for k in load_config_tokens("recovery") if len(k) >= 4
        ):
            build_type = "recovery"
        elif "kernel" in sub_lower:
            build_type = "kernel"
        elif any(k in sub_lower for k in ("port_rom", "port-rom", "portrom")):
            build_type = "port_rom"
        elif "linux" in sub_lower or any(
            k in sub_lower for k in load_config_tokens("linux") if len(k) >= 4
        ):
            build_type = "linux"
        else:
            build_type = "rom"
    raw_inputs = [target_arg] + filtered_args[extra_start:]

    files = resolve_artifacts(raw_inputs, build_type=build_type, remote_subdir=remote_subdir)
    if not files:
        print(f">>> [ERROR] No valid build artifacts found for target '{target_arg}' (build_type: {build_type}).")
        sys.exit(1)

    print(f"\nArtifacts to upload ({len(files)}):")
    for f in files:
        try:
            print(f" - {f.name} ({f.stat().st_size / (1024 * 1024):.2f} MB)")
        except Exception as exc:
            print(f" - {f.name} (error reading size: {exc})")

    if do_sf is None:
        do_sf = env_truthy("DEFAULT_SF_UPLOAD", False)
    if do_gofile is None:
        do_gofile = env_truthy("DEFAULT_GOFILE_UPLOAD", True)

    uploaded_links: list[tuple[str, str, str]] = []
    if do_sf:
        key_file = get_sf_key()
        if key_file:
            sf_url = upload_sf(files, remote_subdir, key_file)
            if sf_url:
                uploaded_links.append(("SourceForge", remote_subdir, sf_url))
    else:
        print("\n>>> [SOURCEFORGE] Skipped (not enabled for this build).")

    if do_gofile:
        uploaded_links.extend(upload_fallback(files, remote_subdir=remote_subdir))
    else:
        print("\n>>> [GOFILE] Skipped (not enabled for this build).")

    record_links(uploaded_links, remote_subdir)
    if uploaded_links and not env_truthy("GCP_FARM_NOTIFY_HANDLED", False):
        notify_upload_result(remote_subdir, uploaded_links, files)
    if uploaded_links:
        print("\nUpload complete.")
    elif do_sf or do_gofile:
        print("\n>>> [WARN] No upload provider returned a download link.")


if __name__ == "__main__":
    main()

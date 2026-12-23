"""Android ROM target menus, device prompts, CLI args, and runner spec."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
from pathlib import Path

from cli.infra.disk import MOUNT_POINTS, candidate_build_disks, inspect_disks_on_vm, resolve_build_disk
from cli.infra.gcloud import REPO_ROOT
from cli.infra.runner import _snap_has_target_source, check_build_slot, dispatch_build
from cli.infra.ssh import vm_exec
from cli.infra.vm import ensure_running
from cli.ui.prompts import (
    BOLD, CYAN, DEVICE_ACTION_DOWNLOAD, DEVICE_ACTION_REUPLOAD, DIM, GREEN, NC, RED, YELLOW,
    clear_screen, ordered_device_items, pause, print_divider, print_header, print_menu_footer,
    prompt_auto_shutdown, prompt_build_options, prompt_build_variant, prompt_reupload_options,
    read_input, device_label,
)
from shared.config import (
    build_alias_map, env_truthy, get_display_name, kernel_artifact_target, load_config,
    load_rom_options, resolve_entry,
)


CLI_COMMANDS = ("build", "build-rom")

DOWNLOAD_SPECS = {
    "rom": {
        "label": "ROM ZIPs",
        "patterns": ["*.zip", "*sha256*", "*md5*", "*json"],
        "roots": " ".join(
            MOUNT_POINTS[target] for target in ("rom", "recovery", "kernel", "linux", "port_rom")
        ) + " /tmp",
        "path_filter": "-path '*/out/target/product/*'",
        "name_filter": "-not -iname '*target_files*' -not -iname '*symbols*' -not -iname 'ota*'",
    }
}


def load_rom_devices(rom_key: str = "", version: str = "") -> dict:
    data = load_config("rom")
    if rom_key and rom_key in data:
        versions = data[rom_key].get("versions", {})
        if version and str(version) in versions:
            return versions[str(version)].get("devices", {})
        if versions:
            return next(iter(versions.values())).get("devices", {})
    combined: dict = {}
    for rom_cfg in data.values():
        versions = rom_cfg.get("versions", {})
        ver_items = [versions[str(version)]] if version and str(version) in versions else versions.values()
        for ver_cfg in ver_items:
            for dev_code, info in ver_cfg.get("devices", {}).items():
                combined.setdefault(dev_code, info)
    return combined


def prompt_rom_device(
    rom_label: str,
    rom_key: str = "",
    version: str = "",
    *,
    show_kernel_option: bool = False,
    show_reupload_option: bool = False,
    show_download_option: bool = False,
    show_all_option: bool = True,
) -> tuple[str, bool]:
    """Prompt for a target device from rom.json, returning ``(device_or_all, kernel_only)``."""
    entries = ordered_device_items(load_rom_devices(rom_key, version))
    while True:
        clear_screen()
        print_divider()
        print(f"{BOLD}{f'SELECT TARGET DEVICE ({rom_label})'.center(65)}{NC}")
        print_divider()

        index: dict[str, tuple[str, bool]] = {}
        num = 1
        for code, info in entries:
            print(f"   {GREEN}{num}){NC} {device_label(code, info)}")
            index[str(num)] = (code, False)
            num += 1

        all_choice = ""
        if show_all_option:
            all_label = ", ".join(code for code, _ in entries)
            print(f"   {GREEN}{num}){NC} {YELLOW}All Devices sequentially ({all_label}){NC}")
            all_choice = str(num)
            index[all_choice] = ("all", False)
            num += 1

        kernel_choice = ""
        reupload_choice = ""
        if show_kernel_option:
            print()
            print(f"   {GREEN}{num}){NC} {BOLD}Build Kernel Only (bootimage + dtboimage from {rom_label} source){NC}")
            kernel_choice = str(num)
            index[kernel_choice] = ("__kernel__", True)
            num += 1

        if show_reupload_option:
            print()
            print(f"   {GREEN}{num}){NC} {BOLD}Re-upload existing artifact (skip build){NC}")
            reupload_choice = str(num)
            index[reupload_choice] = (DEVICE_ACTION_REUPLOAD, True)
            num += 1

        if show_download_option:
            if not show_reupload_option:
                print()
            print(f"   {GREEN}{num}){NC} {BOLD}Download existing artifact to Mac{NC}")
            index[str(num)] = (DEVICE_ACTION_DOWNLOAD, False)
            num += 1

        print(f"\n   {CYAN}0){NC} Back")
        print(f"   {RED}q){NC} Quit")
        print(f"{CYAN}{'-' * 65}{NC}")

        default_choice = all_choice if show_all_option else "1"
        choice = read_input(f" Select device [0-{num - 1}, q, default: {default_choice}]: ").strip().lower() or default_choice
        if choice == "0":
            return "", False
        if choice not in index:
            print(f"{RED}Invalid device choice.{NC}")
            pause()
            continue

        selected, is_kernel = index[choice]
        if selected == DEVICE_ACTION_REUPLOAD:
            return "", True  # signal re-upload mode
        if selected == DEVICE_ACTION_DOWNLOAD:
            return selected, False
        if is_kernel or (kernel_choice and choice == kernel_choice):
            dev_choice, _ = prompt_rom_device(f"{rom_label} Kernel", rom_key, version, show_kernel_option=False, show_all_option=False)
            if dev_choice:
                return dev_choice, True
            continue
        return selected, False


def parse_rom_selection(user_input: str, available_roms: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Parse ``all`` or comma/space-separated ROM numbers/aliases cleanly."""
    cleaned = user_input.strip().lower()
    if not cleaned:
        return []
    if cleaned in ("all", "a"):
        return list(available_roms)

    alias_map = build_alias_map("rom", {"all": "all"})
    available_dict = dict(available_roms)
    selected: list[tuple[str, str]] = []
    seen_keys: set[str] = set()

    for tok in (t.strip().lower() for t in cleaned.replace(" ", ",").split(",") if t.strip()):
        matched_key = None
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(available_roms):
                matched_key = available_roms[idx - 1][0]
        else:
            canon = alias_map.get(tok)
            if canon and canon in available_dict:
                matched_key = canon
        if matched_key and matched_key not in seen_keys:
            seen_keys.add(matched_key)
            selected.append((matched_key, available_dict[matched_key]))
    return selected


def _run_rom_build(vm: dict, rom_key: str, label: str, version: str) -> None:
    while True:
        device, rom_kernel_only = prompt_rom_device(
            f"{label} A{version}", rom_key, version,
            show_kernel_option=True, show_reupload_option=True, show_download_option=True,
        )
        if device == DEVICE_ACTION_DOWNLOAD:
            _download_existing_artifact(vm, rom_key=rom_key, version=version)
            continue
        if not device:
            # An empty device with kernel-only set signals re-upload mode.
            if rom_kernel_only:
                _reupload_existing_artifact(vm, rom_key=rom_key, version=version)
                continue
            return
        variant = prompt_build_variant(
            default=load_config("rom")[rom_key]["default_variant"]
        )
        if not variant:
            return
        opts = prompt_build_options()
        if opts is None:
            return

        build_label = f"{label} Kernel A{version}" if rom_kernel_only else f"{label} A{version}"
        if rom_kernel_only:
            print(f"\n>>> Starting {build_label} build on VM using {label} ROM source...", flush=True)
        else:
            print(f"\n>>> Starting {build_label} build on VM...", flush=True)

        dispatch_build(
            vm,
            target_type="rom",
            name=rom_key,
            version=version,
            device=device,
            variant=variant,
            sf_upload=opts["sf_upload"],
            gofile_upload=opts["gofile_upload"],
            auto_shutdown=opts["auto_shutdown"],
            format_disk=False,
            rom_kernel_only=rom_kernel_only,
        )
        pause()
        return


def _mount_kind_and_workspace(artifact_path: str) -> tuple[str, str]:
    """Split an artifact path into its mounted build kind and workspace folder name."""
    for kind, mount in MOUNT_POINTS.items():
        prefix = mount.rstrip("/") + "/"
        if artifact_path.startswith(prefix):
            rest = artifact_path[len(prefix):]
            workspace = rest.split("/", 1)[0] if "/" in rest else ""
            return kind, workspace
    return "rom", ""


def _workspace_upload_subdir(workspace: str, version: str = "", name: str = "") -> tuple[str, str]:
    """Find the config and upload subdir for the workspace that produced an artifact.

    A shared disk can be mounted at a different path than the one used for its
    original build (for example the general disk mounted at the configured Port ROM path while
    holding ROM workspaces). Looking up the workspace across every target config is
    therefore more reliable than trusting the mount prefix alone.
    """
    if not workspace:
        return "", ""

    matches: list[tuple[str, str, str]] = []
    for cfg_name in ("kernel", "recovery", "port_rom", "linux", "rom"):
        try:
            data = load_config(cfg_name)
        except Exception:
            continue
        for cfg in data.values():
            if not isinstance(cfg, dict):
                continue
            versions = cfg.get("versions") or {}
            entries = (
                [(str(ver), ver_cfg) for ver, ver_cfg in versions.items() if isinstance(ver_cfg, dict)]
                if versions else [("", cfg)]
            )
            for ver, sub in entries:
                work_dir = cfg.get("work_dir") or sub.get("work_dir", "")
                if Path(str(work_dir)).name != workspace:
                    continue
                subdir = str(sub.get("upload_subdir") or "").strip("/")
                if subdir:
                    matches.append((cfg_name, subdir, ver))

    if not matches:
        return "", ""
    if version:
        exact = [m for m in matches if m[2] == str(version)]
        if exact:
            return exact[0][0], exact[0][1]
    if name:
        # No explicit version: pick the one named in the artifact file name.
        for cfg_name, subdir, ver in matches:
            if ver and re.search(rf"(?<!\d){re.escape(str(ver))}(?!\d)", name):
                return cfg_name, subdir
    return matches[0][0], matches[0][1]


_KIND_LABELS = {
    "rom": "ROM",
    "kernel": "Kernel",
    "recovery": "Recovery",
    "port_rom": "Port ROM",
    "linux": "Linux",
}


def _reupload_remote_subdir(artifact_path: str, device: str, version: str = "") -> str:
    """Infer the original SourceForge/Gofile subdirectory for an existing artifact."""
    device_tag = device.upper()
    kind, workspace = _mount_kind_and_workspace(artifact_path)
    name = Path(artifact_path).name.lower()
    kernel = kernel_artifact_target(name)
    if kernel:
        tag, subdir = kernel
        return f"{tag.upper() if device_tag in ('', 'ALL') else device_tag}/{subdir}"
    cfg_name, subdir = _workspace_upload_subdir(workspace, version, name)

    if subdir:
        base = f"{device_tag}/{subdir}"
        if cfg_name == "rom" and (name in ("boot.img", "dtbo.img") or "kernel" in name):
            return f"{base}/Kernel"
        return base

    label = _KIND_LABELS.get(kind, "ReUpload")
    if kind == "rom" and (name in ("boot.img", "dtbo.img") or "kernel" in name):
        return f"{device_tag}/{label}/Kernel"
    return f"{device_tag}/{label}"


def _artifact_kind(artifact_path: str) -> str:
    """Best-effort target kind for an artifact path (config lookup beats mount prefix)."""
    kind, workspace = _mount_kind_and_workspace(artifact_path)
    cfg_name, _subdir = _workspace_upload_subdir(workspace, name=Path(artifact_path).name.lower())
    return cfg_name or kind


def is_main_upload_zip(artifact_path: str) -> bool:
    """Return True for a flashable/install zip, excluding target-file/OTA/symbol archives."""
    name = Path(artifact_path).name.lower()
    if not name.endswith(".zip"):
        return False
    excluded = ("target_files", "target-files", "symbols", "ota_update", "ota-package", "-ota", "_ota")
    return not any(token in name for token in excluded)


def pick_primary_upload_item(items: list[tuple]) -> tuple:
    """Prefer the main ROM/install zip as the primary upload item, keeping selection order otherwise."""
    return next((item for item in items if is_main_upload_zip(str(item[2]))), items[0])


def _rom_workspace_names(rom_key: str) -> list[str]:
    """Return configured workspace folder names for the selected ROM."""
    if not rom_key:
        return []
    try:
        cfg = load_config("rom").get(rom_key)
    except Exception:
        return []
    if not isinstance(cfg, dict):
        return []
    dirs: list[str] = []
    if cfg.get("work_dir"):
        dirs.append(str(cfg["work_dir"]))
    for sub in (cfg.get("versions") or {}).values():
        if isinstance(sub, dict) and sub.get("work_dir"):
            dirs.append(str(sub["work_dir"]))
    names: list[str] = []
    for work_dir in dirs:
        name = Path(work_dir.rstrip("/")).name
        if name and name not in names:
            names.append(name)
    return names


def _artifact_matches_rom_version(name: str, version: str, rom_key: str) -> bool:
    """Exclude artifacts whose filename names another configured version of this ROM."""
    version = str(version or "").strip()
    if not version:
        return True
    lower = name.lower()
    if re.search(rf"(?<!\d){re.escape(version)}(?!\d)", lower):
        return True
    try:
        versions = (load_config("rom").get(rom_key) or {}).get("versions", {})
    except Exception:
        versions = {}
    return not any(
        str(other) != version
        and re.search(rf"(?<!\d){re.escape(str(other))}(?!\d)", lower)
        for other in versions
    )


def _select_existing_artifact(
    vm: dict,
    *,
    rom_key: str,
    version: str,
    action: str,
) -> tuple[str, tuple[str, int, str, float], list[tuple[str, int, str, float]]] | None:
    """Mount build disks and select an existing device artifact for download or re-upload."""
    action_label = "Re-upload" if action == "reupload" else "Download"
    device, _ = prompt_rom_device(
        action_label, rom_key, str(version or ""),
        show_kernel_option=False, show_reupload_option=False, show_all_option=False,
    )
    if not device:
        return None

    if not check_build_slot(vm):
        pause()
        return None

    mount_point = MOUNT_POINTS["rom"]
    workspace_names = _rom_workspace_names(rom_key)
    cand_info = candidate_build_disks(vm, "rom", include_rom_fallback=True)
    disks = list(cand_info.get("disks") or [])
    modes = cand_info.get("modes") or {}
    if not disks:
        resolved = resolve_build_disk(vm, "rom")
        disks = [resolved["disk"]]
        modes = {resolved["disk"]: resolved["mode"]}

    print(f"\n>>> Checking ROM storage at {mount_point} for {device} ({rom_key} A{version})...", flush=True)

    files: list[tuple[str, int, str, float]] = []  # (name, size_bytes, full_path, mtime)
    matched_source_disk = ""
    checked_disks: list[str] = []
    for disk in disks:
        disk_mode = modes.get(disk, "rom")
        print(f">>> Mounting {disk} at {mount_point} to check source...", flush=True)
        if not ensure_running(vm, disk, mount_point):
            print(f"{YELLOW}>>> Could not mount {disk} at {mount_point}; skipping.{NC}", flush=True)
            continue
        checked_disks.append(disk)

        snaps = inspect_disks_on_vm(vm, [disk])
        snap = snaps[0] if snaps else {}
        if workspace_names:
            source_ok = any(
                _snap_has_target_source(
                    snap,
                    target_type="rom",
                    target_name=rom_key,
                    version=str(version),
                    target_work_folder=workspace,
                    mount_point=mount_point,
                    disk_mode=disk_mode,
                )
                for workspace in workspace_names
            )
        else:
            source_ok = True
        if not source_ok:
            print(f">>> Skipping {disk}: mounted source manifest does not match {rom_key} A{version}.", flush=True)
            continue
        matched_source_disk = matched_source_disk or disk

        patterns: list[str] = []
        for workspace in workspace_names:
            qws = shlex.quote(workspace)
            qmp = shlex.quote(mount_point)
            patterns.extend((
                f"{qmp}/{qws}/out/target/product/{shlex.quote(device)}",
                f"{qmp}/{qws}/out/kernel",
            ))
        if not patterns:
            qmp = shlex.quote(mount_point)
            patterns.extend((
                f"{qmp}/out/target/product/{shlex.quote(device)}",
                f"{qmp}/*/out/target/product/{shlex.quote(device)}",
                f"{qmp}/out/kernel",
                f"{qmp}/*/out/kernel",
            ))
        scan_names = ["*.zip", "*.img"]
        if action == "reupload":
            scan_names.extend(["*.tar", "*.gz", "*.xz", "*.sha256*", "*.md5*", "*.json", "*.txt"])
        name_expr = " -o ".join(f"-name '{pattern}'" for pattern in scan_names)
        list_cmd = (
            "for d in " + " ".join(patterns) + "; do "
            f"if [ -d \"$d\" ]; then "
            f"find \"$d\" -maxdepth 1 -type f \\( {name_expr} \\) "
            f"-printf '%T@\\t%p\\t%s\\n' 2>/dev/null; "
            f"fi; done"
        )
        res = vm_exec(vm, list_cmd, check=False, timeout=30)
        if res.returncode != 0:
            clear_screen()
            print_header(f"{action_label.upper()} EXISTING ARTIFACT", vm["instance"])
            print(f"{RED}>>> Could not scan the VM for build artifacts.{NC}")
            details = (res.stderr or res.stdout or "").strip()
            if details:
                print(f"    {details}")
            pause()
            return None

        disk_files: list[tuple[str, int, str, float]] = []
        seen_paths: set[str] = set()
        for line in (res.stdout or "").strip().splitlines():
            parts = line.split("\t", 2)
            if len(parts) < 3:
                continue
            try:
                mtime = float(parts[0])
                size_bytes = int(parts[2])
            except ValueError:
                continue
            full_path = parts[1]
            artifact_name = Path(full_path).name
            if size_bytes <= 0 or full_path in seen_paths:
                continue
            if not _artifact_matches_rom_version(artifact_name, version, rom_key):
                continue
            seen_paths.add(full_path)
            disk_files.append((artifact_name, size_bytes, full_path, mtime))

        if disk_files:
            files = disk_files
            break

    if not files:
        clear_screen()
        print_header(f"{action_label.upper()} EXISTING ARTIFACT", vm["instance"])
        available_word = "uploadable" if action == "reupload" else "downloadable"
        print(f"\n{RED}>>> No {available_word} artifacts found for {device} on the VM.{NC}")
        if workspace_names:
            print(f"    Searched matching {rom_key} A{version} source at: {mount_point}/{'/'.join(workspace_names)}/out/target/product/{device}/")
            print(f"    Mounted disks checked: {', '.join(checked_disks) if checked_disks else 'none'}")
            if checked_disks and not matched_source_disk:
                print(f"    None of the disks had a matching {rom_key} A{version} source manifest.")
        else:
            print(f"    Searched: {mount_point}/out/target/product/{device}/, {mount_point}/*/out/target/product/{device}/")
            print(f"              {mount_point}/out/kernel/ and {mount_point}/*/out/kernel/")
        print("    Tip: run a build for this device first, or check Disk Manager if a disk failed to mount.", flush=True)
        pause()
        return None

    if action == "reupload":
        files.sort(key=lambda item: (not is_main_upload_zip(item[2]), -item[3]))
    else:
        files.sort(key=lambda item: item[3], reverse=True)
    clear_screen()
    print_header(f"{action_label.upper()} EXISTING ARTIFACT", vm["instance"])
    print(f" Select an existing artifact for {device}:\n")

    print(f"\n{BOLD}Found artifacts for {device}:{NC}")
    for i, (name, size, full_path, _mtime) in enumerate(files, 1):
        print(f"   {GREEN}{i}){NC} {name} ({size / (1024 * 1024):.2f} MB) [{_artifact_kind(full_path)}]")
    print_menu_footer()

    if action == "reupload":
        print(f"{DIM}Tip: select multiple files with commas (e.g. 1,2). The ROM zip is always uploaded first.{NC}")
        prompt_text = f"\n Select file(s) to {action_label.lower()} [0-{len(files)}, e.g. 1 or 1,2, default: 0]: "
    else:
        prompt_text = f"\n Select file to {action_label.lower()} [0-{len(files)}, default: 0]: "
    choice = read_input(prompt_text).strip() or "0"
    if choice == "0":
        return None
    if action == "reupload":
        selected_indices: list[int] = []
        for token in re.split(r"[\s,]+", choice):
            if not token:
                continue
            try:
                idx = int(token) - 1
            except ValueError:
                idx = -1
            if idx < 0 or idx >= len(files):
                print(f"{RED}Invalid choice.{NC}")
                pause()
                return None
            if idx not in selected_indices:
                selected_indices.append(idx)
        if not selected_indices:
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return None
        selected_files = [files[idx] for idx in selected_indices]
        primary = pick_primary_upload_item(selected_files)
        extras = [item for item in selected_files if item is not primary]
        return device, primary, extras

    try:
        idx = int(choice) - 1
        if idx < 0 or idx >= len(files):
            print(f"{RED}Invalid choice.{NC}")
            pause()
            return None
    except ValueError:
        print(f"{RED}Invalid choice.{NC}")
        pause()
        return None

    return device, files[idx], []


def _download_existing_artifact(vm: dict, rom_key: str = "", version: str = "") -> str | None:
    from cli.infra.download import pull_one_artifact
    from cli.ui.ops_menu import run_download_with_lifecycle

    selected = _select_existing_artifact(
        vm, rom_key=rom_key, version=str(version or ""), action="download",
    )
    if not selected:
        return "back"
    _, (artifact_name, artifact_size, selected_path, _), _extra_files = selected
    print(f"\n Artifact : {artifact_name} ({artifact_size / (1024 * 1024):.2f} MB)")
    auto_shutdown = prompt_auto_shutdown("download ends")
    if auto_shutdown is None:
        return "back"
    downloaded = run_download_with_lifecycle(
        vm,
        lambda: pull_one_artifact(
            vm, selected_path, REPO_ROOT / "downloads" / "artifacts", label="Artifact",
        ),
        auto_shutdown=auto_shutdown,
    )
    pause()
    return None if downloaded else "back"


def _reupload_existing_artifact(vm: dict, rom_key: str = "", version: str = "") -> str | None:
    """Select an existing artifact and re-upload it without building."""
    selected = _select_existing_artifact(
        vm, rom_key=rom_key, version=str(version or ""), action="reupload",
    )
    if not selected:
        return "back"
    device, (artifact_name, artifact_size, selected_path, _), extra_files = selected
    remote_subdir = _reupload_remote_subdir(selected_path, device, str(version or ""))
    clear_screen()
    print_header("RE-UPLOAD DESTINATION & PROVIDERS", vm["instance"])
    print(f" Artifact    : {artifact_name}")
    if extra_files:
        print(f" Additional  : {', '.join(item[0] for item in extra_files)}")
    print(f" Device      : {device}")
    print(f" Destination : {remote_subdir}\n")
    dest_input = read_input(f" Destination folder [default: {remote_subdir}]: ").strip()
    if dest_input:
        remote_subdir = dest_input.strip("/")

    opts = prompt_reupload_options(f"{artifact_name} ({artifact_size / (1024 * 1024):.2f} MB)")
    if not opts:
        pause()
        return "back"

    # Dispatch re-upload to VM (no build, source disk is resolved from the path)
    print(f"\n>>> Starting re-upload of {artifact_name} on the VM...", flush=True)
    default_variant = load_config("rom").get(rom_key, {}).get("default_variant", "userdebug")
    ok = dispatch_build(
        vm,
        target_type="rom",
        name=rom_key,
        version=str(version or ""),
        device=device,
        variant=default_variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
        rom_kernel_only=False,
        reupload_path=selected_path,
        reupload_remote_subdir=remote_subdir,
        reupload_extra_paths=[item[2] for item in extra_files],
    )
    pause()
    return None if ok else "back"



def _run_batch_rom_build(vm: dict, version: str, available_roms: list[tuple[str, str]]) -> None:
    clear_screen()
    print_header(f"CUSTOM / BATCH BUILD - ANDROID {version}")
    print(f" Select which ROMs to build sequentially (e.g. {YELLOW}all{NC}, {YELLOW}1,3{NC}, or names):\n")
    for idx, (_key, name) in enumerate(available_roms, 1):
        print(f"   {GREEN}{idx}){NC} {name}")
    print(f"\n   {CYAN}all){NC} Build ALL {len(available_roms)} ROMs sequentially")
    print(f"   {CYAN}0){NC}   Back\n   {RED}q){NC}   Quit")
    print_divider()

    sel = read_input(" Enter ROMs to batch-build (or 0 to go back): ").strip()
    if sel == "0":
        return
    chosen = parse_rom_selection(sel, available_roms)
    if not chosen:
        print(f"\n{RED}>>> No valid ROMs selected.{NC}")
        pause()
        return

    rom_names_csv = ",".join(k for k, _ in chosen)
    display_names = " -> ".join(n for _, n in chosen)
    if len(chosen) == len(available_roms):
        rom_names_csv = "all"

    print(f"\n {GREEN}Batch Queue:{NC} {BOLD}{display_names}{NC} (Android {version})")
    print(f" {CYAN}Note:{NC} Each successful ROM cleans its workspace before the next starts.\n       Failure stops immediately and archives logs.\n")

    while True:
        device, reupload_selected = prompt_rom_device(
            f"Batch ({len(chosen)} ROMs) A{version}",
            version=version,
            show_reupload_option=True,
            show_download_option=True,
        )
        if device == DEVICE_ACTION_DOWNLOAD:
            _download_existing_artifact(vm, version=version)
            continue
        if not device and reupload_selected:
            _reupload_existing_artifact(vm, rom_key=chosen[0][0], version=version)
            continue
        if not device:
            return
        break
    variant = prompt_build_variant(
        default=load_config("rom")[chosen[0][0]]["default_variant"]
    )
    if not variant:
        return
    opts = prompt_build_options(default_shutdown=True)
    if opts is None:
        return

    print(f"\n>>> Starting Sequential Multi-ROM Batch Pipeline ({display_names})...", flush=True)
    dispatch_build(
        vm,
        target_type="rom",
        name=rom_names_csv,
        version=version,
        device=device,
        variant=variant,
        sf_upload=opts["sf_upload"],
        gofile_upload=opts["gofile_upload"],
        auto_shutdown=opts["auto_shutdown"],
        format_disk=False,
    )
    pause()


def submenu_android_builds(vm: dict, version: str = "") -> None:
    """Display ROM options for the chosen Android version."""
    if not version:
        version = next(
            (str(ver) for _, _, cfg in load_rom_options() for ver in cfg.get("versions", {})),
            "",
        )
    if not version:
        raise ValueError("No Android ROM versions are configured.")
    while True:
        rom_entries = [
            (key, name, cfg)
            for key, name, cfg in load_rom_options()
            if version in cfg.get("versions", {})
        ]
        available_roms = [(key, name) for key, name, _ in rom_entries]
        clear_screen()
        print_header(f"ANDROID {version} BUILDS MENU")
        print(" Choose a ROM to build on the VM:\n")
        for idx, (_key, name, _cfg) in enumerate(rom_entries, 1):
            print(f"   {GREEN}{idx}){NC} {name}")
        batch_num = len(rom_entries) + 1
        print()
        print(f"   {GREEN}{batch_num}){NC} {YELLOW}Custom / All ROMs Batch (Auto-Clean, Multi-ROM){NC}")
        print(f"\n   {CYAN}0){NC} Back\n   {RED}q){NC} Quit")
        print_divider()

        choice = read_input(f" Select build [0-{batch_num}, q, default: 1]: ").strip().lower() or "1"
        if choice == "0":
            return
        if choice == str(batch_num):
            _run_batch_rom_build(vm, version, available_roms)
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(rom_entries):
            key, name, _ = rom_entries[int(choice) - 1]
            _run_rom_build(vm, key, name, version)
        else:
            print(f"{RED}Invalid choice.{NC}")
            pause()


def runner_spec(
    vm: dict,
    *,
    name: str,
    version: str,
    device: str,
    variant: str,
    rom_kernel_only: bool = False,
    **_extra,
) -> dict:
    resolved = resolve_build_disk(vm, version)
    if name.lower() == "all" or "," in name:
        rom_display = "All ROMs" if name.lower() == "all" else "Multi-ROM Batch"
        target_label, build_label = f"{rom_display} A{version}", f"BATCH A{version}"
        win_label, detail_label = f"batch_roms_a{version}".lower(), f"{rom_display} • {device.strip().upper()}"
    else:
        rom_display = get_display_name("rom", name.strip(), default=name.strip().upper())
        if rom_kernel_only:
            target_label, build_label = f"{rom_display} Kernel A{version}", f"ROM KERNEL A{version}"
            win_label, detail_label = f"{name}_kernel_{device}".lower(), f"{rom_display} Kernel • {device.strip().upper()}"
        else:
            target_label, build_label = f"{rom_display} ROM A{version}", f"ROM A{version}"
            win_label, detail_label = f"{name}_{device}".lower(), f"{rom_display} • {device.strip().upper()}"
    args = ["--rom", name, "--ver", str(version), "--dev", device, "--variant", variant]
    if rom_kernel_only:
        args.append("--kernel-only")
    return {
        "resolved": resolved,
        "branch": "rom",
        "target_label": target_label,
        "build_label": build_label,
        "win_label": win_label,
        "detail_label": detail_label,
        "target_id": f"rom:{name.lower()}:{version}",
        "args": args,
    }


def run_cli(vm: dict, add_upload_args, dispatch_options) -> None:
    rom_data = load_config("rom")
    default_rom = next(iter(rom_data), "")
    def_versions = list(rom_data.get(default_rom, {}).get("versions", {}).keys())
    default_ver = def_versions[0] if def_versions else ""

    parser = argparse.ArgumentParser(prog="./gcp_menu.sh build")
    parser.add_argument("--rom", default=default_rom, help="ROM key, comma-separated list, or all")
    parser.add_argument("--ver", "--version", default=default_ver, help="Android version")
    parser.add_argument("--dev", "--device", default="all", help="Device code or all")
    parser.add_argument("--type", "--variant", default="", help="Variant: userdebug, user, eng")
    parser.add_argument("--kernel-only", action="store_true", help="Build only bootimage+dtboimage from ROM source")
    add_upload_args(parser)
    args = parser.parse_args(sys.argv[2:])

    rom_key = str(args.rom).lower()
    if rom_key != "all" and "," not in rom_key:
        try:
            rom_key = resolve_entry(rom_data, rom_key, "ROM")
        except KeyError:
            sys.exit(f"Unknown ROM '{args.rom}'. Choose from: {', '.join(rom_data)}")

    rom_cfg = rom_data.get(rom_key, {})
    if rom_cfg:
        versions = rom_cfg.get("versions", {})
        if str(args.ver) not in versions:
            sys.exit(f"Unknown version '{args.ver}' for {rom_key}. Choose from: {', '.join(versions)}")
    variant_cfg = rom_cfg or next(iter(rom_data.values()), {})
    if not variant_cfg:
        sys.exit("No ROM configurations found.")
    variant = args.type or os.environ.get("BUILD_VARIANT", "").strip().lower() or variant_cfg["default_variant"]

    dispatch_build(
        vm=vm, target_type="rom", name=rom_key, version=str(args.ver),
        device=args.dev, variant=variant, rom_kernel_only=bool(args.kernel_only),
        **dispatch_options(args),
    )

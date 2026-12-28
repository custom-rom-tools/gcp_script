"""GCP Disk Backend Service (pure infra: discovery, creation, attach/detach, mount, format)."""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from typing import Callable

from cli.infra.gcloud import REPO_ROOT, invalidate_vm_cache, load_local_env, run_gcloud
from cli.infra.ssh import is_vm_running, vm_exec, vm_exec_stream
from cli.infra.vm import ensure_vm_online, get_vm_info, start_vm_with_failover
from shared.config import get_build_defaults, load_config, load_config_tokens

BOOT_DISK_MARKERS = ("gcp-boot-disk", "gcp-boot-ccache-disk")

BUILD_STORAGE = {
    category: get_build_defaults(category)
    for category in ("rom", "kernel", "recovery", "linux", "port_rom")
}
MOUNT_POINTS = {
    category: defaults["disk_mount"]
    for category, defaults in BUILD_STORAGE.items()
}

_DISKS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_MOUNT_CACHE: dict[str, tuple[float, dict]] = {}


def load_disk_presets() -> dict:
    """Combine VM disk metadata with build-catalog names and mount defaults."""
    load_local_env()
    disks = load_config("vm_preset")["disks"]
    key_map = (
        ("general", "general", "linux"),
        ("rom", "rom", "rom"),
        ("recovery", "recovery", "recovery"),
        ("kernel", "kernel", "kernel"),
        ("linux", "linux", "linux"),
        ("port_rom", "port_rom", "port_rom"),
    )
    presets = {}
    for preset_key, json_key, target in key_map:
        cfg = disks[json_key]
        presets[preset_key] = {
            "name": BUILD_STORAGE[target]["disk_name"],
            "size_gb": int(cfg["size_gb"]),
            "type": cfg["type"],
            "device_name": cfg["device_name"],
            "default_mount": MOUNT_POINTS["rom"] if preset_key == "general" else MOUNT_POINTS[target],
            "role": cfg.get("role", ""),
            "is_general": preset_key == "general",
        }
    return presets


DISK_PRESETS = load_disk_presets()
GENERAL_DISK = BUILD_STORAGE["linux"]["disk_name"]
GENERAL_DEV_NAME = DISK_PRESETS["general"]["device_name"]
KERNEL_CONFIG_TOKENS = set(load_config_tokens("kernel"))
RECOVERY_CONFIG_TOKENS = set(load_config_tokens("recovery"))
LINUX_CONFIG_TOKENS = set(load_config_tokens("linux"))
ROM_DISK_ALIASES = {"rom", "aosp"}
for _rom_cfg in load_config("rom").values():
    for _version in (_rom_cfg.get("versions") or {}):
        ROM_DISK_ALIASES.update((str(_version).lower(), f"a{_version}".lower(), f"aosp-{_version}".lower()))


def normalize_disk_name(target_disk: str, vm: dict | None = None) -> str:
    target = (target_disk or "").strip()
    lower = target.lower()
    if lower in ROM_DISK_ALIASES:
        return DISK_PRESETS["rom"]["name"]
    if lower in ({"recovery", "rec"} | RECOVERY_CONFIG_TOKENS):
        return DISK_PRESETS["recovery"]["name"]
    if lower in ({"kernel", "kern"} | KERNEL_CONFIG_TOKENS):
        return DISK_PRESETS["kernel"]["name"]
    if lower in ({"linux"} | LINUX_CONFIG_TOKENS):
        return DISK_PRESETS["linux"]["name"]
    if lower in ({"port_rom", "port-rom"} | set(load_config_tokens("port_rom"))):
        return DISK_PRESETS["port_rom"]["name"]
    if lower in {"general", "shared", "gcp-general"}:
        return (vm or {}).get("general_disk") or GENERAL_DISK
    return target


def get_disk_meta(target_disk: str, vm: dict | None = None) -> dict:
    disk_name = normalize_disk_name(target_disk, vm)
    general_name = (vm or {}).get("general_disk") or GENERAL_DISK
    lower = disk_name.lower()
    tokens = {tok for tok in re.split(r"[-_\s]+", lower) if tok}

    def _from_preset(preset_key: str, role: str, *, is_general: bool = False) -> dict:
        p = DISK_PRESETS[preset_key]
        return {
            "name": disk_name,
            "device_name": p["device_name"],
            "default_mount": p["default_mount"],
            "size_gb": p["size_gb"],
            "disk_type": p["type"],
            "description": p.get("role", ""),
            "is_general": is_general,
            "role": role,
        }

    kern_preset = DISK_PRESETS["kernel"]
    if lower == kern_preset["name"].lower() or "kernel" in lower or lower in ({"kern"} | KERNEL_CONFIG_TOKENS):
        return _from_preset("kernel", "kernel")

    rec_preset = DISK_PRESETS["recovery"]
    if lower == rec_preset["name"].lower() or "recovery" in lower or lower in ({"rec"} | RECOVERY_CONFIG_TOKENS):
        return _from_preset("recovery", "recovery")

    rom_preset = DISK_PRESETS["rom"]
    if lower == rom_preset["name"].lower() or lower == "rom":
        return _from_preset("rom", "rom")

    linux_preset = DISK_PRESETS["linux"]
    if lower == linux_preset["name"].lower() or "linux" in tokens or lower in LINUX_CONFIG_TOKENS:
        return _from_preset("linux", "linux")

    port_preset = DISK_PRESETS["port_rom"]
    if (
        lower == port_preset["name"].lower()
        or "port-rom" in lower
        or "port_rom" in lower
        or lower in set(load_config_tokens("port_rom"))
    ):
        return _from_preset("port_rom", "port_rom")

    gen_preset = DISK_PRESETS["general"]
    if lower in {gen_preset["name"].lower(), general_name.lower(), "general", "shared"} or "rom" in tokens:
        return _from_preset("general", "rom", is_general=True)

    device_name = re.sub(r"[^a-z0-9-]+", "-", disk_name.lower()).strip("-") or disk_name
    return {
        "name": disk_name, "device_name": device_name, "default_mount": "",
        "size_gb": DISK_PRESETS["kernel"]["size_gb"], "disk_type": DISK_PRESETS["general"]["type"],
        "description": f"Custom secondary storage disk {disk_name}",
        "is_general": False, "role": "custom",
    }


def get_disk_role_label(target_disk: str, vm: dict | None = None) -> str:
    meta = get_disk_meta(target_disk, vm)
    role, mp = meta.get("role"), meta.get("default_mount")
    if role == "kernel" or mp == MOUNT_POINTS["kernel"]:
        return f"Kernel Storage -> {MOUNT_POINTS['kernel']}"
    if role == "recovery" or mp == MOUNT_POINTS["recovery"]:
        return f"Recovery Storage -> {MOUNT_POINTS['recovery']}"
    if role == "linux" or mp == MOUNT_POINTS["linux"]:
        return f"Linux OS Storage -> {MOUNT_POINTS['linux']}"
    if role == "port_rom" or mp == MOUNT_POINTS["port_rom"]:
        return f"Port ROM Storage -> {MOUNT_POINTS['port_rom']}"
    if role == "rom" or mp == MOUNT_POINTS["rom"]:
        return f"ROM & Shared Storage -> {MOUNT_POINTS['rom']}"
    return "Custom Secondary Disk"


def invalidate_disk_cache(vm: dict | None = None) -> None:
    _DISKS_CACHE.clear()
    _MOUNT_CACHE.clear()


def _project_arg(vm: dict) -> list[str]:
    return [f"--project={vm['project']}"] if vm.get("project") else []


def list_disks(vm: dict, refresh: bool = False) -> list[dict]:
    zone = vm.get("zone", "")
    key = f"{vm.get('project', '')}:{zone}"
    now = time.time()
    if not refresh and key in _DISKS_CACHE:
        ts, cached = _DISKS_CACHE[key]
        if now - ts < 60.0:
            return cached
    args = ["compute", "disks", "list", f"--zones={zone}", "--format=json", *_project_arg(vm)]
    try:
        res = run_gcloud(args, check=False, timeout=60)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            _DISKS_CACHE[key] = (now, data)
            return data
    except Exception:
        pass
    return _DISKS_CACHE[key][1] if key in _DISKS_CACHE else []


def disk_exists(vm: dict, disk_name: str) -> bool:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + _project_arg(vm)
    try:
        return run_gcloud(args, check=False, timeout=30).returncode == 0
    except Exception:
        return False


def get_disk_size(vm: dict, disk_name: str) -> int | None:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + ["--format=value(sizeGb)", *_project_arg(vm)]
    try:
        val = (run_gcloud(args, check=False, timeout=30).stdout or "").strip()
        return int(float(val)) if val else None
    except Exception:
        return None


def get_disk_users(vm: dict, disk_name: str) -> list[str]:
    zone = vm.get("zone", "")
    args = ["compute", "disks", "describe", disk_name] + ([f"--zone={zone}"] if zone else []) + ["--format=value(users[].basename().list())", *_project_arg(vm)]
    try:
        res = run_gcloud(args, check=False, timeout=30)
        return [u.strip() for u in (res.stdout or "").split(",") if u.strip()]
    except Exception:
        return []


def get_attached_disks(vm: dict) -> list[dict]:
    info = get_vm_info(vm)
    if not info:
        return []
    return [
        {"name": d["source"].rstrip("/").split("/")[-1], "device_name": d.get("deviceName", ""), "boot": bool(d.get("boot", False))}
        for d in (info.get("disks") or [])
        if d.get("source")
    ]


def get_attached_device_name(vm: dict, target_disk: str, fallback_dev: str = "") -> str:
    for disk in get_attached_disks(vm):
        if disk["name"] == target_disk and disk.get("device_name"):
            return disk["device_name"]
    return fallback_dev or get_disk_meta(target_disk, vm)["device_name"]


def _boot_disk_names(vm: dict) -> set[str]:
    names = {n for n in (vm.get("instance", ""), *BOOT_DISK_MARKERS) if n}
    for d in get_attached_disks(vm):
        if d.get("boot") and d.get("name"):
            names.add(d["name"])
    return names


def secondary_disks(vm: dict) -> list[dict]:
    boot = _boot_disk_names(vm)
    return [d for d in get_attached_disks(vm) if d["name"] not in boot]


def non_boot_disk_names(vm: dict) -> list[str]:
    boot = _boot_disk_names(vm)
    return [d["name"] for d in list_disks(vm) if d.get("name") and d["name"] not in boot]


def _target_storage_spec(vm: dict, target_category: str) -> tuple[str, str, str, str | None]:
    """Return ``(specific_disk, mount_point, primary_mode, shared_mode)`` for a build category."""
    from shared.config import load_port_rom_names

    cat = (target_category or "").lower()
    rom_disk = BUILD_STORAGE["rom"]["disk_name"]
    general = vm.get("general_disk") or GENERAL_DISK

    category_map = (
        (("kernel", "kern", "standalone-kernel", *KERNEL_CONFIG_TOKENS), BUILD_STORAGE["kernel"]["disk_name"], MOUNT_POINTS["kernel"], "specific", "shared-kernel"),
        (("recovery", "rec", *RECOVERY_CONFIG_TOKENS), BUILD_STORAGE["recovery"]["disk_name"], MOUNT_POINTS["recovery"], "specific", "shared-recovery"),
        (("port_rom", "port-rom", *load_config_tokens("port_rom")), BUILD_STORAGE["port_rom"]["disk_name"], MOUNT_POINTS["port_rom"], "specific", "shared-port-rom"),
        (("linux", *LINUX_CONFIG_TOKENS), BUILD_STORAGE["linux"]["disk_name"], MOUNT_POINTS["linux"], "specific", "shared-linux"),
    )
    for keys, preset_disk, mp, primary_mode, fallback_mode in category_map:
        if cat in keys:
            return preset_disk, mp, primary_mode, fallback_mode
    return rom_disk, MOUNT_POINTS["rom"], "rom", None


def candidate_build_disks(vm: dict, target_category: str, *, include_rom_fallback: bool = False) -> dict:
    """Return existing GCP candidate disks, preferred order, and mode map for a build category."""
    specific, mount_point, mode, shared_mode = _target_storage_spec(vm, target_category)
    rom_disk = BUILD_STORAGE["rom"]["disk_name"]
    general = vm.get("general_disk") or GENERAL_DISK

    raw_order = [specific, general]
    if include_rom_fallback:
        raw_order.append(rom_disk)

    ordered: list[str] = []
    for name in raw_order:
        if name and name not in ordered:
            ordered.append(name)

    existing_info = {d.get("name"): d for d in list_disks(vm, refresh=True) if d.get("name")}
    existing_candidates = [name for name in ordered if name in existing_info]

    modes: dict[str, str] = {}
    for name in ordered:
        if name == specific:
            modes[name] = mode
        elif name == general:
            modes[name] = "general"
        elif shared_mode:
            modes[name] = shared_mode
        else:
            modes[name] = "rom"

    return {
        "mount_point": mount_point,
        "primary": existing_candidates[0] if existing_candidates else (specific or general),
        "disks": existing_candidates,
        "modes": modes,
        "sizes_gb": {n: int(existing_info[n].get("sizeGb") or 0) for n in existing_candidates},
    }


def resolve_build_disk(vm: dict, target_category: str) -> dict:
    """Resolve which of the 4 configured disks a target build should use."""
    specific, mount_point, mode, shared_mode = _target_storage_spec(vm, target_category)
    rom_disk = BUILD_STORAGE["rom"]["disk_name"]
    general = vm.get("general_disk") or GENERAL_DISK

    existing = {d.get("name") for d in list_disks(vm)}
    if specific and specific in existing:
        return {"disk": specific, "mount_point": mount_point, "mode": mode}
    if general in existing:
        return {"disk": general, "mount_point": mount_point, "mode": "general"}
    if rom_disk in existing:
        return {"disk": rom_disk, "mount_point": mount_point, "mode": "rom"}

    if shared_mode:
        attached = [d["name"] for d in secondary_disks(vm)]
        for r_name in (general, rom_disk):
            if r_name in attached:
                return {"disk": r_name, "mount_point": mount_point, "mode": shared_mode}

    return {"disk": general, "mount_point": mount_point, "mode": "general"}


def inspect_disks_on_vm(vm: dict, disk_names: list[str], *, check_rel_path: str = "") -> list[dict]:
    """Attach (without wiping) and inspect contents/usage of existing GCP disks on a running VM."""
    specs = []
    for disk_name in disk_names:
        norm = normalize_disk_name(disk_name, vm)
        if not ensure_disk_attached(vm, norm):
            continue
        meta = get_disk_meta(norm, vm)
        actual_dev = get_attached_device_name(vm, norm, meta["device_name"])
        specs.append({
            "disk": norm,
            "candidates": [
                f"/dev/disk/by-id/google-{actual_dev}",
                f"/dev/disk/by-id/google-{meta['device_name']}",
                f"/dev/disk/by-id/google-{norm}",
            ],
        })
    if not specs:
        return []

    import base64 as _b64

    py_probe = f"""
import json, os, re, shutil, subprocess, tempfile

SPECS = {json.dumps(specs)}
REL_PATH = {json.dumps(check_rel_path.lstrip("/"))}
IGNORED = {{'lost+found', '.gcp_build_target', 'swapfile', 'build.log', 'build.log.prev', 'build.log.failed', 'build.status', '.last_mount', '.upload_links.log'}}

def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False)

def _norm_branch(val):
    s = (val or '').strip()
    for pfx in ('refs/heads/', 'refs/tags/'):
        if s.startswith(pfx):
            s = s[len(pfx):]
    return s

def _read_git_cfg(path):
    data = {{}}
    cur = ''
    try:
        with open(path, encoding='utf-8', errors='ignore') as fh:
            for raw in fh:
                ln = raw.strip()
                if not ln or ln.startswith(('#', ';')):
                    continue
                if ln.startswith('[') and ln.endswith(']'):
                    cur = ln[1:-1].strip()
                    data.setdefault(cur, {{}})
                elif '=' in ln and cur:
                    k, v = ln.split('=', 1)
                    data[cur][k.strip().lower()] = v.strip()
    except Exception:
        pass
    return data

def _probe_repo_meta(base_dir):
    meta = {{
        'manifest_url': '',
        'manifest_branch': '',
        'synced_branch': '',
        'android_ver': '',
        'src_url': '',
        'src_branch': '',
    }}
    mcfg = os.path.join(base_dir, '.repo', 'manifests.git', 'config')
    if os.path.isfile(mcfg):
        cfg = _read_git_cfg(mcfg)
        meta['manifest_url'] = (cfg.get('remote "origin"') or {{}}).get('url', '')
        meta['manifest_branch'] = _norm_branch((cfg.get('branch "default"') or {{}}).get('merge', ''))
        meta['synced_branch'] = _norm_branch((cfg.get('repo "syncstate.branch.default"') or {{}}).get('merge', ''))

    for xml_rel in ('.repo/manifests/default.xml', '.repo/manifest.xml'):
        xp = os.path.join(base_dir, xml_rel)
        if not os.path.isfile(xp):
            continue
        try:
            txt = open(xp, encoding='utf-8', errors='ignore').read(16384)
            m_ver = re.search(r'refs/tags/android-(\\d+)', txt)
            if m_ver and not meta['android_ver']:
                meta['android_ver'] = m_ver.group(1)
            if not meta['manifest_branch']:
                m_rev = re.search(r'<default[^>]*\\brevision="([^"]+)"', txt)
                if m_rev:
                    meta['manifest_branch'] = _norm_branch(m_rev.group(1))
        except Exception:
            pass

    src_git = os.path.join(base_dir, 'src', '.git')
    if os.path.isdir(src_git):
        head_p = os.path.join(src_git, 'HEAD')
        cfg_p = os.path.join(src_git, 'config')
        if os.path.isfile(head_p):
            try:
                head_txt = open(head_p, encoding='utf-8', errors='ignore').read().strip()
                if head_txt.startswith('ref:'):
                    meta['src_branch'] = _norm_branch(head_txt.split(':', 1)[1])
            except Exception:
                pass
        if os.path.isfile(cfg_p):
            scfg = _read_git_cfg(cfg_p)
            meta['src_url'] = (scfg.get('remote "origin"') or {{}}).get('url', '')
    return meta

results = []
for sp in SPECS:
    disk = sp['disk']
    blk = ''
    for c in sp['candidates']:
        if os.path.exists(c):
            blk = os.path.realpath(c)
            break
    info = {{
        'disk': disk, 'mounted_at': '', 'has_fs': False, 'has_swap': False,
        'used_str': '', 'free_gb': 0.0, 'total_gb': 0.0,
        'prev': '', 'dirs': [], 'work_dirs': {{}}, 'root_repo': {{}}, 'has_rel_path': False,
    }}
    if not blk:
        results.append(info)
        continue
    blkid_out = _run(['sudo', '-n', 'blkid', blk]).stdout
    info['has_fs'] = 'TYPE="ext4"' in blkid_out
    mp = ''
    mnt_out = _run(['findmnt', '-rn', '-S', blk, '-o', 'TARGET']).stdout.strip()
    if mnt_out:
        mp = mnt_out.splitlines()[0].strip()
        info['mounted_at'] = mp
    temp_mp = ''
    try:
        target_mp = mp
        if not target_mp and info['has_fs']:
            temp_mp = tempfile.mkdtemp(prefix='gcp_probe_')
            r = _run(['sudo', '-n', 'mount', '-o', 'ro', blk, temp_mp])
            if r.returncode != 0:
                r = _run(['sudo', '-n', 'mount', '-o', 'ro,noload', blk, temp_mp])
            if r.returncode == 0:
                target_mp = temp_mp
        if target_mp and os.path.isdir(target_mp):
            try:
                u = shutil.disk_usage(target_mp)
                info['free_gb'] = round(u.free / (1024 ** 3), 1)
                info['total_gb'] = round(u.total / (1024 ** 3), 1)
                info['used_str'] = f"{{u.used / (1024 ** 3):.1f}}G / {{u.total / (1024 ** 3):.1f}}G (Free: {{u.free / (1024 ** 3):.1f}}G)"
            except Exception:
                pass
            tf = os.path.join(target_mp, '.gcp_build_target')
            if os.path.isfile(tf):
                try:
                    info['prev'] = open(tf, encoding='utf-8', errors='ignore').read().strip()
                except Exception:
                    pass
            try:
                entries = [e for e in sorted(os.listdir(target_mp)) if e not in IGNORED]
            except Exception:
                entries = []
            info['has_swap'] = os.path.isfile(os.path.join(target_mp, 'swapfile'))
            info['dirs'] = entries
            if '.repo' in entries:
                info['root_repo'] = _probe_repo_meta(target_mp)
            wdirs = {{}}
            for e in entries:
                ep = os.path.join(target_mp, e)
                if os.path.isdir(ep):
                    try:
                        sub = os.listdir(ep)
                    except Exception:
                        sub = []
                    has_repo = '.repo' in sub or '.git' in sub or os.path.isdir(os.path.join(ep, 'src', '.git'))
                    wentry = {{
                        'has_repo': has_repo,
                        'entries': len(sub),
                    }}
                    if has_repo:
                        wentry.update(_probe_repo_meta(ep))
                    wdirs[e] = wentry
            info['work_dirs'] = wdirs
            if REL_PATH:
                info['has_rel_path'] = os.path.exists(os.path.join(target_mp, REL_PATH))
    finally:
        if temp_mp:
            _run(['sudo', '-n', 'umount', temp_mp])
            try:
                os.rmdir(temp_mp)
            except OSError:
                pass
    results.append(info)

print(json.dumps(results))
"""
    b64 = _b64.b64encode(py_probe.encode()).decode()
    out = (vm_exec(vm, f"printf '%s' '{b64}' | base64 -d | python3 -", check=False, timeout=90).stdout or "").strip()
    try:
        parsed = json.loads(out) if out else []
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, ValueError):
        return []


def mount_all_build_disks(vm: dict) -> list[dict]:
    """Attach and mount every configured build disk for a read-only artifact scan.

    During a normal build only the disk required by that target is mounted, and a
    shared (general) disk is mounted at whatever path the target uses. Re-upload
    must see all of them, so mount each physical disk once at a canonical path and
    return the list of ``{disk, mount_point, kind}`` entries that are usable.

    Dedicated disks win their canonical mount point; the general disk uses the
    next configured mount point when its preferred path is already taken.
    """
    if not ensure_vm_online(vm):
        return []

    existing = {d.get("name") for d in list_disks(vm)}
    general = vm.get("general_disk") or GENERAL_DISK
    candidates = [
        (DISK_PRESETS["kernel"]["name"], MOUNT_POINTS["kernel"], "kernel"),
        (DISK_PRESETS["recovery"]["name"], MOUNT_POINTS["recovery"], "recovery"),
        (DISK_PRESETS["linux"]["name"], MOUNT_POINTS["linux"], "linux"),
        (DISK_PRESETS["port_rom"]["name"], MOUNT_POINTS["port_rom"], "port_rom"),
        (DISK_PRESETS["rom"]["name"], MOUNT_POINTS["rom"], "rom"),
        (general, MOUNT_POINTS["rom"], "general"),
    ]

    mounted: list[dict] = []
    used_disks: set[str] = set()
    used_mounts: set[str] = set()
    for disk_name, canonical_mount, kind in candidates:
        if not disk_name or disk_name in used_disks or disk_name not in existing:
            continue

        mount_point = canonical_mount
        if mount_point in used_mounts:
            mount_point = next(
                (mp for mp in MOUNT_POINTS.values() if mp not in used_mounts),
                mount_point,
            )

        print(f">>> Mounting {kind} storage ({disk_name}) at {mount_point}...", flush=True)
        if not ensure_disk_attached(vm, disk_name):
            continue
        if not mount_disk_on_vm(vm, disk_name, mount_point):
            continue
        mounted.append({"disk": disk_name, "mount_point": mount_point, "kind": kind})
        used_disks.add(disk_name)
        used_mounts.add(mount_point)

    return mounted


def build_vm_resolve_dev_cmd(target_disk: str, fallback_dev: str, actual_dev: str) -> str:
    return (
        "DEV=''; "
        f"for c in '/dev/disk/by-id/google-{actual_dev}' '/dev/disk/by-id/google-{fallback_dev}' '/dev/disk/by-id/google-{target_disk}'; do "
        "if [ -b \"$c\" ]; then DEV=\"$c\"; break; fi; done; "
        f"if [ -z \"$DEV\" ]; then echo 'Error: Block device for {target_disk} not detected on VM!'; exit 1; fi; "
        "REAL_DEV=$(readlink -f \"$DEV\")"
    )


def attach_disk(vm: dict, disk_name: str, device_name: str = "") -> bool:
    meta = get_disk_meta(disk_name, vm)
    dev_name = device_name or meta["device_name"]
    res = run_gcloud([
        "compute", "instances", "attach-disk", vm["instance"],
        f"--disk={meta['name']}", f"--device-name={dev_name}", f"--zone={vm['zone']}",
        "--mode=rw", "--quiet", *_project_arg(vm),
    ], check=False, timeout=120)
    if res.returncode == 0:
        invalidate_vm_cache(vm)
        invalidate_disk_cache(vm)
        return True
    print(f">>> Error: Failed to attach {meta['name']}: {(res.stderr or res.stdout).strip()}")
    return False


def detach_disk(vm: dict, disk_name: str) -> bool:
    res = run_gcloud([
        "compute", "instances", "detach-disk", vm["instance"],
        f"--disk={normalize_disk_name(disk_name, vm)}", f"--zone={vm['zone']}", "--quiet", *_project_arg(vm),
    ], check=False, timeout=120)
    if res.returncode == 0:
        invalidate_vm_cache(vm)
        invalidate_disk_cache(vm)
        return True
    print(f">>> Error: Failed to detach {disk_name}: {(res.stderr or res.stdout).strip()}")
    return False


def ensure_disk_attached(vm: dict, target_disk: str, size_gb: int | None = None,
                         on_hdd_fallback: Callable[[], bool] | None = None) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    if is_vm_running(vm):
        probe = vm_exec(
            vm,
            f"test -b '/dev/disk/by-id/google-{meta['device_name']}' || test -b '/dev/disk/by-id/google-{disk_name}'",
            check=False, timeout=15,
        )
        if probe.returncode == 0:
            print(f">>> Disk '{disk_name}' is attached and recognized.")
            return True

    if not disk_exists(vm, disk_name):
        print(f">>> Target disk '{disk_name}' does not exist in GCP.")
        print(f">>> Auto-creating and initializing {size_gb or meta['size_gb']}GB disk...")
        return create_and_attach_disk(vm, disk_name, size_gb, meta["description"], on_hdd_fallback=on_hdd_fallback)

    if disk_name not in {d["name"] for d in secondary_disks(vm)}:
        print(f">>> Attaching {disk_name} to {vm['instance']}...")
        return attach_disk(vm, disk_name)
    print(f">>> Disk '{disk_name}' is attached to {vm['instance']}.")
    return True


def mount_disk_on_vm(vm: dict, target_disk: str, mount_point: str) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    resolve_cmd = build_vm_resolve_dev_cmd(disk_name, meta["device_name"], actual_dev)
    mp = shlex.quote(mount_point)
    cmd = f"""{resolve_cmd}
if ! sudo blkid "$REAL_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
    sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
fi
for omp in $(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); do
    if [ -n "$omp" ] && [ "$omp" != {mp} ]; then
        sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
        sudo umount "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
    fi
done
if [ -L {mp} ]; then sudo rm -f {mp}; fi
sudo mkdir -p {mp}
if mountpoint -q {mp}; then
    CUR_SRC=$(findmnt -rn -M {mp} -o SOURCE 2>/dev/null || findmnt -rn -T {mp} -o SOURCE 2>/dev/null || true)
    CUR_REAL=$(readlink -f "$CUR_SRC" 2>/dev/null || echo "$CUR_SRC")
    if [ "$CUR_REAL" != "$REAL_DEV" ]; then
        sudo swapoff {mp}/swapfile 2>/dev/null || true
        sudo umount {mp} 2>/dev/null || sudo umount -l {mp} 2>/dev/null || true
    fi
fi
if ! mountpoint -q {mp}; then
    sudo mount -o discard,defaults,noatime,nofail "$REAL_DEV" {mp}
elif findmnt -rn -M {mp} -o OPTIONS 2>/dev/null | tr ',' '\\n' | grep -qx 'ro'; then
    sudo mount -o remount,rw,discard,noatime {mp} || {{
        sudo swapoff {mp}/swapfile 2>/dev/null || true
        sudo umount {mp} 2>/dev/null || sudo umount -l {mp} 2>/dev/null || true
        sudo mount -o discard,defaults,noatime,nofail "$REAL_DEV" {mp}
    }}
fi
sudo resize2fs "$REAL_DEV" 2>/dev/null || true
sudo chown $USER:$USER {mp} 2>/dev/null || true
if [ -f {mp}/swapfile ] && ! grep -q "{mp}/swapfile" /proc/swaps 2>/dev/null; then
    sudo chmod 600 {mp}/swapfile 2>/dev/null || true
    sudo swapon {mp}/swapfile 2>/dev/null || {{ sudo mkswap {mp}/swapfile 2>/dev/null && sudo swapon {mp}/swapfile 2>/dev/null; }} || true
fi
[ -L {mp}/source ] && rm -f {mp}/source 2>/dev/null || true
"""
    res = vm_exec(vm, cmd, check=False, timeout=180)
    if res.returncode != 0:
        print(f">>> Error mounting {disk_name} at {mount_point}:")
        print((res.stderr or res.stdout or "").strip()[-800:])
        return False
    invalidate_disk_cache(vm)
    return True


def unmount_disk_on_vm(vm: dict, target_disk: str) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    fallback_mp = meta["default_mount"] or MOUNT_POINTS["rom"]
    cmd = f"""DEV=''
for c in '/dev/disk/by-id/google-{actual_dev}' '/dev/disk/by-id/google-{meta['device_name']}' '/dev/disk/by-id/google-{disk_name}'; do
    if [ -b "$c" ]; then DEV="$c"; break; fi
done
if [ -n "$DEV" ]; then
    REAL_DEV=$(readlink -f "$DEV")
    for omp in $(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); do
        [ -z "$omp" ] && continue
        sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
        sudo umount "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
        sudo sed -i "\\|$omp|d" /etc/fstab 2>/dev/null || true
    done
elif mountpoint -q '{fallback_mp}' 2>/dev/null; then
    sudo swapoff '{fallback_mp}/swapfile' 2>/dev/null || true
    sudo umount -l '{fallback_mp}' 2>/dev/null || true
fi
"""
    ok = vm_exec(vm, cmd, check=False, timeout=120).returncode == 0
    if ok:
        invalidate_disk_cache(vm)
    return ok


def resolve_safe_mount_point(
    vm: dict,
    target_disk: str,
    preferred_mount: str,
    active_jobs: list[dict] | None = None,
) -> str:
    """Pick an unused configured mount point without displacing another active job's disk."""
    jobs = active_jobs or []
    norm_disk = normalize_disk_name(target_disk, vm)

    for job in jobs:
        job_disk = normalize_disk_name(str(job.get("disk") or ""), vm)
        job_mp = str(job.get("mount_point") or "").rstrip("/")
        if job_disk and job_disk == norm_disk and job_mp:
            return job_mp

    occupied_mounts = {
        str(job.get("mount_point") or "").rstrip("/")
        for job in jobs
        if job.get("mount_point")
        and normalize_disk_name(str(job.get("disk") or ""), vm) != norm_disk
    }

    preferred = preferred_mount.rstrip("/")
    if preferred not in occupied_mounts:
        return preferred

    # Prefer the general disk's own configured mount (linux) before other target mounts.
    fallback_order = [MOUNT_POINTS["linux"], *MOUNT_POINTS.values()]
    return next(
        (mp.rstrip("/") for mp in fallback_order if mp.rstrip("/") not in occupied_mounts),
        preferred,
    )


def resolve_safe_mount_point(
    vm: dict,
    target_disk: str,
    preferred_mount: str,
    active_jobs: list[dict] | None = None,
) -> str:
    """Pick an unused configured mount point without displacing another active job's disk."""
    jobs = active_jobs or []
    norm_disk = normalize_disk_name(target_disk, vm)

    for job in jobs:
        job_disk = normalize_disk_name(str(job.get("disk") or ""), vm)
        job_mp = str(job.get("mount_point") or "").rstrip("/")
        if job_disk and job_disk == norm_disk and job_mp:
            return job_mp

    occupied_mounts = {
        str(job.get("mount_point") or "").rstrip("/")
        for job in jobs
        if job.get("mount_point")
        and normalize_disk_name(str(job.get("disk") or ""), vm) != norm_disk
    }

    preferred = preferred_mount.rstrip("/")
    if preferred not in occupied_mounts:
        return preferred

    # Prefer the general disk's own configured mount (linux) before other target mounts.
    fallback_order = [MOUNT_POINTS["linux"], *MOUNT_POINTS.values()]
    return next(
        (mp.rstrip("/") for mp in fallback_order if mp.rstrip("/") not in occupied_mounts),
        preferred,
    )


def is_mounted(vm: dict, mount_point: str) -> bool:
    return vm_exec(vm, f"mountpoint -q {shlex.quote(mount_point)}", check=False, timeout=15).returncode == 0


def create_and_attach_disk(
    vm: dict,
    target_disk: str,
    size_gb: int | None = None,
    description: str = "",
    on_hdd_fallback: Callable[[], bool] | None = None,
) -> bool:
    disk_name = normalize_disk_name(target_disk, vm)
    meta = get_disk_meta(disk_name, vm)
    size_gb = int(size_gb or meta["size_gb"])
    description = description or meta["description"]
    dev_name = meta["device_name"]

    print("=" * 60)
    print(f" Creating & Auto-Linking Disk: {disk_name} ({size_gb}GB)")
    print("=" * 60)

    if disk_exists(vm, disk_name):
        current = get_disk_size(vm, disk_name)
        print(f" ✔ Disk '{disk_name}' already exists in GCP ({current or '?'}GB).")
        if current and current < size_gb:
            print(f">>> Growing '{disk_name}' from {current}GB to {size_gb}GB...")
            res = run_gcloud(["compute", "disks", "resize", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB", "--quiet", *_project_arg(vm)], check=False, timeout=300)
            invalidate_disk_cache(vm)
            print(" ✔ Disk resized." if res.returncode == 0 else f">>> Resize failed: {(res.stderr or res.stdout).strip()}")
    else:
        res = run_gcloud([
            "compute", "disks", "create", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB",
            f"--type={meta['disk_type']}", f"--description={description}", "--quiet", *_project_arg(vm),
        ], check=False, timeout=300)
        if res.returncode != 0:
            if on_hdd_fallback and not on_hdd_fallback():
                print(">>> Aborting disk creation.")
                return False
            res = run_gcloud([
                "compute", "disks", "create", disk_name, f"--zone={vm['zone']}", f"--size={size_gb}GB",
                "--type=pd-standard", f"--description={description}", "--quiet", *_project_arg(vm),
            ], check=False, timeout=300)
            if res.returncode != 0:
                print(f">>> Failed to create disk {disk_name}: {(res.stderr or res.stdout).strip()}")
                return False

    if disk_name not in {d["name"] for d in secondary_disks(vm)}:
        print(f">>> Attaching {disk_name} to {vm['instance']} (device-name: {dev_name})...")
        if not attach_disk(vm, disk_name, dev_name):
            return False
    else:
        print(f" ✔ Disk '{disk_name}' is already attached to {vm['instance']}.")

    if not is_vm_running(vm):
        print(">>> Starting VM to initialize the filesystem...")
        if not start_vm_with_failover(vm):
            return False

    if meta["is_general"]:
        actual_dev = get_attached_device_name(vm, disk_name, dev_name)
        resolve_cmd = build_vm_resolve_dev_cmd(disk_name, dev_name, actual_dev)
        print(f">>> Checking & initializing ext4 filesystem on {disk_name}...")
        rc = vm_exec_stream(vm, f"""{resolve_cmd}
if ! sudo blkid "$REAL_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
    echo ">>> Formatting $REAL_DEV as ext4..."
    sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
    TMP_MP=$(mktemp -d /tmp/gcp_init.XXXXXX)
    sudo mount "$REAL_DEV" "$TMP_MP" && sudo chown $USER:$USER "$TMP_MP" && sudo umount "$TMP_MP"
    rmdir "$TMP_MP" 2>/dev/null || true
else
    echo ">>> Existing ext4 filesystem preserved on $REAL_DEV."
fi
""", timeout=240)
        if rc != 0:
            print(f">>> Warning: Disk initialization returned exit {rc}.")
        print(f">>> General disk '{disk_name}' is initialized and ready!")
        return True

    mp = meta["default_mount"] or MOUNT_POINTS["rom"]
    if not mount_disk_on_vm(vm, disk_name, mp):
        return False
    print(f">>> Disk {disk_name} is formatted and ready at {mp}!")
    return True


def delete_disk_gcp(vm: dict, disk_name: str) -> bool:
    disk_name = normalize_disk_name(disk_name, vm)
    if disk_name in _boot_disk_names(vm):
        print(f">>> Error: '{disk_name}' is the VM boot disk and cannot be deleted.")
        return False
    if is_vm_running(vm):
        unmount_disk_on_vm(vm, disk_name)
    if get_disk_users(vm, disk_name):
        detach_disk(vm, disk_name)
    res = run_gcloud(["compute", "disks", "delete", disk_name, f"--zone={vm['zone']}", "--quiet", *_project_arg(vm)], check=False, timeout=180)
    invalidate_disk_cache(vm)
    return res.returncode == 0


def format_disk_gcp(vm: dict, disk_name: str) -> bool:
    disk_name = normalize_disk_name(disk_name, vm)
    meta = get_disk_meta(disk_name, vm)
    if not ensure_disk_attached(vm, disk_name):
        return False
    if not is_vm_running(vm) and not start_vm_with_failover(vm):
        return False

    actual_dev = get_attached_device_name(vm, disk_name, meta["device_name"])
    resolve_cmd = build_vm_resolve_dev_cmd(disk_name, meta["device_name"], actual_dev)
    cmd = f"""{resolve_cmd}
set -e
tmux kill-session -t rom-build 2>/dev/null || true
ALL_MOUNTS=$(lsblk -rn -o MOUNTPOINT "$REAL_DEV" 2>/dev/null | grep -v '^$' || true)
if [ -z "$ALL_MOUNTS" ]; then ALL_MOUNTS=$(findmnt -rn -S "$REAL_DEV" -o TARGET 2>/dev/null || true); fi
for omp in $ALL_MOUNTS; do
    [ -z "$omp" ] && continue
    sudo swapoff "${{omp}}/swapfile" 2>/dev/null || true
    sudo fuser -km "$omp" 2>/dev/null || true
    sudo umount -f "$omp" 2>/dev/null || sudo umount -l "$omp" 2>/dev/null || true
done
sudo fuser -km "$REAL_DEV" 2>/dev/null || true
sleep 1
sudo wipefs -af "$REAL_DEV" 2>/dev/null || true
sudo mkfs.ext4 -F -m 1 -E lazy_itable_init=0,lazy_journal_init=0 "$REAL_DEV"
TMP_MP=$(mktemp -d /tmp/gcp_fmt.XXXXXX)
sudo mount "$REAL_DEV" "$TMP_MP"
sudo chown $USER:$USER "$TMP_MP"
sudo chmod 755 "$TMP_MP"
rm -f "$TMP_MP/.gcp_build_target" "$TMP_MP/build.status" "$TMP_MP/build.log" 2>/dev/null || true
sudo umount "$TMP_MP"
rmdir "$TMP_MP" 2>/dev/null || true
sudo blkid "$REAL_DEV" | grep -q 'TYPE="ext4"'
"""
    print(f">>> Unmounting and formatting '{disk_name}' as clean ext4...")
    rc = vm_exec_stream(vm, cmd, timeout=600)
    invalidate_disk_cache(vm)
    if rc != 0:
        print(f">>> Error: Failed to format {disk_name} (exit {rc}).")
        return False
    if meta.get("default_mount"):
        if not mount_disk_on_vm(vm, disk_name, meta["default_mount"]):
            return False
        print(f">>> Disk {disk_name} formatted cleanly (ext4) and mounted at {meta['default_mount']}.")
    else:
        print(f">>> Disk {disk_name} formatted cleanly (ext4)!")
    return True


def get_mount_info(vm: dict, refresh: bool = False) -> dict:
    if not is_vm_running(vm):
        return {}
    key = f"{vm.get('instance', '')}:{vm.get('zone', '')}"
    now = time.time()
    if not refresh and key in _MOUNT_CACHE:
        ts, data = _MOUNT_CACHE[key]
        if now - ts < 30.0:
            return data
    cmd = r"""
for link in /dev/disk/by-id/google-*; do
  [ -e "$link" ] || continue
  case "$link" in *-part*) continue ;; esac
  devname="${link##*/google-}"
  blk=$(readlink -f "$link" 2>/dev/null || true)
  [ -b "$blk" ] || continue
  mp=$(lsblk -rn -o MOUNTPOINT "$blk" 2>/dev/null | grep -v "^$" | grep -v "^\[SWAP\]$" | awk '$0 !~ /^\/boot/ { print; found=1; exit } END { if (!found) exit 0 }')
  if [ -n "$mp" ]; then
    df -hP "$mp" 2>/dev/null | awk -v d="$devname" -v m="$mp" 'NR==2{ printf "%s|%s|%s|%s|%s\n", d, $3, $4, $5, m }'
    continue
  fi
  fs=$(lsblk -rn -o FSTYPE "$blk" 2>/dev/null | head -n 1)
  if [ "$fs" = "ext4" ] || [ "$fs" = "ext3" ] || [ "$fs" = "ext2" ]; then
    out=$(sudo -n dumpe2fs -h "$blk" 2>/dev/null | awk -v d="$devname" '
      function h(bytes) {
        if (bytes >= 1073741824) return sprintf("%.0fG", bytes / 1073741824);
        if (bytes >= 1048576) return sprintf("%.0fM", bytes / 1048576);
        return sprintf("%.0fK", bytes / 1024);
      }
      /^Block count:/ { bc = $NF + 0 }
      /^Free blocks:/ { fb = $NF + 0 }
      /^Block size:/ { bs = $NF + 0 }
      END {
        if (bc > 0 && bs > 0) {
          used = (bc - fb) * bs; free = fb * bs;
          pct = (bc > 0) ? sprintf("%.0f%%", ((bc - fb) * 100.0) / bc) : "-";
          printf "%s|%s|%s|%s|(unmounted)\n", d, h(used), h(free), pct;
        }
      }')
    [ -n "$out" ] && echo "$out" && continue
  fi
  echo "${devname}|-|-|-|(unmounted)"
done
"""
    res = vm_exec(vm, cmd, check=False, timeout=60)
    mounts: dict[str, dict] = {}
    for line in (res.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) == 5:
            mounts[parts[0]] = {"used": parts[1], "free": parts[2], "pct": parts[3], "mount_point": parts[4]}
    _MOUNT_CACHE[key] = (now, mounts)
    return mounts

"""Shared JSON config discovery and lookup helpers for host CLI and VM scripts."""

from __future__ import annotations

import json
import os
import re
import shlex
from copy import deepcopy
from pathlib import Path

TARGET_CONFIGS = ("rom", "recovery", "kernel", "linux", "port_rom")
BUILD_DEFAULT_KEYS = ("default_variant", "disk_mount", "disk_name")
CONFIG_ALIASES = {
    "port-rom": "port_rom",
}

_CONFIG_CACHE: dict[str, tuple[Path, dict]] = {}


def load_env_files(paths: tuple[Path, ...]) -> None:
    """Load key=value pairs from existing env files into os.environ without overwriting."""
    for path in paths:
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and value and not os.environ.get(key, "").strip():
                    os.environ[key] = value
        except OSError:
            pass


def env_truthy(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def active_disk_mount(default_mount: str) -> str:
    """Return the active mount point for this build job (falling back to default)."""
    raw = os.environ.get("GCP_BUILD_MOUNT_POINT", "").strip().rstrip("/")
    return raw or str(default_mount).rstrip("/")


def rebase_work_dir(work_dir: str | Path, default_mount: str, active_mount: str | None = None) -> Path:
    """Rebase a configured workspace path onto the job's actual mount point."""
    src = Path(work_dir)
    base = str(default_mount).rstrip("/")
    target = (active_mount or os.environ.get("GCP_BUILD_MOUNT_POINT", "")).strip().rstrip("/")
    if not target or not base or target == base:
        return src
    posix = src.as_posix()
    if posix == base:
        return Path(target)
    if posix.startswith(base + "/"):
        return Path(target + posix[len(base):])
    return src


def _canonical_config_filename(name: str) -> str:
    stem = name[:-5] if name.endswith(".json") else name
    stem = CONFIG_ALIASES.get(stem.lower(), stem)
    return f"{stem}.json"


def find_repo_root() -> Path:
    """Resolve repository root whether running locally, from ~/.gcp_farm, or /tmp."""
    here = Path(__file__).resolve()
    root = here.parent.parent
    if (root / "configs").is_dir():
        return root
    farm = Path.home() / ".gcp_farm"
    if (farm / "configs").is_dir():
        return farm
    if Path("/tmp/configs").is_dir():
        return Path("/tmp")
    return root


def _candidate_config_dirs() -> list[Path]:
    root = Path(__file__).resolve().parent.parent
    return [
        root / "configs",
        Path.home() / ".gcp_farm" / "configs",
        Path("/tmp/configs"),
        Path("/configs"),
    ]


def find_config_path(filename: str) -> Path:
    """Return the first existing path for a config JSON file."""
    fname = _canonical_config_filename(filename)
    candidates = [d / fname for d in _candidate_config_dirs()]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(
        f"Configuration file not found: {fname} (searched: {[str(c) for c in candidates]})"
    )


def load_config(name: str, use_cache: bool = True) -> dict:
    """Load a catalog, expanding its root defaults into targets and versions."""
    fname = _canonical_config_filename(name)
    if use_cache and fname in _CONFIG_CACHE:
        cached_path, cached_data = _CONFIG_CACHE[fname]
        if cached_path.is_file():
            return cached_data

    path = find_config_path(fname)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Configuration root must be an object: {path}")

    defaults = data.pop("_defaults", {})
    if not isinstance(defaults, dict):
        raise TypeError(f"Configuration defaults must be an object: {path}")
    if fname[:-5] in TARGET_CONFIGS:
        missing = [key for key in BUILD_DEFAULT_KEYS if not defaults.get(key)]
        if missing:
            raise ValueError(f"Missing build defaults in {path}: {', '.join(missing)}")
        for key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            overridden = [name for name in BUILD_DEFAULT_KEYS if name in entry]
            versions = entry.get("versions")
            if isinstance(versions, dict):
                overridden.extend(
                    f"{version}.{name}"
                    for version, version_cfg in versions.items()
                    if isinstance(version_cfg, dict)
                    for name in BUILD_DEFAULT_KEYS
                    if name in version_cfg
                )
            if overridden:
                raise ValueError(
                    f"Build defaults must only be declared in _defaults ({path}): "
                    f"{key}.{', '.join(overridden)}"
                )

    for key, entry in list(data.items()):
        if not isinstance(entry, dict):
            continue
        merged_entry = deepcopy(defaults)
        merged_entry.update(entry)

        versions = merged_entry.get("versions")
        if isinstance(versions, dict):
            for version, version_cfg in list(versions.items()):
                if isinstance(version_cfg, dict):
                    merged_version_cfg = deepcopy(defaults)
                    merged_version_cfg.update(version_cfg)
                    versions[version] = merged_version_cfg
        data[key] = merged_entry

    if use_cache:
        _CONFIG_CACHE[fname] = (path, data)
    return data


def get_build_defaults(name: str) -> dict:
    """Return the catalog-wide build variant and storage defaults."""
    fname = _canonical_config_filename(name)
    if fname[:-5] not in TARGET_CONFIGS:
        raise ValueError(f"Not a build target config: {name}")
    data = load_config(name)
    first = next(iter(data.values()), None)
    if not isinstance(first, dict):
        raise ValueError(f"No build targets found in {fname}")
    return {key: first[key] for key in BUILD_DEFAULT_KEYS}


def resolve_entry(data: dict, key: str, kind: str = "entry") -> str:
    """Resolve an alias, display name, or key (case-insensitive) to canonical key."""
    wanted = (key or "").strip().lower()
    for canonical, cfg in data.items():
        if not isinstance(cfg, dict):
            continue
        aliases = [str(a).strip().lower() for a in cfg.get("aliases", [])]
        display = str(cfg.get("name", "")).strip().lower()
        if wanted == canonical.lower() or wanted == display or wanted in aliases:
            return canonical
    raise KeyError(f"Unknown {kind} '{key}'. Available: {', '.join(data.keys())}")


def resolve_device(devices: dict, device: str) -> str:
    """Resolve a device code case-insensitively."""
    wanted = (device or "").strip().lower()
    for code in devices:
        if code.lower() == wanted:
            return code
    raise KeyError(f"Unknown device '{device}'. Available: {', '.join(devices.keys())}")


def ordered_devices(devices: dict) -> list[str]:
    """Return device keys in preferred build order from configs/vm_preset.json."""
    order = get_device_order()
    known = [code for code in order if code in devices]
    extras = [code for code in devices if code not in known]
    return known + extras


def get_device_order() -> list[str]:
    """Return preferred device order strictly from configs/vm_preset.json."""
    try:
        return list(load_config("vm_preset").get("device_order", []))
    except FileNotFoundError:
        return []


def get_ccache_size(default: str = "20G") -> str:
    """Return configured ccache cap (e.g. '20G') from configs/vm_preset.json."""
    try:
        raw = load_config("vm_preset").get("ccache_size", "")
    except Exception:
        raw = ""
    val = str(raw).strip()
    if not val:
        return default
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:([kKmMgGtT])[iI]?[bB]?)?", val)
    if not m:
        return val
    num, unit = m.group(1), (m.group(2) or "G").upper()
    return f"{num}{unit}"


def ccache_shell_commands() -> list[str]:
    """Return shell commands enabling ccache with the configured max size."""
    size = shlex.quote(get_ccache_size())
    return [
        "export USE_CCACHE=1",
        'export CCACHE_DIR="$HOME/.ccache"',
        'export CCACHE_EXEC="$(which ccache)"',
        f"export CCACHE_MAXSIZE={size}",
        f"readonly CCACHE_MAXSIZE={size} 2>/dev/null || true",
        f"ccache -M {size} >/dev/null 2>&1 || true",
        f"ccache -o max_size={size} >/dev/null 2>&1 || true",
    ]


DEVICE_ORDER = get_device_order()


def get_display_name(cfg_name: str, key: str, default: str | None = None) -> str:
    """Return human-readable display name from a config JSON file."""
    if not key:
        return default or ""
    try:
        data = load_config(cfg_name)
        canonical = resolve_entry(data, key, kind=cfg_name)
        return str(data[canonical].get("name", canonical))
    except Exception:
        return default or key.upper()


def get_work_folder(cfg_name: str, key: str, version: str | None = None) -> str | None:
    """Return configured work_dir for a ROM, recovery, kernel, or port entry."""
    if not key:
        return None
    try:
        data = load_config(cfg_name)
        canonical = resolve_entry(data, key, kind=cfg_name)
        entry = data[canonical]
    except Exception:
        return None

    if entry.get("work_dir"):
        return str(entry["work_dir"]).rstrip("/")
    if version and isinstance(entry.get("versions"), dict):
        ver_cfg = entry["versions"].get(str(version))
        if isinstance(ver_cfg, dict) and ver_cfg.get("work_dir"):
            return str(ver_cfg["work_dir"]).rstrip("/")
    return None


def get_configured_workspaces() -> set[str]:
    """Return every configured work_dir across all target configs."""
    workspaces: set[str] = set()
    for cfg_name in TARGET_CONFIGS:
        try:
            data = load_config(cfg_name)
        except Exception:
            continue
        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("work_dir"):
                workspaces.add(str(entry["work_dir"]).rstrip("/"))
            versions = entry.get("versions")
            if isinstance(versions, dict):
                for ver_cfg in versions.values():
                    if isinstance(ver_cfg, dict) and ver_cfg.get("work_dir"):
                        workspaces.add(str(ver_cfg["work_dir"]).rstrip("/"))
    return workspaces


def select_devices(devices_cfg: dict, requested: str | None) -> list[str]:
    """Return ordered devices matching ``requested`` (supports 'all' or comma-separated codes)."""
    raw = (requested or "").strip()
    if not raw or raw.lower() == "all":
        return ordered_devices(devices_cfg)
    selected: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.lower() == "all":
            return ordered_devices(devices_cfg)
        resolved = resolve_device(devices_cfg, tok)
        if resolved not in selected:
            selected.append(resolved)
    return selected or ordered_devices(devices_cfg)


def _iter_config_devices(cfg_name: str):
    """Yield ``(device_code, device_cfg)`` tuples for all entries in a target config."""
    try:
        data = load_config(cfg_name)
    except Exception:
        return
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        for dev, dcfg in (entry.get("devices") or {}).items():
            yield dev, dcfg
        for ver_cfg in (entry.get("versions") or {}).values():
            if isinstance(ver_cfg, dict):
                for dev, dcfg in (ver_cfg.get("devices") or {}).items():
                    yield dev, dcfg


def collect_configured_devices() -> tuple[list[str], str]:
    """Return unique device codes across all target configs plus the default recovery device."""
    devices: list[str] = []
    default_recovery = ""
    for cfg_name in TARGET_CONFIGS:
        for code, _dcfg in _iter_config_devices(cfg_name):
            if code not in devices:
                devices.append(code)
            if cfg_name == "recovery" and not default_recovery:
                default_recovery = code
    return devices, default_recovery


def load_config_tokens(cfg_name: str, *, include_display: bool = True) -> list[str]:
    """Return lowercased keys, optional display names, and aliases from a config JSON file."""
    names: list[str] = []
    try:
        data = load_config(cfg_name)
    except Exception:
        return []
    for canonical, cfg in data.items():
        if not isinstance(cfg, dict):
            continue
        candidates = [canonical, *(cfg.get("aliases") or [])]
        if include_display:
            candidates.insert(1, cfg.get("name", ""))
        for candidate in candidates:
            val = str(candidate).strip().lower()
            if val and val not in names:
                names.append(val)
    return names


def load_rom_flavor_names() -> list[str]:
    """Return lowercased ROM keys, display names, and aliases from rom.json."""
    return load_config_tokens("rom.json", include_display=True)


def load_port_rom_names() -> list[str]:
    """Return lowercased Port ROM keys and aliases from port_rom.json."""
    return load_config_tokens("port_rom.json", include_display=False)


def load_port_rom_keys() -> list[str]:
    """Return canonical Port ROM keys from port_rom.json."""
    try:
        return [k.lower() for k, v in load_config("port_rom.json").items() if isinstance(v, dict)]
    except Exception:
        return []


def build_alias_map(cfg_name: str, extra_map: dict[str, str] | None = None) -> dict[str, str]:
    """Build {alias/key/name_lower -> canonical_key} from a config file."""
    mapping: dict[str, str] = {}
    if extra_map:
        mapping.update(extra_map)
    try:
        data = load_config(cfg_name)
    except Exception:
        return mapping
    for canonical, cfg in data.items():
        if not isinstance(cfg, dict):
            continue
        mapping[canonical.lower()] = canonical
        if cfg.get("name"):
            mapping[str(cfg["name"]).strip().lower()] = canonical
        for alias in cfg.get("aliases", []):
            mapping[str(alias).strip().lower()] = canonical
    return mapping


def get_device_label_map() -> dict[str, str]:
    """Collect ``{device_code: codename}`` across all target configs."""
    labels: dict[str, str] = {}
    for cfg_name in TARGET_CONFIGS:
        for dev, dcfg in _iter_config_devices(cfg_name):
            if dev not in labels and isinstance(dcfg, dict) and dcfg.get("codename"):
                labels[dev] = str(dcfg["codename"])
    return labels


def load_rom_options() -> list[tuple[str, str, dict]]:
    """Return sorted ROM (key, display_name, config) tuples from rom.json."""
    data = load_config("rom.json")
    return sorted(
        [(k, v.get("name", k), v) for k, v in data.items()],
        key=lambda item: item[1].lower(),
    )


def load_kernel_config() -> dict:
    """Return kernel config, or {} if kernel.json is absent."""
    try:
        return load_config("kernel.json")
    except Exception:
        return {}


def resolve_kernel_flavors(ver_cfg: dict, kern_cfg: dict, raw_flavor: str | None) -> list[tuple[str, dict]]:
    """Resolve named flavors, custom, or all without duplicates."""
    flavors_cfg = ver_cfg.get("flavors") or {}
    if not flavors_cfg:
        raise KeyError(f"No kernel flavors configured for {kern_cfg['name']}.")

    wanted = (raw_flavor or kern_cfg.get("default_flavor") or "custom").strip().lower()
    flavor_aliases = {
        str(alias).strip().lower(): flavor_key
        for flavor_key, cfg in flavors_cfg.items()
        for alias in cfg.get("aliases", [])
    }
    if wanted == "all":
        keys = list(flavors_cfg.keys())
    elif wanted in ("custom", "both"):
        custom_flavors = kern_cfg.get("custom_flavors") or []
        if not custom_flavors or not set(custom_flavors).issubset(flavors_cfg):
            raise KeyError("Custom kernel flavors are missing from this version.")
        keys = list(dict.fromkeys(custom_flavors))
    else:
        keys = []
        for tok in (t.strip() for t in wanted.replace(" ", ",").split(",") if t.strip()):
            canon = flavor_aliases.get(tok, tok)
            if canon not in flavors_cfg:
                raise KeyError(
                    f"Unknown kernel flavor '{tok}'. Available: {', '.join(flavors_cfg)}, custom, all"
                )
            if canon not in keys:
                keys.append(canon)
    if not keys:
        raise KeyError("Select at least one kernel flavor.")
    return [(k, flavors_cfg[k]) for k in keys]


def kernel_legacy_zip_prefixes(kernel_prefix: str, flavor_tag: str) -> list[str]:
    """Return legacy zip prefixes for pre-versioned kernel artifact names."""
    base = str(kernel_prefix or "").strip()
    tag = str(flavor_tag or "").strip()
    if not base:
        return []
    if tag.lower() == "stock":
        return [base]
    root = base[:-len("-kernel")] if base.lower().endswith("-kernel") else base
    return [f"{root}-{tag}"] if tag else []


def kernel_artifact_target(filename: str) -> tuple[str, str] | None:
    """Match kernel zip names to their configured device and upload subdir.

    Supports both the current
    <prefix>-<kernel_version>-<flavor>-A<version>-<device>-<date>.zip
    and legacy
    <prefix>-<flavor>-A<version>-<device>-<date>-<sha>.zip
    naming schemes.
    """
    name = filename.lower()
    if not name.endswith(".zip"):
        return None
    for kernel in load_kernel_config().values():
        kernel_prefix = str(kernel.get("zip_prefix") or "").strip().lower()
        for version, cfg in kernel.get("versions", {}).items():
            subdir = cfg.get("upload_subdir")
            if not subdir:
                continue
            devices = cfg.get("devices", kernel.get("devices", {}))
            for flavor in cfg.get("flavors", {}).values():
                flavor_tag = str(flavor.get("zip_flavor") or "").strip().lower()
                devices_by_tag = {
                    str(metadata.get("artifact_tag", device)).lower(): device
                    for device, metadata in devices.items()
                }

                # Current naming:
                # Atoll-Kernel-4.14.357-BakaSU-A16-SM7125-20261224.zip
                if kernel_prefix and flavor_tag:
                    ver_tag = str(version).lower()
                    for tag, device in devices_by_tag.items():
                        pattern = (
                            rf"^{re.escape(kernel_prefix)}-\d+\.\d+(?:\.\d+)?-"
                            rf"{re.escape(flavor_tag)}-a{re.escape(ver_tag)}-"
                            rf"{re.escape(tag)}-\d{{8}}(?:-[^.]+)?\.zip$"
                        )
                        if re.fullmatch(pattern, name):
                            return device, subdir

                # Legacy naming:
                # Atoll-BakaSU-A16-SM7125-20261224-0843-cc2aaa5.zip
                legacy_prefixes = {str(flavor.get("zip_prefix") or "").strip().lower()}
                legacy_prefixes.update(
                    prefix.lower() for prefix in kernel_legacy_zip_prefixes(kernel_prefix, flavor_tag)
                )
                legacy_prefixes.discard("")
                for prefix_base in legacy_prefixes:
                    prefix = f"{prefix_base}-A{version}-".lower()
                    if not name.startswith(prefix):
                        continue
                    for tag, device in devices_by_tag.items():
                        if name.startswith(prefix + tag + "-"):
                            return device, subdir
    return None

"""Google Cloud CLI wrapper, authentication, caching, and project configuration."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from shared.config import find_repo_root, load_config

REPO_ROOT = find_repo_root()
CACHE_DIR = Path(tempfile.gettempdir())

_AUTH_CACHE: dict[str, object] = {"value": None, "checked": 0.0}
_PROJECT_CACHE: dict[str, object] = {"value": "", "checked": 0.0}
_VM_INFO_CACHE: dict[str, tuple[float, dict | None]] = {}
_DISCOVER_CACHE: dict[str, tuple[float, list[dict]]] = {}


def load_local_env() -> None:
    """Load local .env or ~/.build_env into os.environ if present."""
    for path in (Path.cwd() / ".env", REPO_ROOT / ".env", Path.home() / ".build_env"):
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
                if key and value and key not in os.environ:
                    os.environ[key] = value
        except OSError:
            pass


def load_vm_preset() -> dict:
    try:
        return load_config("vm_preset")
    except Exception:
        return {}


def read_cache_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return default


def write_cache_json(path: Path, data) -> None:
    try:
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def vm_cache_key(vm: dict) -> str:
    raw = f"{vm.get('project', '')}:{vm.get('zone', '')}:{vm.get('instance', '')}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)


def ip_cache_path(vm: dict) -> Path:
    return CACHE_DIR / f"gcp_rom_vm_ip_{vm_cache_key(vm)}"


def state_cache_path(vm: dict) -> Path:
    return CACHE_DIR / f"gcp_rom_vm_state_{vm_cache_key(vm)}"


def invalidate_vm_cache(vm: dict) -> None:
    key = f"{vm.get('project', '')}:{vm.get('zone', '')}:{vm.get('instance', '')}"
    _VM_INFO_CACHE.pop(key, None)
    _DISCOVER_CACHE.clear()
    for path in (ip_cache_path(vm), state_cache_path(vm)):
        try:
            path.unlink()
        except OSError:
            pass


def gcloud_scope(vm: dict) -> list[str]:
    return [f"--project={vm['project']}"] if vm.get("project") else []


def run_gcloud(args: list[str], check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess:
    """Run a non-interactive gcloud command and return its result."""
    env = os.environ.copy()
    env.setdefault("CLOUDSDK_CORE_DISABLE_PROMPTS", "1")
    return subprocess.run(
        ["gcloud"] + args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
        env=env,
    )


def check_gcloud_auth(refresh: bool = False) -> str | None:
    """Return the active Google Cloud account email, or None."""
    now = time.time()
    ttl = 300.0 if _AUTH_CACHE["value"] else 60.0
    if not refresh and _AUTH_CACHE["value"] and (now - float(_AUTH_CACHE["checked"]) < ttl):
        return str(_AUTH_CACHE["value"])

    auth_file = CACHE_DIR / "gcp_farm_auth.json"
    if not refresh and not _AUTH_CACHE["value"] and auth_file.is_file():
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8"))
            if now - float(data.get("ts", 0)) < 300.0 and data.get("account"):
                _AUTH_CACHE["value"] = data["account"]
                _AUTH_CACHE["checked"] = now
                return str(_AUTH_CACHE["value"])
        except Exception:
            pass

    try:
        res = run_gcloud(["auth", "list", "--format=json"], check=False, timeout=30)
        accounts = json.loads(res.stdout) if res.returncode == 0 and res.stdout.strip() else []
        active = next((a.get("account") for a in accounts if a.get("status") == "ACTIVE"), None)
        if not active and accounts:
            active = accounts[0].get("account")
        _AUTH_CACHE["value"] = active
        if active:
            write_cache_json(auth_file, {"account": active, "ts": now})
    except Exception:
        _AUTH_CACHE["value"] = None
    _AUTH_CACHE["checked"] = now
    return _AUTH_CACHE["value"]  # type: ignore[return-value]


def login_gcloud() -> bool:
    """Launch interactive `gcloud auth login`."""
    print("\n>>> Launching Google Cloud authentication (gcloud auth login)...")
    try:
        res = subprocess.run(["gcloud", "auth", "login"])
    except FileNotFoundError:
        print(">>> Error: gcloud is not installed or not on PATH.")
        return False
    _AUTH_CACHE["checked"] = 0.0
    _PROJECT_CACHE["checked"] = 0.0
    for f in (CACHE_DIR / "gcp_farm_auth.json", CACHE_DIR / "gcp_farm_project.json"):
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass
    if res.returncode == 0:
        account = check_gcloud_auth(refresh=True)
        print(f"\n>>> Successfully authenticated as: {account or 'unknown'}")
        return True
    print("\n>>> Error: Authentication failed or was cancelled.")
    return False


def get_default_project() -> str:
    """Resolve the active GCP project ID from .env, local cache, or gcloud config."""
    load_local_env()
    project = os.environ.get("GCP_PROJECT", "").strip()
    if project:
        return project
    now = time.time()
    if _PROJECT_CACHE["value"] and (now - float(_PROJECT_CACHE["checked"]) < 300.0):
        return str(_PROJECT_CACHE["value"])

    proj_file = CACHE_DIR / "gcp_farm_project.json"
    if not _PROJECT_CACHE["value"] and proj_file.is_file():
        try:
            data = json.loads(proj_file.read_text(encoding="utf-8"))
            if now - float(data.get("ts", 0)) < 300.0 and data.get("project"):
                _PROJECT_CACHE["value"] = data["project"]
                _PROJECT_CACHE["checked"] = now
                return str(_PROJECT_CACHE["value"])
        except Exception:
            pass

    try:
        res = run_gcloud(["config", "get-value", "project"], check=False, timeout=15)
        value = res.stdout.strip()
        if value and "(unset)" not in value:
            _PROJECT_CACHE["value"] = value
            write_cache_json(proj_file, {"project": value, "ts": now})
    except Exception:
        pass
    _PROJECT_CACHE["checked"] = now
    return str(_PROJECT_CACHE["value"])


def parse_gcloud_error(err: str, zone: str = "") -> str:
    """Extract a concise, human-readable error summary from gcloud output."""
    err_lower = err.lower()
    if "zone_resource_pool_exhausted" in err_lower or "reason: stockout" in err_lower or "not have enough resources" in err_lower:
        loc = f" in {zone}" if zone else ""
        return f"Zone capacity exhausted (stockout{loc})"
    if "quota" in err_lower and "exceeded" in err_lower:
        for line in err.splitlines():
            if "quota" in line.lower() and "exceeded" in line.lower():
                clean = line.strip().lstrip("- ").strip()
                if "ERROR: (gcloud.compute.instances.start)" in clean:
                    clean = clean.split("ERROR: (gcloud.compute.instances.start)")[-1].strip().lstrip("- ").strip()
                return clean
        return "Quota exceeded for machine type"
    for line in err.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("message:"):
            msg = trimmed[len("message:"):].strip().strip("'\"")
            return (msg[:87] + "...") if len(msg) > 90 else msg
        if trimmed.startswith("ERROR:") and not trimmed.endswith("---"):
            return trimmed
    for line in err.splitlines():
        trimmed = line.strip()
        if trimmed and not trimmed.startswith(("Starting instance", "...")):
            return trimmed[:90]
    return "Startup failed"

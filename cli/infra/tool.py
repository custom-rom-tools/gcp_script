"""VM Setup Tools Backend: Host setup, keys, env, timezone, gitcookies, watchdog."""

from __future__ import annotations

import base64
import os
import random
import shlex
from pathlib import Path

from cli.infra.gcloud import REPO_ROOT
from cli.infra.ssh import is_vm_running, reset_ssh_control_sockets, vm_exec, vm_exec_stream, vm_push
from shared.config import load_config


def default_timezone() -> str:
    return os.environ.get("DEFAULT_TIMEZONE", "").strip() or load_config("vm_preset")["default_timezone"]


def get_timezone_presets() -> list[dict]:
    return list(load_config("vm_preset")["timezones"])


def upload_env_file(vm: dict, local_path: str = ".env") -> bool:
    env_file = Path(local_path).expanduser()
    if not env_file.is_absolute():
        cand = REPO_ROOT / env_file
        if cand.is_file():
            env_file = cand
    if not env_file.is_file():
        print(f">>> Error: Local env file not found: {env_file}")
        return False
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False

    print(f">>> Pushing {env_file.name} to ~/.build_env on {vm['instance']}...")
    res = vm_push(vm, [env_file], "~/.build_env")
    if res.returncode != 0:
        detail_lines = (res.stderr or res.stdout or "").strip().splitlines()
        detail = detail_lines[-1] if detail_lines else "SSH connection failed"
        print(f">>> Environment sync failed ({detail}); waiting for VM SSH and retrying once...", flush=True)
        reset_ssh_control_sockets()
        from cli.infra.vm import ensure_vm_online
        if ensure_vm_online(vm):
            res = vm_push(vm, [env_file], "~/.build_env")
    if res.returncode != 0:
        print((res.stderr or res.stdout or "").strip())
        return False
    vm_exec(vm, "chmod 600 ~/.build_env && sed -i 's/\\r$//' ~/.build_env", check=False, timeout=15)
    print(">>> Secrets & Upload config synced cleanly to VM.")
    return True


def sync_env_to_vm(vm: dict) -> bool:
    """Sync the current local env file before starting a VM build or artifact operation."""
    candidates = (REPO_ROOT / ".env", Path.cwd() / ".env", Path.home() / ".build_env")
    env_file = next((path for path in candidates if path.is_file()), None)
    if env_file is None:
        print(">>> No local .env or ~/.build_env found; leaving the VM's existing ~/.build_env unchanged.")
        return True
    from cli.infra.vm import ensure_vm_online
    if not ensure_vm_online(vm):
        print(f">>> Error: VM '{vm.get('instance', 'VM')}' is not reachable.")
        return False
    print(f">>> Syncing environment to VM before operation ({env_file.name})...", flush=True)
    return upload_env_file(vm, str(env_file))


def upload_sf_key(vm: dict, key_path: str = "") -> bool:
    resolved_path = key_path or os.environ.get("SF_KEY_PATH", "").strip() or "~/.ssh/sf_key"
    key = Path(resolved_path).expanduser()
    if not key.is_file():
        print(f">>> Error: SourceForge SSH key not found at {key}")
        return False
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False

    print(f">>> Pushing {key.name} to ~/.ssh/sf_key on {vm['instance']}...")
    vm_exec(vm, "mkdir -p ~/.ssh && chmod 700 ~/.ssh", check=False, timeout=15)
    res = vm_push(vm, [key], "~/.ssh/sf_key")
    if res.returncode != 0:
        print((res.stderr or res.stdout or "").strip())
        return False
    vm_exec(vm, "chmod 600 ~/.ssh/sf_key", check=False, timeout=15)
    print(">>> SourceForge SSH key deployed successfully.")
    return True


def sync_sf_key_to_vm(vm: dict) -> bool:
    """Ensure SourceForge SSH key (~/.ssh/sf_key) is present and up-to-date on VM when needed."""
    if not is_vm_running(vm):
        return False
    import hashlib

    raw_b64 = os.environ.get("SF_KEY", "").strip()
    if raw_b64:
        try:
            key_bytes = base64.b64decode(raw_b64)
            digest = hashlib.sha256(key_bytes).hexdigest()
            chk = vm_exec(
                vm,
                "sha256sum ~/.ssh/sf_key 2>/dev/null | awk '{print $1}'",
                check=False,
                timeout=15,
            )
            if (chk.stdout or "").strip() == digest:
                return True
            cmd = (
                "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
                f"printf '%s' {shlex.quote(raw_b64)} | base64 -d > ~/.ssh/sf_key && chmod 600 ~/.ssh/sf_key"
            )
            return vm_exec(vm, cmd, check=False, timeout=20).returncode == 0
        except Exception:
            pass

    candidates: list[Path] = []
    env_path = os.environ.get("SF_KEY_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.extend([Path.home() / ".ssh" / "sf_key", Path.home() / ".ssh" / "sourceforge_key"])
    key = next((c for c in candidates if c.is_file() and c.stat().st_size > 0), None)
    if key is None:
        print(">>> [WARN] Local SourceForge SSH key not found; VM will use any existing ~/.ssh/sf_key.", flush=True)
        return False

    digest = hashlib.sha256(key.read_bytes()).hexdigest()
    chk = vm_exec(
        vm,
        "sha256sum ~/.ssh/sf_key 2>/dev/null | awk '{print $1}'",
        check=False,
        timeout=15,
    )
    if (chk.stdout or "").strip() == digest:
        return True
    print(f">>> Syncing SourceForge SSH key ({key.name} -> ~/.ssh/sf_key) to VM...", flush=True)
    return upload_sf_key(vm, str(key))


def get_git_identity(vm: dict) -> tuple[str, str]:
    if not is_vm_running(vm):
        return "", ""
    cmd = (
        "printf '%s\\n%s\\n' "
        "\"$(git config --global --get user.name 2>/dev/null || true)\" "
        "\"$(git config --global --get user.email 2>/dev/null || true)\""
    )
    res = vm_exec(vm, cmd, check=False, timeout=15)
    lines = (res.stdout or "").replace("\r", "").splitlines()
    return (lines[0].strip() if lines else "", lines[1].strip() if len(lines) > 1 else "")


def configure_dummy_git(vm: dict, name: str = "", email: str = "") -> bool:
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False
    name = (name or "").strip() or "Android Builder"
    email = (email or "").strip() or f"builder-{random.randint(1000, 9999)}@android-build.org"

    print(f"\n>>> Setting git identity on {vm['instance']}...")
    cmd = (
        f"git config --global user.name {shlex.quote(name)} && "
        f"git config --global user.email {shlex.quote(email)} && "
        "git config --global color.ui auto"
    )
    res = vm_exec(vm, cmd, check=False, timeout=30)
    if res.returncode != 0:
        print((res.stderr or res.stdout or "").strip())
        return False
    print(f">>> Git identity configured: {name} <{email}>")
    return True


def configure_gitcookies(vm: dict, cookie_data: str) -> bool:
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False
    cookie_data = cookie_data.strip()
    if not cookie_data:
        return False
    res = vm_exec(vm, "touch ~/.gitcookies && chmod 0600 ~/.gitcookies && git config --global http.cookiefile ~/.gitcookies", check=False, timeout=30)
    if res.returncode != 0:
        print(">>> Error configuring git cookiefile setting.")
        return False

    if ">>" in cookie_data or "tee" in cookie_data:
        res = vm_exec(vm, cookie_data, check=False, timeout=30)
    else:
        b64 = base64.b64encode(cookie_data.encode()).decode()
        res = vm_exec(vm, f"printf '%s' '{b64}' | base64 -d >> ~/.gitcookies", check=False, timeout=30)

    if res.returncode == 0:
        print(f"\n>>> Google Source .gitcookies successfully configured on {vm['instance']}!")
        return True
    print(f"\n>>> Failed to save .gitcookies: {res.stderr}")
    return False


def get_vm_timezone(vm: dict) -> tuple[str, str]:
    if not is_vm_running(vm):
        return "Unknown", "Unknown"
    res = vm_exec(
        vm,
        "printf '%s\\n' \"$(timedatectl show -p Timezone --value 2>/dev/null "
        "|| cat /etc/timezone 2>/dev/null || echo Unknown)\" "
        "\"$(date '+%Y-%m-%d %I:%M:%S %p %Z (%z)')\"",
        check=False, timeout=20,
    )
    lines = (res.stdout or "").replace("\r", "").splitlines()
    return (lines[0].strip() if lines else "Unknown") or "Unknown", (lines[1].strip() if len(lines) > 1 else "Unknown") or "Unknown"


def normalize_timezone(tz: str) -> str:
    aliases = load_config("vm_preset").get("tz_aliases", {})
    return aliases.get((tz or "").strip().lower(), (tz or "").strip())


def set_vm_timezone(vm: dict, tz: str = "") -> bool:
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False
    target = normalize_timezone(tz or default_timezone())
    if not target:
        print(">>> Error: No timezone specified.")
        return False

    print(f"\n>>> Setting VM timezone to {target}...")
    quoted = shlex.quote(target)
    cmd = (
        f"if sudo timedatectl set-timezone {quoted} 2>/dev/null; then echo SUCCESS; "
        f"elif [ -f '/usr/share/zoneinfo/'{quoted} ]; then "
        f"sudo ln -sf '/usr/share/zoneinfo/'{quoted} /etc/localtime && "
        f"printf '%s\\n' {quoted} | sudo tee /etc/timezone >/dev/null && echo SUCCESS; "
        "else echo INVALID; fi"
    )
    res = vm_exec(vm, cmd, check=False, timeout=45)
    output = (res.stdout or "").replace("\r", "").strip()
    if "INVALID" in output:
        print(f">>> Error: Timezone '{target}' was not recognized on the VM.")
        return False
    if res.returncode != 0:
        print((res.stderr or res.stdout or "").strip())
        return False

    new_tz, new_time = get_vm_timezone(vm)
    print(f">>> Timezone changed: {new_tz} ({new_time})")
    return True


def get_watchdog_status(vm: dict) -> str:
    if not is_vm_running(vm):
        return "VM is offline."
    res = vm_exec(
        vm,
        "if [ -f /run/idle_watchdog.status ]; then echo -n 'Current Status: '; cat /run/idle_watchdog.status; fi; "
        "echo; echo 'Service Info:'; systemctl status idle-shutdown.service --no-pager 2>&1 | head -n 12 || true",
        check=False, timeout=30,
    )
    return (res.stdout or "").replace("\r", "").strip()


def deploy_watchdog(vm: dict) -> bool:
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False
    from cli.infra.runner import deploy_watchdog as _deploy
    return _deploy(vm)


def setup_environment(vm: dict) -> bool:
    """Install Android build packages, ccache, watchdog and tmux UI on the VM."""
    from cli.infra.vm import ensure_vm_online
    if not ensure_vm_online(vm):
        return False
    print(f"\n>>> Setting up build environment on VM '{vm['instance']}'...")

    local_assets = [
        REPO_ROOT / "scripts" / "setup_host.sh",
        REPO_ROOT / "scripts" / "upload.py",
        REPO_ROOT / "scripts" / "idle_watchdog.sh",
        REPO_ROOT / "scripts" / "host" / "vm_net_speed.sh",
        REPO_ROOT / "scripts" / "host" / "tmux.conf",
        REPO_ROOT / "configs" / "vm_preset.json",
    ]
    missing = [str(p) for p in local_assets if not p.is_file()]
    if missing:
        print(f">>> Error: Missing local host setup script(s): {', '.join(missing)}")
        return False
    print(">>> Running host setup script on VM (streaming live progress)...\n", flush=True)
    print(">>> Syncing host setup scripts to VM...", flush=True)
    push = vm_push(vm, local_assets, "~/")
    if push.returncode != 0:
        print(f">>> Error: Failed to copy host setup scripts to VM: {(push.stderr or push.stdout or '').strip()}")
        return False
    rc = vm_exec_stream(
        vm,
        "chmod +x ~/setup_host.sh ~/upload.py ~/idle_watchdog.sh ~/vm_net_speed.sh && bash ~/setup_host.sh",
        timeout=900,
    )

    if rc != 0:
        print(f"\n>>> Host setup error (exit {rc}).")
        return False

    print("\n>>> VM Host Environment setup complete.")
    return True

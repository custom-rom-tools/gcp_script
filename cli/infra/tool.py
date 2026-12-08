"""VM Setup Tools Backend: Host setup, keys, env, timezone, gitcookies, watchdog."""

from __future__ import annotations

import base64
import random
import shlex
from pathlib import Path

from cli.infra.gcloud import REPO_ROOT
from cli.infra.ssh import is_vm_running, vm_exec, vm_push

TZ_ALIASES = {
    "ist": "Asia/Kolkata", "india": "Asia/Kolkata", "kolkata": "Asia/Kolkata", "calcutta": "Asia/Kolkata",
    "utc": "UTC", "gmt": "UTC", "est": "America/New_York", "edt": "America/New_York",
    "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "cet": "Europe/Berlin",
    "cest": "Europe/Berlin", "bst": "Europe/London", "london": "Europe/London",
    "uk": "Europe/London", "jst": "Asia/Tokyo", "tokyo": "Asia/Tokyo", "japan": "Asia/Tokyo",
    "sgt": "Asia/Singapore", "singapore": "Asia/Singapore",
}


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
        print((res.stderr or res.stdout or "").strip())
        return False
    vm_exec(vm, "chmod 600 ~/.build_env && sed -i 's/\\r$//' ~/.build_env", check=False, timeout=15)
    print(">>> Secrets & Upload config synced cleanly to VM.")
    return True


def upload_sf_key(vm: dict, key_path: str = "~/.ssh/sf_key") -> bool:
    key = Path(key_path).expanduser()
    if not key.is_file() and key_path == "~/.ssh/sf_key":
        legacy = Path("~/.ssh/crave_sf").expanduser()
        if legacy.is_file():
            key = legacy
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
        "\"$(date '+%Y-%m-%d %H:%M:%S %Z (%z)')\"",
        check=False, timeout=20,
    )
    lines = (res.stdout or "").replace("\r", "").splitlines()
    return (lines[0].strip() if lines else "Unknown") or "Unknown", (lines[1].strip() if len(lines) > 1 else "Unknown") or "Unknown"


def normalize_timezone(tz: str) -> str:
    return TZ_ALIASES.get((tz or "").strip().lower(), (tz or "").strip())


def set_vm_timezone(vm: dict, tz: str = "Asia/Kolkata") -> bool:
    if not is_vm_running(vm):
        print(">>> Error: Target VM is offline.")
        return False
    target = normalize_timezone(tz)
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


def _github_fallback_cmd() -> str:
    base = "https://raw.githubusercontent.com/custom-rom-tools/gcp_script/main/scripts"
    return (
        f"curl -fsSL {base}/setup_host.sh -o ~/setup_host.sh && "
        f"curl -fsSL {base}/upload.py -o ~/upload.py && "
        f"curl -fsSL {base}/idle_watchdog.sh -o ~/idle_watchdog.sh && "
        f"curl -fsSL {base}/host/vm_net_speed.sh -o ~/vm_net_speed.sh && "
        f"curl -fsSL {base}/host/tmux.conf -o ~/tmux.conf && "
        "chmod +x ~/setup_host.sh ~/upload.py ~/idle_watchdog.sh ~/vm_net_speed.sh && bash ~/setup_host.sh"
    )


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
    ]
    if all(p.is_file() for p in local_assets):
        print(">>> Syncing host setup scripts to VM...")
        push = vm_push(vm, local_assets, "~/")
        if push.returncode == 0:
            res = vm_exec(
                vm,
                "chmod +x ~/setup_host.sh ~/upload.py ~/idle_watchdog.sh ~/vm_net_speed.sh && bash ~/setup_host.sh",
                check=False, timeout=900,
            )
        else:
            res = vm_exec(vm, _github_fallback_cmd(), check=False, timeout=900)
    else:
        res = vm_exec(vm, _github_fallback_cmd(), check=False, timeout=900)

    if res.stdout:
        print(res.stdout)
    if res.returncode != 0:
        print(f">>> Host setup error (exit {res.returncode}):\n{res.stderr}")
        return False

    print(">>> VM Host Environment setup complete.")
    return True

"""Low-latency SSH/SCP multiplexing, terminal restoration, and readiness checks."""

from __future__ import annotations

import getpass
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Iterable

from cli.infra.gcloud import (
    check_gcloud_auth,
    gcloud_scope,
    invalidate_vm_cache,
    ip_cache_path,
    read_cache_json,
    run_gcloud,
    state_cache_path,
    write_cache_json,
)

SSH_KEY = Path.home() / ".ssh" / "google_compute_engine"
SSH_SOCK = "/tmp/gcp_rom_ssh_%h_%p_%r"
_SSH_USER_CACHE: dict[str, str] = {}


def restore_terminal_state() -> None:
    """Restore local terminal sane state and disable xterm mouse reporting."""
    try:
        subprocess.run("stty sane", shell=True, capture_output=True)
    except Exception:
        pass
    print(
        "\033[?9l\033[?1000l\033[?1001l\033[?1002l\033[?1003l"
        "\033[?1005l\033[?1006l\033[?1015l\033[?1016l\033[?1049l\033[0m",
        end="",
        flush=True,
    )


def check_ssh_port(ip: str, timeout: float = 0.3) -> bool:
    if not ip:
        return False
    try:
        with socket.create_connection((ip, 22), timeout=timeout):
            return True
    except OSError:
        return False


def get_vm_state(vm: dict, refresh: bool = False) -> tuple[str, str]:
    """Return (status, external_ip) using cached state and fast TCP probe."""
    now = time.time()
    state_path = state_cache_path(vm)
    ip_path = ip_cache_path(vm)

    if not refresh:
        cached = read_cache_json(state_path, None)
        if cached:
            cached_status = str(cached.get("status", "UNKNOWN"))
            cached_ip = str(cached.get("ip", ""))
            age = now - float(cached.get("ts", 0))
            if cached_status == "RUNNING" and cached_ip:
                if age < 30.0:
                    return "RUNNING", cached_ip
                if check_ssh_port(cached_ip, timeout=0.25):
                    write_cache_json(state_path, {"status": "RUNNING", "ip": cached_ip, "ts": now})
                    return "RUNNING", cached_ip
            elif cached_status in ("TERMINATED", "STOPPED", "SUSPENDED") and age < 90.0:
                return cached_status, ""
            elif age < 60.0:
                return cached_status, cached_ip

    args = [
        "compute", "instances", "describe", vm["instance"],
        f"--zone={vm['zone']}",
        "--format=csv[no-heading](status,networkInterfaces[0].accessConfigs[0].natIP)",
    ] + gcloud_scope(vm)
    status, ip = "UNKNOWN", ""
    try:
        res = run_gcloud(args, check=False, timeout=30)
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            status = parts[0] or "UNKNOWN"
            ip = parts[1] if len(parts) > 1 else ""
    except Exception:
        pass

    if status == "RUNNING" and ip:
        try:
            ip_path.write_text(ip, encoding="utf-8")
        except OSError:
            pass
    else:
        try:
            ip_path.unlink()
        except OSError:
            pass
    write_cache_json(state_path, {"status": status, "ip": ip, "ts": now})
    return status, ip


def is_vm_running(vm: dict) -> bool:
    return get_vm_state(vm)[0] == "RUNNING"


def get_vm_ip(vm: dict) -> str:
    status, ip = get_vm_state(vm)
    if status == "RUNNING" and ip:
        return ip
    try:
        cached_ip = ip_cache_path(vm).read_text(encoding="utf-8").strip()
    except OSError:
        cached_ip = ""
    return cached_ip if cached_ip and check_ssh_port(cached_ip) else ""


def _ssh_identity_available() -> bool:
    return SSH_KEY.is_file()


def _ssh_user(vm: dict | None = None) -> str:
    vm_name = vm.get("instance", "") if vm else ""
    if vm_name and vm_name in _SSH_USER_CACHE:
        return _SSH_USER_CACHE[vm_name]

    if vm and vm.get("instance") and vm.get("zone"):
        try:
            res = run_gcloud(
                ["compute", "ssh", vm["instance"], f"--zone={vm['zone']}", "--dry-run"] + gcloud_scope(vm),
                check=False, timeout=8,
            )
            if res.returncode == 0 and res.stdout:
                match = re.search(r"\b([a-zA-Z0-9_\.\-]+)@[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", res.stdout)
                if match:
                    detected = match.group(1)
                    _SSH_USER_CACHE[vm_name] = detected
                    return detected
        except Exception:
            pass

    account = check_gcloud_auth() or (vm.get("account") if vm else "")
    if account and "@" in account:
        detected = account.replace("@", "_").replace(".", "_")
        if vm_name:
            _SSH_USER_CACHE[vm_name] = detected
        return detected

    fallback = os.environ.get("USER") or getpass.getuser()
    if vm_name:
        _SSH_USER_CACHE[vm_name] = fallback
    return fallback


def _ssh_opts(batch_mode: bool = True) -> list[str]:
    opts = [
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={SSH_SOCK}",
        "-o", "ControlPersist=15m",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=3",
        "-i", str(SSH_KEY),
    ]
    if batch_mode:
        opts += ["-o", "BatchMode=yes"]
    return opts


def vm_exec(vm: dict, cmd_str: str, check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess:
    """Run a non-interactive command on the VM with automatic gcloud fallback."""
    ip = get_vm_ip(vm)
    user = _ssh_user(vm)
    if ip and _ssh_identity_available():
        cmd = ["ssh", *_ssh_opts(), f"{user}@{ip}", cmd_str]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
            if res.returncode == 0:
                return res
            err_out = (res.stderr or "").lower()
            if "permission denied" in err_out or "connection refused" in err_out or res.returncode == 255:
                pass
            else:
                if check and res.returncode != 0:
                    raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
                return res
        except subprocess.TimeoutExpired:
            if check:
                raise

    gcloud_cmd = [
        "gcloud", "compute", "ssh", vm["instance"],
        f"--zone={vm['zone']}",
        f"--command={cmd_str}",
    ] + gcloud_scope(vm)
    try:
        return subprocess.run(gcloud_cmd, capture_output=True, text=True, check=check, timeout=timeout)
    except subprocess.TimeoutExpired:
        if not check:
            return subprocess.CompletedProcess(
                args=gcloud_cmd, returncode=124, stdout="", stderr=f"Command timed out after {timeout}s"
            )
        raise


def vm_exec_stream(vm: dict, cmd_str: str, timeout: int | None = None) -> int:
    """Run a non-interactive VM command while streaming live stdout/stderr to the terminal."""
    ip = get_vm_ip(vm)
    user = _ssh_user(vm)
    if ip and _ssh_identity_available():
        cmd = ["ssh", *_ssh_opts(), f"{user}@{ip}", cmd_str]
        try:
            res = subprocess.run(cmd, check=False, timeout=timeout)
            if res.returncode != 255:
                return res.returncode
        except subprocess.TimeoutExpired:
            return 124

    gcloud_cmd = [
        "gcloud", "compute", "ssh", vm["instance"],
        f"--zone={vm['zone']}",
        f"--command={cmd_str}",
    ] + gcloud_scope(vm)
    try:
        return subprocess.run(gcloud_cmd, check=False, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return 124


def vm_exec_tty(vm: dict, cmd_str: str = "bash -l") -> int:
    """Run an interactive PTY command on the VM and restore the local terminal."""
    ip = get_vm_ip(vm)
    user = _ssh_user(vm)
    try:
        if ip and _ssh_identity_available():
            res = subprocess.run(["ssh", "-t", *_ssh_opts(batch_mode=False), f"{user}@{ip}", cmd_str])
            if res.returncode == 0:
                return 0
            if res.returncode != 255:
                return res.returncode
        gcloud_cmd = ["gcloud", "compute", "ssh", vm["instance"], f"--zone={vm['zone']}"] + gcloud_scope(vm) + ["--", "-t", cmd_str]
        return subprocess.run(gcloud_cmd).returncode
    finally:
        restore_terminal_state()


def vm_push(vm: dict, local_paths: Iterable[str | Path], remote_dir: str, recursive: bool = False) -> subprocess.CompletedProcess:
    """Copy local file(s) to the VM with automatic gcloud fallback."""
    paths = [str(p) for p in local_paths]
    ip = get_vm_ip(vm)
    user = _ssh_user(vm)
    if ip and _ssh_identity_available():
        cmd = ["scp", *([] if not recursive else ["-r"]), *_ssh_opts(), *paths, f"{user}@{ip}:{remote_dir}"]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return res
    gcloud_cmd = ["gcloud", "compute", "scp"]
    if recursive:
        gcloud_cmd.append("--recurse")
    gcloud_cmd += paths + [f"{vm['instance']}:{remote_dir}"] + gcloud_scope(vm) + [f"--zone={vm['zone']}"]
    return subprocess.run(gcloud_cmd, capture_output=True, text=True, check=False)


def vm_pull(vm: dict, remote_paths: Iterable[str], local_dir: str, recursive: bool = False) -> subprocess.CompletedProcess:
    """Copy remote file(s) to a local directory with automatic gcloud fallback."""
    paths = list(remote_paths)
    ip = get_vm_ip(vm)
    user = _ssh_user(vm)
    if ip and _ssh_identity_available():
        sources = [f"{user}@{ip}:{p}" for p in paths]
        cmd = ["scp", *([] if not recursive else ["-r"]), *_ssh_opts(), *sources, local_dir]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return res
    sources = [f"{vm['instance']}:{p}" for p in paths]
    gcloud_cmd = ["gcloud", "compute", "scp"]
    if recursive:
        gcloud_cmd.append("--recurse")
    gcloud_cmd += sources + [local_dir, f"--zone={vm['zone']}"] + gcloud_scope(vm)
    return subprocess.run(gcloud_cmd, capture_output=True, text=True, check=False)


def diagnose_ssh_failure(vm: dict, elapsed: int) -> bool:
    status, ip = get_vm_state(vm)
    print("\n" + "=" * 65)
    print(f">>> SSH did not become ready after {elapsed}s")
    print(f"    Instance state : {status or 'UNKNOWN'}")
    print(f"    Instance IP    : {ip or '(none)'}")
    if status != "RUNNING":
        print("    The VM is not RUNNING, so sshd cannot accept connections.")
        print("=" * 65)
        return False
    if not ip:
        print("    The VM has no external IP yet. Wait a few seconds and retry.")
        print("=" * 65)
        return False
    if not check_ssh_port(ip):
        print("    TCP port 22    : closed")
        print("    sshd is not listening yet (still booting) or port 22 is blocked.")
        print(
            f"      gcloud compute instances get-serial-port-output {vm['instance']} "
            f"--zone={vm['zone']} --project={vm.get('project', '')} | tail -40"
        )
        print("=" * 65)
        return False

    probe = subprocess.run(
        [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-i", str(SSH_KEY), f"{_ssh_user(vm)}@{ip}", "true",
        ],
        capture_output=True, text=True,
    )
    print("    TCP port 22    : open")
    print(f"    SSH result     : {(probe.stderr or probe.stdout or 'unknown').strip()} (exit {probe.returncode})")
    if "Permission denied" in (probe.stderr or ""):
        print("    The guest rejected the SSH key (often caused by full boot disk).")
    print("=" * 65)
    return False


def _post_ssh_health_check(vm: dict) -> None:
    try:
        vm_exec(
            vm,
            "sudo systemctl is-active --quiet idle-shutdown.service || "
            "(sudo systemctl daemon-reload && sudo systemctl enable --now idle-shutdown.service "
            "&& sudo systemctl restart idle-shutdown.service) 2>/dev/null || true",
            check=False, timeout=20,
        )
        res = vm_exec(vm, "df -Pm / | awk 'NR==2{print $4}'", check=False, timeout=10)
        digits = re.sub(r"[^0-9]", "", res.stdout or "")
        if digits and int(digits) < 4096:
            print(f">>> WARNING: only {digits}MB free on the VM boot disk.")
            print("    Run 'ccache -C' or grow the boot disk before building.")
    except Exception:
        pass


def wait_for_ssh(vm: dict, timeout: int = 180) -> bool:
    """Wait until the VM accepts SSH, reporting progress."""
    print(f">>> Waiting for SSH service to become ready (up to {timeout}s)...")
    invalidate_vm_cache(vm)
    start = time.monotonic()
    while True:
        elapsed = int(time.monotonic() - start)
        status, ip = get_vm_state(vm)
        if status == "RUNNING" and ip:
            try:
                if vm_exec(vm, "true", check=False, timeout=8).returncode == 0:
                    print(f"\n>>> SSH connection established ({elapsed}s).")
                    _post_ssh_health_check(vm)
                    return True
            except subprocess.TimeoutExpired:
                pass
        if elapsed >= timeout:
            print()
            return diagnose_ssh_failure(vm, timeout)
        port_state = "open" if ip and check_ssh_port(ip) else "waiting"
        print(f"\r    ... {elapsed:3d}s  VM:{status or 'UNKNOWN':<10}  SSH:{port_state}", end="", flush=True)
        time.sleep(2)

"""Remote Build Dispatch Service (tmux wrapper, workspace sync, and live attach)."""

from __future__ import annotations

import base64
import json
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from cli.infra.disk import ensure_disk_attached, resolve_build_disk
from cli.infra.gcloud import REPO_ROOT
from cli.infra.ssh import get_vm_state, vm_exec, vm_exec_tty, vm_push
from cli.infra.vm import ensure_running, ensure_vm_online
from shared.config import get_display_name, get_work_folder

REMOTE_FARM = "~/.gcp_farm"
_HOST_DIR = REPO_ROOT / "scripts" / "host"


def _read_host_asset(filename: str) -> str:
    path = _HOST_DIR / filename
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _format_display_name(name: str) -> str:
    n = name.strip()
    low = n.lower()
    if low == "all":
        return "All ROMs & Recovery"
    for cfg in ("rom", "recovery", "kernel", "port", "oem_port"):
        disp = get_display_name(cfg, n, default="")
        if disp:
            return disp
    return n.upper()


def net_speed_setup_cmd() -> str:
    """Shell snippet installing vm_net_speed.sh V5 and tmux V17 styling on VM."""
    net_b64 = base64.b64encode(_read_host_asset("vm_net_speed.sh").encode()).decode()
    tmux_b64 = base64.b64encode(_read_host_asset("tmux.conf").encode()).decode()
    return f"""if ! grep -q 'GCP-NET-SPEED-V5' /usr/local/bin/vm_net_speed.sh 2>/dev/null; then
  printf '%s' '{net_b64}' | base64 -d | sudo tee /usr/local/bin/vm_net_speed.sh >/dev/null && sudo chmod +x /usr/local/bin/vm_net_speed.sh
fi
if ! grep -q 'GCP-TMUX-STYLE-V17' /etc/tmux.conf 2>/dev/null; then
  sudo touch /etc/tmux.conf 2>/dev/null || true
  sudo sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  printf '%s' '{tmux_b64}' | base64 -d | sudo tee -a /etc/tmux.conf >/dev/null 2>&1 || true
fi
tmux source-file /etc/tmux.conf 2>/dev/null || true
for opt in "mouse on" "mode-style bg=colour214,fg=colour232,bold" "history-limit 50000" "status-interval 1" "status-style bg=colour235,fg=colour252" "status-left-length 65" "status-right-length 180"; do
  tmux set-option -t rom-build $opt 2>/dev/null || true
done
tmux set-window-option -t rom-build window-status-current-format '' 2>/dev/null || true
tmux set-window-option -t rom-build window-status-format '' 2>/dev/null || true
tmux set-option -t rom-build status-left '#[bg=colour39,fg=colour232,bold] #{{?@build_icon,#{{@build_icon}},⚙}} #{{?@build_label,#{{@build_label}},BUILD}} #[bg=colour238,fg=colour255,bold] #{{?@build_detail,#{{@build_detail}},#W}} #[bg=colour235] ' 2>/dev/null || true
tmux set-option -t rom-build status-right '#[fg=colour245]Detach #[fg=colour82,bold]Ctrl+b d #[fg=colour242]| #(/usr/local/bin/vm_net_speed.sh --tmux) #[fg=colour242]| #[fg=colour117]#h #[fg=colour252]%H:%M %d-%b ' 2>/dev/null || true
"""


def attach_tmux_session(vm: dict) -> int:
    """Attach to the live build session, installing tmux styling first."""
    return vm_exec_tty(vm, "stty -ixon -ixoff 2>/dev/null || true\n" + net_speed_setup_cmd() + "\ntmux attach-session -t rom-build || tmux ls")


def check_build_slot(vm: dict) -> bool:
    """Refuse to replace an already running remote build."""
    state, _ = get_vm_state(vm)
    if state in ("TERMINATED", "STOPPED", "SUSPENDED"):
        return True
    if state != "RUNNING":
        print(f"[ERROR] Could not verify the GCP VM state ({state}); refusing to start another build.")
        return False

    cmd = r"""
active=$(ps -eo pid=,etime=,args= | grep -E "[g]cp_build_script|[s]oong_ui .*--build-mode|[/]build/soong/bin/m .*(recoveryimage|otapackage|bacon|droid|bootimage|dtboimage|halium-boot|hybris-boot|hybris-hal|systemimage|vendorimage|odmimage)|[r]epo sync|[n]inja|[c]kati|payload-dumper-go" || true)
if [ -e /run/gcp-build-active ]; then
    active="$active
Build activity marker: /run/gcp-build-active"
fi
if [ -n "$active" ]; then
    echo BUILD_ALREADY_RUNNING
    echo "$active"
    for f in /mnt/rom/build.status /mnt/recovery/build.status /mnt/kernel/build.status /mnt/port/build.status /mnt/port-rom/build.status; do
        [ -f "$f" ] && echo "$f: $(cat "$f")"
    done
else
    echo BUILD_SLOT_FREE
fi
"""
    res = vm_exec(vm, cmd, check=False, timeout=45)
    output = (res.stdout or "") + (res.stderr or "")
    if res.returncode != 0 or "BUILD_SLOT_FREE" not in output:
        if "BUILD_ALREADY_RUNNING" in output:
            print("[ERROR] A build is already running on the GCP VM. Refusing to replace it.")
            for line in output.splitlines():
                if line.strip() and line.strip() != "BUILD_ALREADY_RUNNING":
                    print(f"  {line}")
        else:
            print("[ERROR] Could not check whether a build is already running.")
            if output.strip():
                print(output.strip())
        return False
    return True


def sync_build_tools_to_vm(vm: dict) -> bool:
    """Sync scripts/, configs/, patches/, and shared/ into ~/.gcp_farm."""
    print(">>> Syncing build tools and configs to VM...", end="", flush=True)
    vm_exec(
        vm,
        f"mkdir -p {REMOTE_FARM} && rm -rf {REMOTE_FARM}/scripts {REMOTE_FARM}/configs {REMOTE_FARM}/patches {REMOTE_FARM}/shared",
        check=False, timeout=30,
    )
    ok = True
    for folder in ("scripts", "configs", "patches", "shared"):
        local = REPO_ROOT / folder
        if local.is_dir():
            res = vm_push(vm, [local], f"{REMOTE_FARM}/", recursive=True)
            if res.returncode != 0:
                ok = False
                print(f"\n>>> Warning: could not sync {folder}: {(res.stderr or res.stdout).strip()}")

    for script_name in ("upload.py", "clean.py"):
        local_f = REPO_ROOT / "scripts" / script_name
        if local_f.is_file():
            vm_push(vm, [local_f], f"~/{script_name}")

    print(" Done." if ok else " Partial.", flush=True)
    return ok


def deploy_watchdog(vm: dict) -> bool:
    """Upload idle_watchdog.sh and install/restart its systemd unit."""
    if not ensure_vm_online(vm):
        return False
    script = REPO_ROOT / "scripts" / "idle_watchdog.sh"
    if script.is_file():
        print(">>> Updating idle-shutdown watchdog...", end="", flush=True)
        res = vm_push(vm, [script], "/tmp/idle_watchdog.sh")
        if res.returncode == 0:
            vm_exec(vm, "sudo mv /tmp/idle_watchdog.sh /usr/local/bin/idle_watchdog.sh && sudo chmod +x /usr/local/bin/idle_watchdog.sh", check=False, timeout=30)
        print(" Done.", flush=True)

    unit = """[Unit]
Description=GCP Build Farm Auto-Idle Shutdown Watchdog (30 min)
After=network.target

[Service]
Type=simple
ExecStart=/usr/local/bin/idle_watchdog.sh
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    unit_b64 = base64.b64encode(unit.encode()).decode()
    res = vm_exec(
        vm,
        f"printf '%s' '{unit_b64}' | base64 -d | sudo tee /etc/systemd/system/idle-shutdown.service >/dev/null "
        "&& sudo systemctl daemon-reload && sudo systemctl enable --now idle-shutdown.service "
        "&& sudo systemctl restart idle-shutdown.service",
        check=False, timeout=60,
    )
    if res.returncode == 0:
        print(">>> Auto-Idle Shutdown Watchdog successfully active (30 min threshold).")
        return True
    print(f">>> Warning: could not enable watchdog: {(res.stderr or res.stdout).strip()}")
    return False


def ensure_and_report_swap(vm: dict, mount_point: str) -> None:
    print(">>> Checking and activating swap memory...", end="", flush=True)
    q_mp = shlex.quote(mount_point)
    cmd = (
        f"for sw in {q_mp}/swapfile /swapfile; do "
        "if [ -f \"$sw\" ] && ! grep -q \"$sw\" /proc/swaps 2>/dev/null; then "
        "sudo chmod 600 \"$sw\" 2>/dev/null || true; "
        "sudo swapon \"$sw\" 2>/dev/null || { sudo mkswap \"$sw\" 2>/dev/null && sudo swapon \"$sw\" 2>/dev/null; } || true; "
        "fi; done; "
        "swapon --show=NAME,SIZE --noheadings 2>/dev/null"
    )
    res = vm_exec(vm, cmd, check=False, timeout=20)
    print(" Done.", flush=True)
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if lines:
        summary = ", ".join(f"{parts[1]} ({parts[0]})" if len(parts := ln.split()) >= 2 else ln for ln in lines)
        print(f">>> Swap Memory successfully active: {summary}")
    else:
        print(">>> Swap Memory: No swapfile active (pure RAM mode).")


def _runner_script(command: str, branch: str, mount_point: str, variant: str,
                   sf_upload: bool, gofile_upload: bool, auto_shutdown: bool,
                   build_label: str, win_label: str, device: str,
                   target_label: str = "", detail_label: str = "", target_id: str = "") -> str:
    net_setup = net_speed_setup_cmd()
    q_mp = shlex.quote(mount_point)
    q_status = shlex.quote(f"{mount_point}/build.status")
    q_log = shlex.quote(f"{mount_point}/build.log")
    q_target = shlex.quote(f"{mount_point}/.gcp_build_target")
    marker = f"{target_id}|{target_label}" if target_id else (target_label or branch)

    return f"""#!/usr/bin/env bash
export BUILD_VARIANT={shlex.quote(variant)}
export SF_UPLOAD={'true' if sf_upload else 'false'}
export SKIP_GOFILE={'false' if gofile_upload else 'true'}
export AUTO_SHUTDOWN=false
export WRAPPER_SHUTDOWN={'true' if auto_shutdown else 'false'}
export DEVICE={shlex.quote(device)}
export PYTHONPATH="$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts:${{PYTHONPATH:-}}"
{net_setup}
export CCACHE_MAXSIZE=15G
readonly CCACHE_MAXSIZE 2>/dev/null || true
ccache -M 15G >/dev/null 2>&1 || true
ccache -o max_size=15G >/dev/null 2>&1 || true
BOOT_AVAIL_MB=$(df -Pm / | awk 'NR==2{{print $4}}')
if [ -n "$BOOT_AVAIL_MB" ] && [ "$BOOT_AVAIL_MB" -lt 3072 ] 2>/dev/null; then
    echo ">>> Boot disk only ${{BOOT_AVAIL_MB}}MB free: clearing ccache before build..."
    ccache -C >/dev/null 2>&1 || rm -rf "$HOME/.ccache"
fi
tmux set-option -t rom-build @build_label {shlex.quote(build_label)} 2>/dev/null || true
tmux set-option -t rom-build @build_detail {shlex.quote(detail_label)} 2>/dev/null || true
tmux set-option -t rom-build @build_icon "⚙" 2>/dev/null || true
tmux set-option -t rom-build status-left-length 60 2>/dev/null || true
tmux set-window-option -t rom-build window-status-current-format "" 2>/dev/null || true
tmux set-window-option -t rom-build window-status-format "" 2>/dev/null || true
tmux set-option -t rom-build status-left "#[bg=colour39,fg=colour232,bold] ⚙ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #[bg=colour235] " 2>/dev/null || true
tmux rename-window {shlex.quote(win_label)} 2>/dev/null || true
sudo touch /run/gcp-build-active 2>/dev/null || true
sudo rm -f /run/gcp-build-shutdown-pending 2>/dev/null || true
sudo mkdir -p {q_mp}
sudo chown $(id -u):$(id -g) {q_mp} 2>/dev/null || true
echo {q_mp} | sudo tee {q_mp}/.last_mount >/dev/null 2>&1 || true
echo {shlex.quote(marker)} | sudo tee {q_target} >/dev/null 2>&1 || true
if [ {shlex.quote(branch)} = 'recovery' ] && [ {q_mp} != '/mnt/recovery' ]; then
    sudo mkdir -p {q_mp}/recovery && sudo ln -sfn {q_mp}/recovery /mnt/recovery
fi
if [ {shlex.quote(branch)} = 'kernel' ] && [ {q_mp} != '/mnt/kernel' ]; then
    sudo mkdir -p {q_mp}/kernel && sudo ln -sfn {q_mp}/kernel /mnt/kernel
fi
if [ {shlex.quote(branch)} = 'port' ] && [ {q_mp} != '/mnt/port' ]; then
    sudo mkdir -p {q_mp}/port && sudo ln -sfn {q_mp}/port /mnt/port
fi
if [ {shlex.quote(branch)} = 'port-rom' ] && [ {q_mp} != '/mnt/port-rom' ]; then
    sudo mkdir -p {q_mp}/port-rom && sudo ln -sfn {q_mp}/port-rom /mnt/port-rom
fi
echo "BUILD_STATUS: RUNNING ($BUILD_VARIANT) - $(date)" | sudo tee {q_status} >/dev/null 2>&1 || true

for sw in {q_mp}/swapfile /swapfile; do
    if [ -f "$sw" ] && ! grep -q "$sw" /proc/swaps 2>/dev/null; then
        echo ">>> [SWAP] Activating existing swapfile at $sw in background..."
        sudo chmod 600 "$sw" 2>/dev/null || true
        sudo swapon "$sw" 2>/dev/null || {{ sudo mkswap "$sw" 2>/dev/null && sudo swapon "$sw" 2>/dev/null; }} || true
    fi
done

stty -ixon -ixoff 2>/dev/null || true
stty stop undef 2>/dev/null || true
stty start undef 2>/dev/null || true

BUILD_SCRIPT_TMP="/tmp/gcp_build_script.py"
if [ -s ~/.gcp_farm/scripts/build.py ]; then
    cp ~/.gcp_farm/scripts/build.py "$BUILD_SCRIPT_TMP"
    mkdir -p /tmp/configs /tmp/scripts /tmp/patches /tmp/shared
    cp -r ~/.gcp_farm/configs/* /tmp/configs/ 2>/dev/null || true
    cp -r ~/.gcp_farm/scripts/* /tmp/scripts/ 2>/dev/null || true
    cp -r ~/.gcp_farm/patches/* /tmp/patches/ 2>/dev/null || true
    cp -r ~/.gcp_farm/shared/* /tmp/shared/ 2>/dev/null || true
    BUILD_EXIT=0
else
    echo ">>> [ERROR] Remote build engine ~/.gcp_farm/scripts/build.py is missing" | tee {q_log}
    BUILD_EXIT=1
fi

if [ "$BUILD_EXIT" -eq 0 ]; then
    if [ -f {q_log} ]; then
        mkdir -p {q_mp}/logs 2>/dev/null || true
        cp -f {q_log} {q_mp}/build.log.prev 2>/dev/null || true
        cp -f {q_log} "{q_mp}/logs/build_$(date +%Y%m%d_%H%M%S).log" 2>/dev/null || true
    fi
    if command -v script >/dev/null 2>&1; then
        script -qefc "stdbuf -oL -eL python3 $BUILD_SCRIPT_TMP {command}" {q_log}
        BUILD_EXIT=$?
    else
        set -o pipefail
        stdbuf -oL -eL python3 "$BUILD_SCRIPT_TMP" {command} 2>&1 | tee {q_log}
        BUILD_EXIT=$?
    fi
fi

if [ "$BUILD_EXIT" -eq 0 ]; then
    tmux set-option -t rom-build @build_icon "✓" 2>/dev/null || true
    tmux set-option -t rom-build status-left "#[bg=colour82,fg=colour232,bold] ✓ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #[bg=colour235] " 2>/dev/null || true
    echo "BUILD_STATUS: SUCCESS ($BUILD_VARIANT) - $(date)" > {q_status} 2>/dev/null || true
    [ -f "$HOME/.upload_links.log" ] && sudo cp -f "$HOME/.upload_links.log" "{mount_point}/.upload_links.log" 2>/dev/null || true
    python3 -c '
import os, sys, importlib.util
sys.path.extend([os.path.expanduser("~/.gcp_farm"), os.path.expanduser("~/.gcp_farm/scripts")])
p = os.path.expanduser("~/.gcp_farm/scripts/upload.py")
if not os.path.exists(p): p = os.path.expanduser("~/upload.py")
if os.path.exists(p):
    spec = importlib.util.spec_from_file_location("u", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    log = os.path.expanduser("~/.upload_links.log")
    if os.path.exists(log) and hasattr(mod, "_update_gcp_metadata_links"):
        lines = [l.strip() for l in open(log).readlines() if l.strip()]
        mod._update_gcp_metadata_links(lines)
    if hasattr(mod, "_update_gcp_metadata_build_status"):
        mod._update_gcp_metadata_build_status("SUCCESS ('"$BUILD_VARIANT"') - $(date)")
' 2>/dev/null || true
    echo -e '\\n\\033[1;32m============================================================\\033[0m'
    echo -e '\\033[1;32m [SUCCESS] Build and upload completed successfully!\\033[0m'
    echo -e '\\033[1;32m============================================================\\033[0m'
else
    tmux set-option -t rom-build @build_icon "✗" 2>/dev/null || true
    tmux set-option -t rom-build status-left "#[bg=colour196,fg=colour255,bold] ✗ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #[bg=colour235] " 2>/dev/null || true
    echo "BUILD_STATUS: FAILED (Exit Code $BUILD_EXIT) - $(date)" > {q_status} 2>/dev/null || true
    mkdir -p {q_mp}/logs 2>/dev/null || true
    FAIL_LOG="{q_mp}/logs/build_failed_$(date +%Y%m%d_%H%M%S).log"
    cp -f {q_log} "{q_mp}/build.log.failed" 2>/dev/null || true
    cp -f {q_log} "$FAIL_LOG" 2>/dev/null || true
    echo "FAILED_LOG: {mount_point}/build.log.failed" >> {q_status} 2>/dev/null || true
    echo "FAILED_ARCHIVE: $FAIL_LOG" >> {q_status} 2>/dev/null || true
    [ -f "$HOME/.upload_links.log" ] && sudo cp -f "$HOME/.upload_links.log" "{mount_point}/.upload_links.log" 2>/dev/null || true
    python3 -c '
import os, sys, importlib.util
sys.path.extend([os.path.expanduser("~/.gcp_farm"), os.path.expanduser("~/.gcp_farm/scripts")])
p = os.path.expanduser("~/.gcp_farm/scripts/upload.py")
if not os.path.exists(p): p = os.path.expanduser("~/upload.py")
if os.path.exists(p):
    spec = importlib.util.spec_from_file_location("u", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    log_p = "{mount_point}/build.log"
    root_err = ""
    if os.path.exists(log_p):
        try:
            lines = open(log_p, errors="replace").readlines()[-150:]
            errs = [l.strip() for l in lines if any(k in l.lower() for k in ("failed:", "ninja: build stopped", "error:"))]
            root_err = "\n".join(errs[-8:])
        except Exception:
            pass
    if hasattr(mod, "_update_gcp_metadata_build_status"):
        mod._update_gcp_metadata_build_status("FAILED (Exit Code '"$BUILD_EXIT"') - $(date)", root_err)
' 2>/dev/null || true
    echo -e '\\n\\033[1;31m============================================================\\033[0m'
    echo -e "\\033[1;31m [ERROR] Build stopped or failed with exit code $BUILD_EXIT!\\033[0m"
    echo -e '\\033[1;31m============================================================\\033[0m'
    echo "Full build output is saved at: {mount_point}/build.log"
    echo "A permanent failure copy is saved at: {mount_point}/build.log.failed"
    echo "Historical failure archive is saved at: $FAIL_LOG"
fi

sudo rm -f /run/gcp-build-active 2>/dev/null || true

if [ "$WRAPPER_SHUTDOWN" = 'true' ] && [ "$BUILD_EXIT" -eq 0 ]; then
    sudo rm -f /run/gcp-build-shutdown-pending 2>/dev/null || true
    echo -e '\\n\\033[1;33m>>> Build succeeded! Auto-shutdown requested: Powering off VM in 30 seconds...\\033[0m'
    echo -e '\\033[1;33m>>> Press any key to cancel shutdown and keep session open...\\033[0m'
    if read -t 30 -n 1 -s -r; then
        echo -e '\\n\\033[1;32m>>> Auto-shutdown cancelled by user. Session will remain open.\\033[0m'
        date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true
    else
        echo -e '\\n>>> Powering off now.'
        sudo poweroff || true
        exit 0
    fi
else
    date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true
    echo ""
    if [ "$WRAPPER_SHUTDOWN" = 'true' ] && [ "$BUILD_EXIT" -ne 0 ]; then
        echo -e '\\033[1;33m>>> [NOTICE] Immediate power-off skipped because the build failed.\\033[0m'
    fi
    echo -e '\\033[1;36m>>> VM will remain alive and automatically power off after 30 minutes of idle.\\033[0m'
fi

echo -e '\\n\\033[1;36m============================================================\\033[0m'
echo -e "\\033[1;36m Build session finished (Exit code: $BUILD_EXIT). Session remains open.\\033[0m"
echo -e '\\033[1;36m============================================================\\033[0m'
echo -e '\\nPress [Enter] to enter interactive bash prompt (or Ctrl+B then D to detach)...'
read -t 30 -r || true
exec bash
"""


def _watch_failed_build_log(vm: dict, mount_point: str) -> None:
    status_file = shlex.quote(f"{mount_point}/build.status")
    deadline = time.monotonic() + 36 * 60 * 60
    saw_running = False
    while time.monotonic() < deadline:
        try:
            status = (vm_exec(vm, f"cat {status_file} 2>/dev/null || true", check=False, timeout=10).stdout or "").upper()
            if "BUILD_STATUS: RUNNING" in status:
                saw_running = True
            elif saw_running and "BUILD_STATUS: FAILED" in status:
                from cli.infra.download import auto_download_failed_log
                auto_download_failed_log(vm, mount_point)
                return
            elif saw_running and ("BUILD_STATUS: SUCCESS" in status or "CANCELLED" in status):
                return
        except Exception:
            pass
        time.sleep(3)


def _target_work_folder(target_type: str, name: str, version: str = "") -> str:
    folder = get_work_folder((target_type or "rom").lower(), name, version)
    return Path(folder).name if folder else name.lower()


def _is_same_build_source(
    prev_id: str,
    prev_clean: str,
    target_type: str,
    target_name: str,
    version: str,
    target_work_folder: str,
    dir_list: list[str],
    mount_point: str = "",
    disk_mode: str = "general",
) -> bool:
    t_type, t_name, t_ver = (target_type or "").lower(), (target_name or "").lower(), str(version or "").lower()
    p_clean, p_id = (prev_clean or "").lower(), (prev_id or "").lower()

    if t_name == "all" or "," in t_name or "multi" in t_name or "batch" in t_name:
        return False
    if target_work_folder and target_work_folder in dir_list:
        return True
    tid = f"{t_type}:{t_name}:{t_ver}"
    if p_id and (p_id == tid or tid in p_clean):
        return True

    parts = p_id.split(":") if ":" in p_id else []
    p_type = parts[0] if len(parts) >= 2 else ""
    p_name = parts[1] if len(parts) >= 2 else ""
    p_ver = parts[2] if len(parts) >= 3 else ""

    if p_type and p_name and _target_work_folder(p_type, p_name, p_ver) == target_work_folder and target_work_folder:
        return True
    if (t_type == "kernel" or mount_point == "/mnt/kernel") and (
        p_type == "kernel" or target_work_folder in dir_list or any(k in p_clean for k in ("kernel", "atoll"))
    ):
        return True
    if (t_type == "recovery" or mount_point == "/mnt/recovery") and (
        p_type == "recovery" or any(r in p_clean for r in ("recovery", "ofrp", "fox", "twrp"))
    ):
        return True
    if (t_type == "port" or mount_point == "/mnt/port") and (
        p_type == "port" or any(p in p_clean for p in ("port", "ubuntu", "sailfish", "halium", "hybris"))
    ):
        return True
    if (t_type == "port-rom" or mount_point == "/mnt/port-rom") and (
        p_type == "port-rom" or any(o in p_clean for o in ("port-rom", "oxygenos", "coloros", "realmeui", "hyperos", "oneui"))
    ):
        return True
    if t_name and t_name in p_clean and (not t_ver or t_ver in p_clean or t_type in ("recovery", "port", "port-rom")):
        return True
    if disk_mode not in ("general", "shared-recovery"):
        if not p_id or any(k in p_clean for k in (t_type, t_name, f"aosp-{t_ver}", f"rom a{t_ver}")):
            return True
    return False


def clean_mount_workspace_keep_swap(vm: dict, mount_point: str) -> bool:
    print(f">>> Cleaning build workspaces on {mount_point} (preserving swapfile)...", end="", flush=True)
    q_mp = shlex.quote(mount_point)
    cmd = (
        f"if [ -d {q_mp} ]; then "
        f"for item in {q_mp}/* {q_mp}/.*; do "
        "name=$(basename \"$item\"); "
        "case \"$name\" in "
        ".|..|swapfile|.upload_links.log|logs|build.log|build.status|build.log.*|lost+found|.last_mount|.gcp_build_target) "
        "continue ;; "
        "*) sudo rm -rf \"$item\" 2>/dev/null || true ;; "
        "esac; done; sync; fi"
    )
    ok = vm_exec(vm, cmd, check=False, timeout=60).returncode == 0
    print(" Done." if ok else " Warning: cleanup had non-zero exit.", flush=True)
    return ok


def _check_existing_disk_data(
    vm: dict,
    *,
    target_disk: str,
    mount_point: str,
    branch: str,
    target_label: str,
    target_type: str,
    target_name: str,
    version: str,
    disk_mode: str,
) -> bool:
    if not sys.stdin.isatty():
        return True
    py_code = (
        f"import os, json, shutil\nmp = {repr(mount_point)}\nprev = ''\n"
        "tf = os.path.join(mp, '.gcp_build_target')\n"
        "if os.path.isfile(tf):\n  try: prev = open(tf, encoding='utf-8', errors='ignore').read().strip()\n  except Exception: pass\n"
        "used = ''\n"
        "try:\n  u = shutil.disk_usage(mp); used = f'{u.used/(1024**3):.1f}G / {u.total/(1024**3):.1f}G (Free: {u.free/(1024**3):.1f}G)'\nexcept Exception: pass\n"
        "ign = {'lost+found', '.gcp_build_target', 'swapfile', 'build.log', 'build.status'}\n"
        "try: dirs = [e for e in sorted(os.listdir(mp)) if e not in ign]\nexcept Exception: dirs = []\n"
        "print(json.dumps({'prev': prev, 'used': used, 'dirs': dirs}))\n"
    )
    b64 = base64.b64encode(py_code.encode()).decode()
    out = (vm_exec(vm, f"python3 -c \"$(printf '%s' '{b64}' | base64 -d)\"", check=False, timeout=30).stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except (json.JSONDecodeError, ValueError):
        data = {}

    dir_list: list[str] = data.get("dirs", [])
    if not dir_list:
        return True
    prev_clean = str(data.get("prev", "")).strip()
    prev_id = prev_clean.split("|")[0].strip().lower() if "|" in prev_clean else prev_clean.lower()
    if _is_same_build_source(
        prev_id=prev_id, prev_clean=prev_clean, target_type=target_type, target_name=target_name,
        version=version, target_work_folder=_target_work_folder(target_type, target_name, version),
        dir_list=dir_list, mount_point=mount_point, disk_mode=disk_mode,
    ):
        return True

    display = target_label or branch
    prev_display = prev_clean.split("|")[1].strip() if "|" in prev_clean else prev_clean
    print(f"\n>>> Notice: Storage disk ({target_disk}) at {mount_point} contains existing data!")
    if prev_display and prev_display.lower() != display.lower():
        print(f"    Previous Target : {prev_display} (New: {display})")
    elif display:
        print(f"    Target          : {display}")
    if data.get("used"):
        print(f"    Disk Usage      : {data['used']}")
    print(f"    Top Entries     : {' '.join(dir_list[:6])}")

    try:
        answer = input(f" Clean previous build folders on '{target_disk}' (keeps swapfile) before starting '{display}'? [y/N, default: N, e=abort]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if answer in ("e", "q", "quit", "exit"):
        print(">>> Build cancelled; existing workspace contents were kept.")
        return False
    if answer in ("y", "yes"):
        clean_mount_workspace_keep_swap(vm, mount_point)
    return True


def dispatch_build(
    vm: dict,
    target_type: str,
    name: str,
    version: str = "16",
    device: str = "all",
    variant: str = "userdebug",
    sf_upload: bool = False,
    gofile_upload: bool = True,
    auto_shutdown: bool = True,
    format_disk: bool = False,
    attach_live: bool = True,
    rom_kernel_only: bool = False,
    kernel_flavor: str = "",
    donor_input: str = "",
    base_source: str = "auto",
    permissive: bool = True,
) -> bool:
    """Deploy and launch a build pipeline inside the remote tmux session."""
    target_type = (target_type or "rom").lower()
    if not check_build_slot(vm):
        return False

    if target_type == "recovery":
        resolved, branch = resolve_build_disk(vm, "recovery"), "recovery"
        rom_display = _format_display_name(name)
        target_label, build_label = f"{rom_display} Recovery", "RECOVERY"
        win_label, detail_label = f"{name}_{device}".lower(), f"{name.upper()} • {device.strip().upper()}"
        target_id = f"recovery:{name.lower()}:recovery"
    elif target_type == "kernel":
        resolved, branch = resolve_build_disk(vm, "kernel"), "kernel"
        rom_display = _format_display_name(name)
        flavor_tag = (kernel_flavor or "custom").lower()
        target_label, build_label = f"{rom_display} A{version} Kernel ({flavor_tag})", f"KERNEL A{version}"
        win_label, detail_label = f"kernel-{name}-{version}-{flavor_tag}".lower(), f"{flavor_tag.upper()} • {device.strip().upper()}"
        target_id = f"kernel:{name.lower()}:{version}"
    elif target_type == "port":
        resolved, branch = resolve_build_disk(vm, "port"), "port"
        port_display = _format_display_name(name)
        target_label, build_label = f"{port_display}", "LINUX OS"
        win_label, detail_label = f"port-{name}-{device}".lower(), f"{name.upper()} • {device.strip().upper()}"
        target_id = f"port:{name.lower()}:{version or name.lower()}"
    elif target_type == "port-rom":
        resolved, branch = resolve_build_disk(vm, "port-rom"), "port-rom"
        oem_display = _format_display_name(name)
        target_label, build_label = f"{oem_display} Port", "PORT ROM A16"
        win_label, detail_label = f"oem-{name}-{device}".lower(), f"{name.upper()} • {device.strip().upper()}"
        target_id = f"port-rom:{name.lower()}:16"
    else:
        resolved, branch = resolve_build_disk(vm, version), target_type
        if name.lower() == "all" or "," in name:
            rom_display = "All ROMs" if name.lower() == "all" else "Multi-ROM Batch"
            target_label, build_label = f"{rom_display} A{version}", f"BATCH A{version}"
            win_label, detail_label = f"batch_roms_a{version}".lower(), f"{rom_display} • {device.strip().upper()}"
        else:
            rom_display = _format_display_name(name)
            if rom_kernel_only:
                target_label, build_label = f"{rom_display} Kernel A{version}", f"ROM KERNEL A{version}"
                win_label, detail_label = f"{name}_kernel_{device}".lower(), f"{rom_display} Kernel • {device.strip().upper()}"
            else:
                target_label, build_label = f"{rom_display} ROM A{version}", f"ROM A{version}"
                win_label, detail_label = f"{name}_{device}".lower(), f"{rom_display} • {device.strip().upper()}"
        target_id = f"rom:{name.lower()}:{version}"

    target_disk, mount_point, disk_mode = resolved["disk"], resolved["mount_point"], resolved["mode"]

    print(f"\n>>> Initializing VM and storage ({target_disk} -> {mount_point})...")
    if not ensure_vm_online(vm) or not ensure_running(vm, target_disk, mount_point):
        print(">>> Error: Could not prepare the VM or build disk.")
        return False

    if format_disk:
        clean_mount_workspace_keep_swap(vm, mount_point)

    deploy_watchdog(vm)
    ensure_and_report_swap(vm, mount_point)

    if not _check_existing_disk_data(
        vm, target_disk=target_disk, mount_point=mount_point, branch=branch,
        target_label=target_label, target_type=target_type, target_name=name,
        version=str(version), disk_mode=disk_mode,
    ):
        return False

    sync_build_tools_to_vm(vm)

    if target_type == "kernel":
        args = ["--kernel", name, "--ver", str(version), "--dev", device, "--variant", variant]
        if kernel_flavor:
            args.extend(["--kernel-flavor", kernel_flavor])
    elif target_type == "recovery":
        args = ["--recovery", name, "--dev", device, "--variant", variant]
    elif target_type == "port":
        args = ["--port", name, "--dev", device, "--variant", variant]
    elif target_type == "port-rom":
        args = ["--port-rom", name, "--dev", device, "--variant", variant, "--base", base_source or "auto", "--donor", donor_input or "auto"]
        if not permissive:
            args.append("--enforcing")
    else:
        args = ["--rom", name, "--ver", str(version), "--dev", device, "--variant", variant]
        if rom_kernel_only:
            args.append("--kernel-only")
    args.append("--sf" if sf_upload else "--no-sf")
    args.append("--gofile" if gofile_upload else "--no-gofile")

    runner = _runner_script(
        command=" ".join(shlex.quote(a) for a in args), branch=branch, mount_point=mount_point,
        variant=variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
        auto_shutdown=auto_shutdown, build_label=build_label,
        win_label=win_label, device=device, target_label=target_label,
        detail_label=detail_label, target_id=target_id,
    )
    runner_b64 = base64.b64encode(runner.encode()).decode()

    print(f"\n>>> Starting {build_label} ({name}) in tmux session 'rom-build' on VM...")
    print("Tip: Detach anytime with Ctrl+B then D.\n")

    launch_cmd = (
        "if [ -e /run/gcp-build-active ] || pgrep -x soong_ui >/dev/null 2>&1 || "
        "pgrep -x ninja >/dev/null 2>&1 || pgrep -x ckati >/dev/null 2>&1 || "
        "pgrep -f '^bash /tmp/gcp_build_script[.]sh$' >/dev/null 2>&1; then "
        "echo 'An Android build became active before launch; refusing to replace it.' >&2; exit 1; fi; "
        f"printf '%s' '{runner_b64}' | base64 -d > /tmp/gcp_build_runner.sh && "
        "chmod +x /tmp/gcp_build_runner.sh && "
        "{ tmux kill-session -t rom-build 2>/dev/null || true; } && "
        "tmux new-session -d -s rom-build 'bash /tmp/gcp_build_runner.sh'"
    )
    res = vm_exec(vm, launch_cmd, check=False, timeout=90)
    if res.returncode != 0:
        print("[ERROR] Could not create the remote tmux build session.")
        print((res.stderr or res.stdout or "").strip())
        return False

    threading.Thread(
        target=_watch_failed_build_log, args=(vm, mount_point),
        name="failed-build-log-download", daemon=True,
    ).start()

    print("=" * 65)
    print(f" BUILD STARTED: {name.upper()} {target_type.upper()} ({build_label})")
    print(f" Device: {device} | Variant: {variant} | VM: {vm['instance']} | Mount: {mount_point}")
    print("=" * 65)

    if attach_live:
        stop_watcher = threading.Event()

        def _link_sync_watcher():
            from cli.infra.link import sync_links_from_vm
            while not stop_watcher.is_set():
                stop_watcher.wait(10)
                if stop_watcher.is_set():
                    break
                try:
                    sync_links_from_vm(vm)
                except Exception:
                    pass

        threading.Thread(target=_link_sync_watcher, daemon=True).start()
        print("\nConnecting to live build session in tmux... (Detach: Ctrl+B then D)\n")
        attach_tmux_session(vm)
        stop_watcher.set()

        def _post_detach_cleanup():
            try:
                from cli.infra.link import sync_links_from_vm
                sync_links_from_vm(vm)
            except Exception:
                pass
            try:
                from cli.infra.monitor import collect_build_status, write_metadata_build_status
                b_data = collect_build_status(vm)
                b_status = b_data.get("status", "")
                if b_status and b_status != "NO_BUILD_RECORDED":
                    write_metadata_build_status(vm, b_status, "\n".join(b_data.get("errors", [])))
            except Exception:
                pass

        threading.Thread(target=_post_detach_cleanup, daemon=True).start()
    return True

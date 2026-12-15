"""Remote Build Dispatch Service (tmux wrapper, workspace sync, and live attach)."""

from __future__ import annotations

import base64
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Callable
from uuid import uuid4

from cli.infra.disk import MOUNT_POINTS, ensure_disk_attached, resolve_build_disk
from cli.infra.gcloud import REPO_ROOT
from cli.infra.link import BUILD_RESULT_FILE, cache_upload_links, publish_upload_links, read_build_result
from cli.infra.ssh import VM_SHUTDOWN_STATES, get_vm_state, is_mac_screen_locked, reset_ssh_control_sockets, vm_exec, vm_exec_tty, vm_push, wait_for_ssh_reconnect, wait_while_mac_locked
from cli.infra.vm import ensure_running, ensure_vm_online
from shared.config import get_work_folder, load_config, load_config_tokens

REMOTE_FARM = "~/.gcp_farm"
_HOST_DIR = REPO_ROOT / "scripts" / "host"


def _read_host_asset(filename: str) -> str:
    path = _HOST_DIR / filename
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _configured_build_targets() -> set[str]:
    targets = {"recoveryimage", "otapackage", "bootimage", "dtboimage", "droid"}

    def collect(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"build_target", "build_targets", "optional_targets"}:
                    values = child if isinstance(child, list) else [child]
                    for target in values:
                        targets.update(str(target).split())
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for config_name in ("rom", "recovery", "kernel", "linux", "port_rom"):
        collect(load_config(config_name))
    return {target for target in targets if target}


def _build_process_pattern() -> str:
    target_pattern = "|".join(
        re.escape(target) for target in sorted(_configured_build_targets(), key=len, reverse=True)
    )
    return (
        r"[g]cp_build_script|[s]oong_ui .*--build-mode|[/]build/soong/bin/m .*("
        + target_pattern
        + r")|[r]epo sync|[n]inja|[c]kati|[p]ayload-dumper-go"
    )


def net_speed_setup_cmd() -> str:
    """Shell snippet installing vm_net_speed.sh V5 and simple tmux V23 styling on VM."""
    net_b64 = base64.b64encode(_read_host_asset("vm_net_speed.sh").encode()).decode()
    tmux_b64 = base64.b64encode(_read_host_asset("tmux.conf").encode()).decode()
    return f"""if ! grep -q 'GCP-NET-SPEED-V5' /usr/local/bin/vm_net_speed.sh 2>/dev/null; then
  printf '%s' '{net_b64}' | base64 -d | sudo tee /usr/local/bin/vm_net_speed.sh >/dev/null && sudo chmod +x /usr/local/bin/vm_net_speed.sh
fi
if ! grep -q 'GCP-TMUX-STYLE-V23' /etc/tmux.conf 2>/dev/null; then
  sudo touch /etc/tmux.conf 2>/dev/null || true
  sudo sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  {{ printf '\\n'; printf '%s' '{tmux_b64}' | base64 -d; printf '\\n'; }} | sudo tee -a /etc/tmux.conf >/dev/null 2>&1 || true
  if ! tmux list-sessions >/dev/null 2>&1; then
    tmux kill-server 2>/dev/null || true
  else
    tmux set-option -gu repeat-time 2>/dev/null || true
    tmux set-option -gu focus-events 2>/dev/null || true
    for _t in copy-mode copy-mode-vi; do
      tmux list-keys -T "$_t" 2>/dev/null | awk '/send-keys -H|if-shell|copy-selection-no-clear/{{for(i=1;i<=NF;i++) if($i=="-T" && (i+2)<=NF){{print $(i+2); break}}}}' | while IFS= read -r _k; do
        [ -n "$_k" ] && tmux unbind-key -T "$_t" "$_k" 2>/dev/null || true
      done
      tmux bind-key -T "$_t" Enter send-keys -X copy-selection-and-cancel 2>/dev/null || true
      tmux bind-key -T "$_t" q send-keys -X cancel 2>/dev/null || true
    done
  fi
fi
tmux source-file /etc/tmux.conf 2>/dev/null || true
for opt in "mouse on" "history-limit 20000" "status-interval 3" "status-style bg=colour235,fg=colour252" "status-left-length 95" "status-right-length 180"; do
  tmux set-option -t rom-build $opt 2>/dev/null || true
done
tmux set-option -s escape-time 10 2>/dev/null || true
tmux set-window-option -t rom-build window-status-current-format '' 2>/dev/null || true
tmux set-window-option -t rom-build window-status-format '' 2>/dev/null || true
tmux set-option -t rom-build status-left '#[bg=colour39,fg=colour232,bold] #{{?@build_icon,#{{@build_icon}},⚙}} #{{?@build_label,#{{@build_label}},BUILD}} #[bg=colour238,fg=colour255,bold] #{{?@build_detail,#{{@build_detail}},#W}} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] ' 2>/dev/null || true
tmux set-option -t rom-build status-right '#[fg=colour245]Detach #[fg=colour82,bold]Ctrl+b d #[fg=colour242]| #(/usr/local/bin/vm_net_speed.sh --tmux) #[fg=colour242]| #[fg=colour117]#h #[fg=colour252]%I:%M %p %d-%b ' 2>/dev/null || true
"""


def attach_tmux_session(
    vm: dict,
    on_complete: Callable[[], None] | None = None,
    *,
    op_label: str = "build",
) -> int:
    """Attach to live 'rom-build' tmux session, auto-reconnecting if SSH drops (e.g. Mac sleep)."""
    op_lower = op_label.lower()
    op_cap = op_lower[:1].upper() + op_lower[1:]

    def finish_session(message: str) -> int:
        print(message, flush=True)
        if on_complete:
            on_complete()
        return 0

    poweroff_message = f"\n>>> {op_cap} session ended. Live session closed and VM '{vm.get('instance', '')}' is powering off."
    attach_cmd = (
        "stty -ixon -ixoff 2>/dev/null || true\n"
        + net_speed_setup_cmd()
        + "\nif tmux has-session -t rom-build 2>/dev/null; then "
        "tmux attach-session -t rom-build; rc=$?; "
        "if [ \"$rc\" -eq 0 ] && ! tmux has-session -t rom-build 2>/dev/null; then "
        "[ -f /run/gcp-build-poweroff ] && exit 43 || exit 42; "
        "fi; exit $rc; "
        "else [ -f /run/gcp-build-poweroff ] && exit 43; "
        "echo 'TMUX_SESSION_MISSING'; tmux ls 2>/dev/null || true; exit 42; fi"
    )
    while True:
        wait_while_mac_locked()
        rc = vm_exec_tty(vm, attach_cmd, pause_on_mac_lock=True)
        if rc == 0:
            return 0
        if rc == 43:
            return finish_session(poweroff_message)
        if rc == 42:
            return finish_session(f">>> Live 'rom-build' tmux session has ended ({op_lower} finished or stopped).")

        reset_ssh_control_sockets()
        if rc == 254 or is_mac_screen_locked():
            print(
                f"\n>>> Mac locked — paused local live view cleanly ({op_lower} continues on '{vm.get('instance', 'VM')}').\n"
                ">>> Will re-attach automatically as soon as you unlock...",
                flush=True,
            )
        else:
            state, _ = get_vm_state(vm, refresh=True)
            if state in VM_SHUTDOWN_STATES:
                return finish_session(f"\n>>> VM '{vm.get('instance', '')}' is {state.lower()} ({op_lower} finished / session closed).")
            print(
                f"\n>>> Live session disconnected (SSH exit {rc}, e.g. Mac lock/sleep or network drop).\n"
                f">>> Waiting to auto-reconnect to '{vm.get('instance', 'VM')}'... (Ctrl+C to return to menu)",
                flush=True,
            )

        status, payload = wait_for_ssh_reconnect(
            vm,
            probe_cmd="tmux has-session -t rom-build 2>/dev/null && echo TMUX_ALIVE || ([ -f /run/gcp-build-poweroff ] && echo TMUX_POWEROFF || echo TMUX_GONE)",
        )
        if status == "CANCELLED":
            print(f"\n>>> Reconnect cancelled. Your {op_lower} continues safely on the VM.", flush=True)
            return 130
        if status == "SHUTDOWN":
            return finish_session(f"\n>>> VM '{vm.get('instance', '')}' is now {payload} ({op_lower} finished/powered off).")
        if "TMUX_ALIVE" in payload:
            print(">>> Reconnected! Re-attaching to live 'rom-build' session...\n", flush=True)
            continue
        if "TMUX_POWEROFF" in payload:
            return finish_session(poweroff_message)
        return finish_session(f">>> Live 'rom-build' tmux session already finished while disconnected.")


def check_build_slot(vm: dict) -> bool:
    """Refuse to replace an already running remote build (cleaning stale locks safely)."""
    print(f">>> Checking active build status on '{vm.get('instance', 'VM')}'...", flush=True)
    state, _ = get_vm_state(vm)
    if state in ("TERMINATED", "STOPPED", "SUSPENDED"):
        return True
    if state != "RUNNING":
        print(f"[ERROR] Could not verify the GCP VM state ({state}); refusing to start another build.")
        return False

    cmd = r"""
active=$(ps -eo pid=,etime=,args= | grep -vE "bash -c|grep -E|script -qefc " | grep -E __ACTIVE_PROCESS_PATTERN__ || true)
if [ -z "$active" ] && ! tmux has-session -t rom-build 2>/dev/null; then
    [ -e /run/gcp-build-active ] && { sudo rm -f /run/gcp-build-active 2>/dev/null || rm -f /run/gcp-build-active 2>/dev/null || true; }
    echo BUILD_SLOT_FREE
    exit 0
fi
if [ -n "$active" ] || [ -e /run/gcp-build-active ] || tmux has-session -t rom-build 2>/dev/null; then
    echo BUILD_ALREADY_RUNNING
    for tf in __TARGET_FILES__; do
        [ -f "$tf" ] && echo "TARGET:$(cat "$tf" 2>/dev/null)" && break
    done
    [ -e /run/gcp-build-active ] && echo "MARKER:/run/gcp-build-active"
    tmux has-session -t rom-build 2>/dev/null && echo "TMUX:rom-build"
    printf '%s\n' "$active" | while IFS= read -r line; do
        [ -n "${line// }" ] && echo "PROC:$line"
    done
    for f in __STATUS_FILES__; do
        [ -f "$f" ] && echo "STATUS:$f: $(cat "$f" 2>/dev/null)"
    done
else
    echo BUILD_SLOT_FREE
fi
"""
    cmd = cmd.replace(
        "__ACTIVE_PROCESS_PATTERN__",
        shlex.quote(_build_process_pattern()),
    ).replace(
        "__TARGET_FILES__",
        " ".join(f"{mp}/.gcp_build_target" for mp in MOUNT_POINTS.values()),
    ).replace(
        "__STATUS_FILES__",
        " ".join(f"{mp}/build.status" for mp in MOUNT_POINTS.values()),
    )
    res = vm_exec(vm, cmd, check=False, timeout=45)
    output = (res.stdout or "") + (res.stderr or "")
    if res.returncode != 0 or "BUILD_SLOT_FREE" not in output:
        if "BUILD_ALREADY_RUNNING" in output:
            targets, procs, statuses, tags = [], [], [], []
            for raw in output.splitlines():
                line = raw.strip()
                if line.startswith("TARGET:"):
                    val = line.split(":", 1)[1].strip()
                    if "|" in val:
                        val = val.split("|", 1)[1].strip()
                    if val:
                        targets.append(val)
                elif line.startswith("MARKER:"):
                    tags.append(line.split(":", 1)[1].strip())
                elif line.startswith("TMUX:"):
                    tags.append(f"tmux:{line.split(':', 1)[1].strip()}")
                elif line.startswith("PROC:"):
                    procs.append(" ".join(line.split(":", 1)[1].split()))
                elif line.startswith("STATUS:"):
                    st_raw = line.split(":", 1)[1].strip()
                    if ": " in st_raw:
                        st_path, st_body = st_raw.split(": ", 1)
                        st_body = st_body.replace("BUILD_STATUS:", "").strip()
                        statuses.append(f"{st_body} ({st_path})")
                    elif st_raw:
                        statuses.append(st_raw)
            print("=" * 65)
            print("                    ACTIVE BUILD IN PROGRESS                     ")
            print("=" * 65)
            print(f" [ERROR] A build is already running on '{vm['instance']}'. Refusing to replace it.")
            if targets:
                print(f" Target  : {', '.join(targets)}")
            for st in statuses:
                print(f" Status  : {st}")
            if tags:
                print(f" Session : {', '.join(tags)}")
            for p in procs[:5]:
                print(f" Process : {p}")
            print(" Tip     : Open Dashboard options 8 (Live tmux), 9 (Build Status), or 10 (Stop Build).")
            print("=" * 65)
        else:
            print("[ERROR] Could not check whether a build is already running.")
            if output.strip():
                print(output.strip())
        return False
    return True


def _tar_exclude(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = set(Path(tarinfo.name).parts)
    if "__pycache__" in parts or tarinfo.name.endswith((".pyc", ".pyo", ".DS_Store")):
        return None
    return tarinfo


def sync_build_tools_to_vm(vm: dict, *, label: str = "build tools and configs") -> bool:
    """Sync scripts/, configs/, patches/, and shared/ into ~/.gcp_farm via one compressed stream."""
    print(f">>> Syncing {label} to VM...", end="", flush=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for folder in ("scripts", "configs", "patches", "shared"):
            local = REPO_ROOT / folder
            if local.is_dir():
                tf.add(str(local), arcname=folder, filter=_tar_exclude)
    payload_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    cmd = (
        f"mkdir -p {REMOTE_FARM} && "
        f"rm -rf {REMOTE_FARM}/scripts {REMOTE_FARM}/configs {REMOTE_FARM}/patches {REMOTE_FARM}/shared && "
        f"base64 -d | tar -xzf - --no-same-owner -C {REMOTE_FARM} && "
        f"{{ [ -f {REMOTE_FARM}/scripts/upload.py ] && cp -f {REMOTE_FARM}/scripts/upload.py ~/upload.py || true; }} && "
        f"{{ [ -f {REMOTE_FARM}/scripts/clean.py ] && cp -f {REMOTE_FARM}/scripts/clean.py ~/clean.py || true; }}"
    )
    res = vm_exec(vm, cmd, check=False, timeout=60, stdin_data=payload_b64)
    ok = res.returncode == 0
    if not ok:
        print(f" Failed.\n>>> Warning: could not sync build tools: {(res.stderr or res.stdout or '').strip()}")
    else:
        print(" Done.", flush=True)
    return ok


def deploy_watchdog(vm: dict) -> bool:
    """Install/update idle_watchdog.sh and its systemd unit in one SSH call."""
    if not ensure_vm_online(vm):
        return False
    script = REPO_ROOT / "scripts" / "idle_watchdog.sh"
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
    print(">>> Updating idle-shutdown watchdog...", end="", flush=True)
    script_b64 = base64.b64encode(script.read_bytes()).decode()
    cmd = f"""
set -e
watchdog=/usr/local/bin/idle_watchdog.sh
unit=/etc/systemd/system/idle-shutdown.service
changed=0
if [ "$(printf '%s' '{script_b64}' | base64 -d)" != "$(sudo cat "$watchdog" 2>/dev/null || true)" ]; then
    printf '%s' '{script_b64}' | base64 -d | sudo tee "$watchdog" >/dev/null
    sudo chmod +x "$watchdog"
    changed=1
fi
if [ "$(printf '%s' '{unit_b64}' | base64 -d)" != "$(cat "$unit" 2>/dev/null || true)" ]; then
    printf '%s' '{unit_b64}' | base64 -d | sudo tee "$unit" >/dev/null
    sudo systemctl daemon-reload
    changed=1
fi
if [ "$changed" -eq 1 ] || ! systemctl is-active --quiet idle-shutdown.service; then
    sudo systemctl enable idle-shutdown.service
    sudo systemctl restart idle-shutdown.service
fi
systemctl is-active --quiet idle-shutdown.service
"""
    res = vm_exec(vm, cmd, check=False, timeout=60)
    if res.returncode == 0:
        print(" Done.", flush=True)
        print(">>> Auto-Idle Shutdown Watchdog successfully active (30 min threshold).")
        return True
    print(f" Failed.\n>>> Warning: could not enable watchdog: {(res.stderr or res.stdout).strip()}")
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


_PRESERVED_MOUNT_ENTRIES = (
    ".",
    "..",
    "swapfile",
    ".upload_links.log",
    "logs",
    "build.log",
    "build.status",
    "build.log.*",
    "lost+found",
    ".last_mount",
    ".gcp_build_target",
)


def _clean_workspace_shell(mount_point: str) -> str:
    """Return shell snippet that deletes prior workspaces on mount_point while keeping swap/logs."""
    q_mp = shlex.quote(mount_point)
    keep_case = "|".join(_PRESERVED_MOUNT_ENTRIES)
    return (
        f"if [ -d {q_mp} ]; then "
        "shopt -s nullglob dotglob 2>/dev/null || true; "
        f"for item in {q_mp}/*; do "
        "name=$(basename \"$item\"); "
        f"case \"$name\" in {keep_case}) continue ;; "
        "*) sudo rm -rf \"$item\" 2>/dev/null || true ;; "
        "esac; done; "
        "shopt -u nullglob dotglob 2>/dev/null || true; "
        "sync; true; fi"
    )


def _runner_script(command: str, branch: str, mount_point: str, variant: str,
                   sf_upload: bool, gofile_upload: bool, auto_shutdown: bool,
                   build_label: str, win_label: str, device: str,
                   target_label: str = "", detail_label: str = "", target_id: str = "", run_id: str = "",
                   *, is_reupload: bool = False, clean_workspace: bool = False) -> str:
    net_setup = net_speed_setup_cmd()
    q_mp = shlex.quote(mount_point)
    q_status = shlex.quote(f"{mount_point}/build.status")
    q_log = shlex.quote(f"{mount_point}/build.log")
    q_target = shlex.quote(f"{mount_point}/.gcp_build_target")
    marker = f"{target_id}|{target_label}" if target_id else (target_label or branch)
    op_lower = "re-upload" if is_reupload else "build"
    op_cap = "Re-upload" if is_reupload else "Build"

    ccache_block = "" if is_reupload else """export CCACHE_MAXSIZE=15G
readonly CCACHE_MAXSIZE 2>/dev/null || true
ccache -M 15G >/dev/null 2>&1 || true
ccache -o max_size=15G >/dev/null 2>&1 || true
BOOT_AVAIL_MB=$(df -Pm / | awk 'NR==2{print $4}')
if [ -n "$BOOT_AVAIL_MB" ] && [ "$BOOT_AVAIL_MB" -lt 3072 ] 2>/dev/null; then
    echo ">>> Boot disk only ${BOOT_AVAIL_MB}MB free: clearing ccache before build..."
    ccache -C >/dev/null 2>&1 || rm -rf "$HOME/.ccache"
fi"""

    clean_block = "" if (is_reupload or not clean_workspace) else (
        f"echo '>>> Cleaning previous build folders on {mount_point} (preserving swapfile)...'\n"
        f"{_clean_workspace_shell(mount_point)}\n"
        "echo '>>> Workspace cleanup complete.'"
    )

    target_marker_block = "" if is_reupload else (
        f"echo {shlex.quote(marker)} | sudo tee {q_target} >/dev/null 2>&1 || true\n"
        f"sudo chown $(id -u):$(id -g) {q_target} 2>/dev/null || true"
    )

    swap_block = "" if is_reupload else f"""for sw in {q_mp}/swapfile /swapfile; do
    if [ -f "$sw" ] && ! grep -q "$sw" /proc/swaps 2>/dev/null; then
        echo ">>> [SWAP] Activating existing swapfile at $sw in background..."
        sudo chmod 600 "$sw" 2>/dev/null || true
        sudo swapon "$sw" 2>/dev/null || {{ sudo mkswap "$sw" 2>/dev/null && sudo swapon "$sw" 2>/dev/null; }} || true
    fi
done"""

    return f"""#!/usr/bin/env bash
export BUILD_VARIANT={shlex.quote(variant)}
export DEFAULT_SF_UPLOAD={'true' if sf_upload else 'false'}
export DEFAULT_GOFILE_UPLOAD={'true' if gofile_upload else 'false'}
export DEFAULT_AUTO_SHUTDOWN=false
export WRAPPER_SHUTDOWN={'true' if auto_shutdown else 'false'}
export GCP_BUILD_CLEAN_WORKSPACE={'1' if (clean_workspace and not is_reupload) else '0'}
export DEVICE={shlex.quote(device)}
export PYTHONPATH="$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts:${{PYTHONPATH:-}}"
export GCP_BUILD_RUN_ID={shlex.quote(run_id)}
export GCP_BUILD_UPLOAD_LOG="/tmp/gcp-build-uploads-$GCP_BUILD_RUN_ID.log"
rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced" {BUILD_RESULT_FILE}
{net_setup}
{ccache_block}
tmux set-option -t rom-build @build_label {shlex.quote(build_label)} 2>/dev/null || true
tmux set-option -t rom-build @build_detail {shlex.quote(detail_label)} 2>/dev/null || true
tmux set-option -t rom-build @build_icon "⚙" 2>/dev/null || true
tmux set-option -t rom-build status-left-length 95 2>/dev/null || true
tmux set-window-option -t rom-build window-status-current-format "" 2>/dev/null || true
tmux set-window-option -t rom-build window-status-format "" 2>/dev/null || true
tmux set-option -t rom-build status-left "#[bg=colour39,fg=colour232,bold] ⚙ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
tmux rename-window {shlex.quote(win_label)} 2>/dev/null || true
sudo touch /run/gcp-build-active 2>/dev/null || true
sudo rm -f /run/gcp-build-shutdown-pending /run/gcp-build-poweroff /run/gcp-build-cancel-requested 2>/dev/null || true
sudo mkdir -p {q_mp}
sudo chown $(id -u):$(id -g) {q_mp} 2>/dev/null || true
{clean_block}
echo {q_mp} | sudo tee {q_mp}/.last_mount >/dev/null 2>&1 || true
{target_marker_block}
for _b in recovery kernel linux port_rom; do
    if [ {shlex.quote(branch)} = "$_b" ] && [ {q_mp} != "/mnt/$_b" ]; then
        sudo mkdir -p {q_mp}/$_b && sudo ln -sfn {q_mp}/$_b "/mnt/$_b"
    fi
done
echo "BUILD_STATUS: RUNNING ($BUILD_VARIANT) - $(date)" | sudo tee {q_status} >/dev/null 2>&1 || true
sudo chown $(id -u):$(id -g) {q_status} {q_mp}/.last_mount 2>/dev/null || true

{swap_block}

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

if [ "$BUILD_EXIT" -eq 130 ] || [ "$BUILD_EXIT" -eq 143 ] || [ -e /run/gcp-build-cancel-requested ]; then
    tmux set-option -t rom-build @build_icon "⏹" 2>/dev/null || true
    tmux set-option -t rom-build status-left "#[bg=colour214,fg=colour232,bold] ⏹ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="CANCELLED ($BUILD_VARIANT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" | sudo tee {q_status} >/dev/null 2>&1 || true
    [ -f "$HOME/.upload_links.log" ] && sudo cp -f "$HOME/.upload_links.log" "{mount_point}/.upload_links.log" 2>/dev/null || true
    echo -e '\\n\\033[1;33m============================================================\\033[0m'
    echo -e '\\033[1;33m [CANCELLED] {op_cap} was stopped before completion.\\033[0m'
    echo -e '\\033[1;33m============================================================\\033[0m'
elif [ "$BUILD_EXIT" -eq 0 ]; then
    tmux set-option -t rom-build @build_icon "✓" 2>/dev/null || true
    tmux set-option -t rom-build status-left "#[bg=colour82,fg=colour232,bold] ✓ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="SUCCESS ($BUILD_VARIANT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" | sudo tee {q_status} >/dev/null 2>&1 || true
    [ -f "$HOME/.upload_links.log" ] && sudo cp -f "$HOME/.upload_links.log" "{mount_point}/.upload_links.log" 2>/dev/null || true
    echo -e '\\n\\033[1;32m============================================================\\033[0m'
    echo -e '\\033[1;32m [SUCCESS] {op_cap} completed successfully!\\033[0m'
    echo -e '\\033[1;32m============================================================\\033[0m'
else
    tmux set-option -t rom-build @build_icon "✗" 2>/dev/null || true
    tmux set-option -t rom-build status-left "#[bg=colour196,fg=colour255,bold] ✗ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="FAILED (Exit Code $BUILD_EXIT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" | sudo tee {q_status} >/dev/null 2>&1 || true
    mkdir -p {q_mp}/logs 2>/dev/null || true
    FAIL_LOG="{q_mp}/logs/build_failed_$(date +%Y%m%d_%H%M%S).log"
    cp -f {q_log} "{q_mp}/build.log.failed" 2>/dev/null || true
    cp -f {q_log} "$FAIL_LOG" 2>/dev/null || true
    echo "FAILED_LOG: {mount_point}/build.log.failed" | sudo tee -a {q_status} >/dev/null 2>&1 || true
    echo "FAILED_ARCHIVE: $FAIL_LOG" | sudo tee -a {q_status} >/dev/null 2>&1 || true
    [ -f "$HOME/.upload_links.log" ] && sudo cp -f "$HOME/.upload_links.log" "{mount_point}/.upload_links.log" 2>/dev/null || true
    echo -e '\\n\\033[1;31m============================================================\\033[0m'
    echo -e "\\033[1;31m [ERROR] {op_cap} stopped or failed with exit code $BUILD_EXIT!\\033[0m"
    echo -e '\\033[1;31m============================================================\\033[0m'
    echo "Full {op_lower} output is saved at: {mount_point}/build.log"
    echo "A permanent failure copy is saved at: {mount_point}/build.log.failed"
    echo "Historical failure archive is saved at: $FAIL_LOG"
fi

GCP_LINKS_PENDING=false
BUILD_EXIT="$BUILD_EXIT" GCP_META_STATUS="$GCP_META_STATUS" GCP_BUILD_LOG={q_log} python3 - <<'EOF_META' 2>/dev/null || GCP_LINKS_PENDING=true
import json
import os
from collections import deque
from pathlib import Path
from uploader.metadata import _update_gcp_metadata_build_status

status = os.environ["GCP_META_STATUS"]
links_path = Path(os.environ["GCP_BUILD_UPLOAD_LOG"])
try:
    links = links_path.read_text(encoding="utf-8").splitlines()
except OSError:
    links = []
result = {{"run_id": os.environ["GCP_BUILD_RUN_ID"], "status": status, "links": links}}
root_err = ""
if os.environ["BUILD_EXIT"] != "0":
    try:
        with open(os.environ["GCP_BUILD_LOG"], encoding="utf-8", errors="replace") as fh:
            lines = deque(fh, maxlen=150)
        errs = [l.strip() for l in lines if any(k in l.lower() for k in ("failed:", "ninja: build stopped", "error:"))]
        root_err = "\\n".join(errs[-8:])
    except OSError:
        pass
result["cloud_synced"] = _update_gcp_metadata_build_status(status, root_err, result=result)
path = Path("{BUILD_RESULT_FILE}")
try:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result), encoding="utf-8")
    temporary.replace(path)
except OSError:
    pass
if links and not result["cloud_synced"]:
    print(">>> [WARN] The VM could not sync its upload links. The launcher can retry using its Google Cloud account.")
    raise SystemExit(1)
EOF_META

sudo rm -f /run/gcp-build-active 2>/dev/null || true

_vm_notify() {{
    PYTHONPATH="$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts" timeout 15 python3 - "$1" "$2" <<'EOF_VM_NOTIFY' 2>/dev/null || true
import sys
from shared.notify import notify_vm_status
notify_vm_status(sys.argv[1], reason=sys.argv[2])
EOF_VM_NOTIFY
}}

if [ "$BUILD_EXIT" -eq 0 ]; then
    _BUILD_STATE="succeeded"
elif [ "$BUILD_EXIT" -eq 130 ] || [ "$BUILD_EXIT" -eq 143 ] || [ -e /run/gcp-build-cancel-requested ]; then
    _BUILD_STATE="cancelled"
else
    _BUILD_STATE="failed"
fi

if [ "$_BUILD_STATE" = 'succeeded' ] && [ "$WRAPPER_SHUTDOWN" = 'true' ]; then
    sudo rm -f /run/gcp-build-shutdown-pending 2>/dev/null || true
    while IFS= read -r -t 0; do
        IFS= read -r -n 1 -s -t 0.02 _ || break
    done
    echo -e '\\n\\033[1;33m>>> {op_cap} succeeded. Auto-shutdown requested in 10 seconds.\\033[0m'
    echo -e '\\033[1;33m>>> Press any key to cancel shutdown and keep the VM online for inspection...\\033[0m'
    if read -t 10 -n 1 -s -r; then
        echo -e '\\n\\033[1;32m>>> Auto-shutdown cancelled by user. Session will remain open.\\033[0m'
        sudo rm -f /run/gcp-build-poweroff 2>/dev/null || true
        date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true
        _vm_notify ONLINE "Auto-shutdown cancelled by user after: {op_cap} succeeded. VM stays online (30-min idle watchdog active)."
    else
        if [ "$GCP_LINKS_PENDING" = 'true' ] && [ -s "$GCP_BUILD_UPLOAD_LOG" ] && [ ! -e "$GCP_BUILD_UPLOAD_LOG.synced" ]; then
            echo ">>> Waiting briefly for upload link sync before powering off..."
            _wait_i=0
            while [ "$_wait_i" -lt 6 ] && [ ! -e "$GCP_BUILD_UPLOAD_LOG.synced" ]; do
                sleep 1
                _wait_i=$((_wait_i + 1))
            done
        fi
        rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced"
        echo -e '\\n\\033[1;32m>>> Powering off VM and closing live session...\\033[0m'
        _vm_notify POWERING_OFF "{op_cap} finished; powering off VM."
        date +%s | sudo tee /run/gcp-build-poweroff >/dev/null 2>&1 || true
        _POWEROFF_CMD='sleep 1; PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; systemctl poweroff --no-block || systemctl poweroff || /sbin/poweroff || /sbin/shutdown -h now || systemctl poweroff --force'
        if command -v systemd-run >/dev/null 2>&1; then
            sudo systemd-run --no-block /bin/sh -c "$_POWEROFF_CMD" >/dev/null 2>&1 || sudo nohup setsid /bin/sh -c "$_POWEROFF_CMD" >/dev/null 2>&1 </dev/null &
        else
            sudo nohup setsid /bin/sh -c "$_POWEROFF_CMD" >/dev/null 2>&1 </dev/null &
        fi
        sleep 0.2
        exit 0
    fi
else
    sudo rm -f /run/gcp-build-poweroff 2>/dev/null || true
    date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true
    if [ "$_BUILD_STATE" = 'failed' ]; then
        _vm_notify ONLINE "{op_cap} failed (exit code $BUILD_EXIT). Keeping VM online for inspection; will auto-shutdown after 30 minutes of idle."
        echo -e "\\n\\033[1;33m>>> {op_cap} failed (exit code $BUILD_EXIT). Keeping VM online for inspection (powers off after 30 minutes of idle).\\033[0m"
    elif [ "$_BUILD_STATE" = 'cancelled' ]; then
        _vm_notify ONLINE "{op_cap} cancelled. Keeping VM online for inspection; will auto-shutdown after 30 minutes of idle."
        echo -e '\\n\\033[1;33m>>> {op_cap} cancelled. Keeping VM online for inspection (powers off after 30 minutes of idle).\\033[0m'
    else
        _vm_notify ONLINE "Auto-shutdown disabled for this {op_lower}. VM stays online and powers off after 30 minutes of idle."
        echo -e '\\033[1;36m>>> VM will remain alive and automatically power off after 30 minutes of idle.\\033[0m'
    fi
fi
rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced"

echo -e '\\n\\033[1;36m============================================================\\033[0m'
echo -e "\\033[1;36m {op_cap} session finished (Exit code: $BUILD_EXIT). Session remains open.\\033[0m"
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
        wait_while_mac_locked()
        try:
            state, _ = get_vm_state(vm)
            if state in VM_SHUTDOWN_STATES:
                return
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
        time.sleep(8)


def _target_work_folder(target_type: str, name: str, version: str = "") -> str:
    raw = (target_type or "rom").lower()
    cfg_map = {"port-rom": "port_rom"}
    cfg_type = cfg_map.get(raw, raw)
    folder = get_work_folder(cfg_type, name, version)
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
    if (t_type == "kernel" or mount_point == MOUNT_POINTS["kernel"]) and (
        p_type == "kernel" or target_work_folder in dir_list or any(
            token in p_clean for token in ("kernel", *load_config_tokens("kernel"))
        )
    ):
        return True
    if (t_type == "recovery" or mount_point == MOUNT_POINTS["recovery"]) and (
        p_type == "recovery" or any(
            r in p_clean
            for r in ("recovery", *(token for token in load_config_tokens("recovery") if len(token) >= 4))
        )
    ):
        return True
    if (t_type == "linux" or mount_point == MOUNT_POINTS["linux"]) and (
        p_type == "linux" or any(
            token in p_clean
            for token in ("linux", *(token for token in load_config_tokens("linux") if len(token) >= 4))
        )
    ):
        return True
    if (t_type in ("port_rom", "port-rom") or mount_point == MOUNT_POINTS["port_rom"]) and (
        p_type in ("port_rom", "port-rom") or any(
            token in p_clean
            for token in ("port_rom", "port-rom", *(token for token in load_config_tokens("port_rom") if len(token) >= 4))
        )
    ):
        return True
    if t_name and t_name in p_clean and (not t_ver or t_ver in p_clean or t_type in ("recovery", "linux", "port_rom", "port-rom")):
        return True
    if disk_mode not in ("general", "shared-recovery"):
        if not p_id or any(k in p_clean for k in (t_type, t_name, f"aosp-{t_ver}", f"rom a{t_ver}")):
            return True
    return False


def clean_mount_workspace_keep_swap(vm: dict, mount_point: str) -> bool:
    print(f">>> Cleaning build workspaces on {mount_point} (preserving swapfile)...", end="", flush=True)
    ok = vm_exec(vm, _clean_workspace_shell(mount_point), check=False, timeout=300).returncode == 0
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
) -> tuple[bool, bool]:
    """Check if disk has data from another target; returns (proceed, clean_requested)."""
    if not sys.stdin.isatty():
        return True, False
    py_code = (
        f"import os, json, shutil\nmp = {repr(mount_point)}\nprev = ''\n"
        "tf = os.path.join(mp, '.gcp_build_target')\n"
        "if os.path.isfile(tf):\n  try: prev = open(tf, encoding='utf-8', errors='ignore').read().strip()\n  except Exception: pass\n"
        "used = ''\n"
        "try:\n  u = shutil.disk_usage(mp); used = f'{u.used/(1024**3):.1f}G / {u.total/(1024**3):.1f}G (Free: {u.free/(1024**3):.1f}G)'\nexcept Exception: pass\n"
        "ign = {'lost+found', '.gcp_build_target', 'swapfile', 'build.log', 'build.status', '.last_mount', '.upload_links.log'}\n"
        "try: dirs = [e for e in sorted(os.listdir(mp)) if e not in ign]\nexcept Exception: dirs = []\n"
        "print(json.dumps({'prev': prev, 'used': used, 'dirs': dirs}))\n"
    )
    b64 = base64.b64encode(py_code.encode()).decode()
    out = (vm_exec(vm, f"printf '%s' '{b64}' | base64 -d | python3 -", check=False, timeout=30).stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except (json.JSONDecodeError, ValueError):
        data = {}

    dir_list: list[str] = data.get("dirs", [])
    if not dir_list:
        return True, False
    prev_clean = str(data.get("prev", "")).strip()
    prev_id = prev_clean.split("|")[0].strip().lower() if "|" in prev_clean else prev_clean.lower()
    if _is_same_build_source(
        prev_id=prev_id, prev_clean=prev_clean, target_type=target_type, target_name=target_name,
        version=version, target_work_folder=_target_work_folder(target_type, target_name, version),
        dir_list=dir_list, mount_point=mount_point, disk_mode=disk_mode,
    ):
        return True, False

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
        return False, False
    if answer in ("e", "q", "quit", "exit"):
        print(">>> Build cancelled; existing workspace contents were kept.")
        return False, False
    return True, answer in ("y", "yes")


def _resolve_reupload_disk(vm: dict, artifact_path: str) -> tuple[str, dict]:
    """Map an artifact path to the build disk that actually stores it."""
    normalized = str(artifact_path).replace("\\", "/")
    path_types = (
        (MOUNT_POINTS["kernel"] + "/", "kernel"),
        (MOUNT_POINTS["recovery"] + "/", "recovery"),
        (MOUNT_POINTS["port_rom"] + "/", "port_rom"),
        (MOUNT_POINTS["linux"] + "/", "linux"),
        (MOUNT_POINTS["rom"] + "/", "rom"),
    )
    target_type = "rom"
    for prefix, kind in path_types:
        if normalized.startswith(prefix):
            target_type = kind
            break
    return target_type, resolve_build_disk(vm, target_type)


def dispatch_build(
    vm: dict,
    target_type: str,
    name: str,
    version: str = "",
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
    reupload_path: str | None = None,
    reupload_remote_subdir: str | None = None,
) -> bool:
    """Deploy and launch a build pipeline inside the remote tmux session."""
    target_type = (target_type or "rom").lower()
    if not check_build_slot(vm):
        return False

    is_reupload = bool(reupload_path)

    # Re-upload mode: skip builder spec resolution, use inline spec
    if is_reupload:
        artifact_name = Path(reupload_path).name
        target_type, resolved = _resolve_reupload_disk(vm, reupload_path)
        branch = target_type
        target_label = f"Re-upload: {artifact_name}"
        build_label = "REUPLOAD"
        win_label = "reupload"
        detail_label = f"{device} • {artifact_name}"
        target_id = f"reupload:{device}:{artifact_name}"
        name = artifact_name
        args = [
            "--reupload", reupload_path,
        ]
        if device and device != "all":
            args.extend(["--dev", device])
        if reupload_remote_subdir:
            args.extend(["--remote-subdir", reupload_remote_subdir])
    else:
        from cli.targets import resolve_runner_spec

        spec = resolve_runner_spec(
            target_type, vm,
            name=name, version=version, device=device, variant=variant,
            rom_kernel_only=rom_kernel_only, kernel_flavor=kernel_flavor,
            donor_input=donor_input, base_source=base_source, permissive=permissive,
        )
        resolved = spec["resolved"]
        branch = spec["branch"]
        target_label = spec["target_label"]
        build_label = spec["build_label"]
        win_label = spec["win_label"]
        detail_label = spec["detail_label"]
        target_id = spec["target_id"]
        args = list(spec["args"])

    target_disk, mount_point, disk_mode = resolved["disk"], resolved["mount_point"], resolved["mode"]

    print(f"\n>>> Initializing VM and storage ({target_disk} -> {mount_point})...")
    if not ensure_vm_online(vm):
        print(">>> Error: Could not prepare the VM.")
        return False

    from cli.infra.tool import sync_env_to_vm

    if not sync_env_to_vm(vm):
        print(">>> Error: Could not sync the local environment to the VM; refusing to start.")
        return False
    if not ensure_running(vm, target_disk, mount_point):
        print(">>> Error: Could not prepare the VM or build disk.")
        return False

    deploy_watchdog(vm)
    if not is_reupload:
        ensure_and_report_swap(vm, mount_point)

    sync_build_tools_to_vm(vm, label="upload tools and configs" if is_reupload else "build tools and configs")

    clean_workspace = False
    if format_disk:
        if is_reupload:
            print(">>> [REUPLOAD] Ignoring format request; the source artifact must be preserved.")
        else:
            clean_workspace = True
    elif not is_reupload:
        proceed, clean_workspace = _check_existing_disk_data(
            vm, target_disk=target_disk, mount_point=mount_point, branch=branch,
            target_label=target_label, target_type=target_type, target_name=name,
            version=str(version), disk_mode=disk_mode,
        )
        if not proceed:
            return False

    args.append("--sf" if sf_upload else "--no-sf")
    args.append("--gofile" if gofile_upload else "--no-gofile")

    run_id = uuid4().hex
    runner = _runner_script(
        command=" ".join(shlex.quote(a) for a in args), branch=branch, mount_point=mount_point,
        variant=variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
        auto_shutdown=auto_shutdown, build_label=build_label,
        win_label=win_label, device=device, target_label=target_label,
        detail_label=detail_label, target_id=target_id, run_id=run_id,
        is_reupload=is_reupload, clean_workspace=clean_workspace,
    )
    runner_b64 = base64.b64encode(runner.encode()).decode()

    start_desc = f"re-upload ({name})" if is_reupload else f"{build_label} ({name})"
    print(f"\n>>> Starting {start_desc} in tmux session 'rom-build' on VM...")
    print("Tip: Detach anytime with Ctrl+B then D.\n")

    launch_cmd = (
        "if [ -e /run/gcp-build-active ] || pgrep -x soong_ui >/dev/null 2>&1 || "
        "pgrep -x ninja >/dev/null 2>&1 || pgrep -x ckati >/dev/null 2>&1 || "
        "pgrep -f '^bash /tmp/gcp_build_(runner|script)[.]sh$' >/dev/null 2>&1; then "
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

    if not is_reupload:
        threading.Thread(
            target=_watch_failed_build_log, args=(vm, mount_point),
            name="failed-build-log-download", daemon=True,
        ).start()

    print("=" * 65)
    if is_reupload:
        dest_info = reupload_remote_subdir or target_type
        print(f" RE-UPLOAD STARTED: {name}")
        print(f" Device: {device} | Dest: {dest_info} | VM: {vm['instance']} | Mount: {mount_point}")
    else:
        print(f" BUILD STARTED: {name.upper()} {target_type.upper()} ({build_label})")
        print(f" Device: {device} | Variant: {variant} | VM: {vm['instance']} | Mount: {mount_point}")
    print(" Status: Handed off to VM (safe to close or shut down your Mac)")
    print("=" * 65)

    if attach_live:
        stop_watcher = threading.Event()
        sync_lock = threading.Lock()
        build_result = None
        links_synced = False

        def _save_build_links(result: dict) -> bool:
            nonlocal links_synced
            links = result["links"]
            if not links:
                return True
            cache_upload_links(links)
            with sync_lock:
                if not links_synced:
                    if result.get("cloud_synced") is True:
                        links_synced = True
                    elif publish_upload_links(vm, links):
                        links_synced = True
                        if auto_shutdown:
                            try:
                                vm_exec(vm, f"touch /tmp/gcp-build-uploads-{run_id}.log.synced", check=False, timeout=15)
                            except (OSError, subprocess.SubprocessError):
                                pass
                return links_synced

        def _capture_build_result():
            nonlocal build_result
            while not stop_watcher.wait(2):
                if result := read_build_result(vm, run_id):
                    build_result = result
                    _save_build_links(result)
                    return
                if get_vm_state(vm)[0] in VM_SHUTDOWN_STATES:
                    return

        def _show_build_links():
            result = build_result
            if result is None and (result := read_build_result(vm, run_id, cloud=True)) is not None:
                result["cloud_synced"] = True
            if result is None:
                result = build_result or read_build_result(vm, run_id)
            if result is None:
                print(">>> The upload results could not be retrieved." if is_reupload else ">>> The build's upload results could not be retrieved.")
                return
            if not str(result.get("status", "")).startswith("SUCCESS"):
                return
            links = list(dict.fromkeys(result["links"]))
            if not links:
                print(">>> Re-upload finished. No download links were created." if is_reupload else ">>> Build succeeded. No download links were created.")
                return
            print("\nDownload links")
            for line in links:
                print(f"  {line}", flush=True)
            if not _save_build_links(result):
                print(">>> Google Cloud sync failed. These links are available from this Mac's upload history.")

        threading.Thread(target=_capture_build_result, name="build-result", daemon=True).start()
        print(f"\nConnecting to live {'re-upload' if is_reupload else 'build'} session in tmux... (Detach: Ctrl+B then D)\n")
        try:
            attach_tmux_session(
                vm,
                on_complete=_show_build_links if auto_shutdown else None,
                op_label="re-upload" if is_reupload else "build",
            )
        finally:
            stop_watcher.set()

        def _post_detach_cleanup():
            state, _ = get_vm_state(vm, refresh=True)
            try:
                from cli.infra.link import sync_links_from_vm
                sync_links_from_vm(vm)
            except Exception:
                pass
            if state in VM_SHUTDOWN_STATES:
                return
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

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

from cli.infra.disk import (
    MOUNT_POINTS,
    candidate_build_disks,
    ensure_disk_attached,
    format_disk_gcp,
    inspect_disks_on_vm,
    resolve_build_disk,
    resolve_safe_mount_point,
)
from cli.infra.gcloud import REPO_ROOT
from cli.infra.link import BUILD_RESULT_FILE, cache_upload_links, publish_upload_links, read_build_result
from cli.infra.ssh import VM_SHUTDOWN_STATES, get_vm_state, is_mac_screen_locked, reset_ssh_control_sockets, vm_exec, vm_exec_tty, vm_push, wait_for_ssh_reconnect, wait_while_mac_locked
from cli.infra.vm import ensure_running, ensure_vm_online
from shared.config import ccache_shell_commands, get_ccache_size, get_work_folder, kernel_artifact_target, load_config, load_config_tokens, resolve_entry, resolve_kernel_flavors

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
        r"([^ ]*/)?(bash|sh) /tmp/gcp_build_runner[.]sh($| )|[g]cp_build_script|[s]oong_ui .*--build-mode|[/]build/soong/bin/m .*("
        + target_pattern
        + r")|[r]epo sync|[n]inja|[c]kati|[p]ayload-dumper-go"
    )


def _make_job_id(target_type: str, name: str, run_id: str) -> str:
    t_slug = re.sub(r"[^a-z0-9]+", "-", (target_type or "job").lower()).strip("-")[:12] or "job"
    n_slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:16]
    parts = [t_slug, *( [n_slug] if n_slug else [] ), (run_id or uuid4().hex)[:6]]
    return "-".join(parts)


def net_speed_setup_cmd(session_name: str = "rom-build") -> str:
    """Shell snippet installing vm_net_speed.sh V5 and tmux V26 styling on VM."""
    q_sess = shlex.quote(session_name or "rom-build")
    net_b64 = base64.b64encode(_read_host_asset("vm_net_speed.sh").encode()).decode()
    tmux_b64 = base64.b64encode(_read_host_asset("tmux.conf").encode()).decode()
    return f"""if ! grep -q 'GCP-NET-SPEED-V5' /usr/local/bin/vm_net_speed.sh 2>/dev/null; then
  printf '%s' '{net_b64}' | base64 -d | sudo tee /usr/local/bin/vm_net_speed.sh >/dev/null && sudo chmod +x /usr/local/bin/vm_net_speed.sh
fi
if ! grep -q 'GCP-TMUX-STYLE-V26' /etc/tmux.conf 2>/dev/null; then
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
  tmux set-option -t {q_sess} $opt 2>/dev/null || true
done
tmux set-option -s escape-time 10 2>/dev/null || true
tmux set-window-option -t {q_sess} window-status-current-format '' 2>/dev/null || true
tmux set-window-option -t {q_sess} window-status-format '' 2>/dev/null || true
tmux set-option -t {q_sess} status-left '#[bg=colour39,fg=colour232,bold] #{{?@build_icon,#{{@build_icon}},⚙}} #{{?@build_label,#{{@build_label}},BUILD}} #[bg=colour238,fg=colour255,bold] #{{?@build_detail,#{{@build_detail}},#W}} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] ' 2>/dev/null || true
tmux set-option -t {q_sess} status-right '#[fg=colour245]Detach #[fg=colour82,bold]Ctrl+b d #[fg=colour242]| #(/usr/local/bin/vm_net_speed.sh --tmux) #[fg=colour242]| #[fg=colour117]#h #[fg=colour252]%I:%M %p %d-%b ' 2>/dev/null || true
"""


def attach_tmux_session(
    vm: dict,
    on_complete: Callable[[], None] | None = None,
    *,
    op_label: str = "build",
    session_name: str = "rom-build",
) -> int:
    """Attach to live build tmux session, auto-reconnecting if SSH drops (e.g. Mac sleep)."""
    sess = (session_name or "rom-build").strip()
    q_sess = shlex.quote(sess)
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
        + net_speed_setup_cmd(sess)
        + f"\nif tmux has-session -t {q_sess} 2>/dev/null; then "
        f"tmux attach-session -t {q_sess}; rc=$?; "
        f"if [ \"$rc\" -eq 0 ] && ! tmux has-session -t {q_sess} 2>/dev/null; then "
        "[ -f /run/gcp-build-poweroff ] && exit 43 || exit 42; "
        "fi; exit $rc; "
        "else [ -f /run/gcp-build-poweroff ] && exit 43; "
        "echo 'TMUX_SESSION_MISSING'; tmux ls 2>/dev/null || true; exit 42; fi"
    )
    print(
        ">>> tmux controls: wheel = smooth scroll | drag or double-click = copy | "
        "Ctrl+B [ then Enter/y = copy | Shift/Option-drag = terminal select | Detach: Ctrl+B D",
        flush=True,
    )
    while True:
        wait_while_mac_locked()
        rc = vm_exec_tty(vm, attach_cmd, pause_on_mac_lock=True)
        if rc == 0:
            return 0
        if rc == 43:
            return finish_session(poweroff_message)
        if rc == 42:
            return finish_session(f">>> Live '{sess}' tmux session has ended ({op_lower} finished or stopped).")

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
            probe_cmd=f"tmux has-session -t {q_sess} 2>/dev/null && echo TMUX_ALIVE || ([ -f /run/gcp-build-poweroff ] && echo TMUX_POWEROFF || echo TMUX_GONE)",
        )
        if status == "CANCELLED":
            print(f"\n>>> Reconnect cancelled. Your {op_lower} continues safely on the VM.", flush=True)
            return 130
        if status == "SHUTDOWN":
            return finish_session(f"\n>>> VM '{vm.get('instance', '')}' is now {payload} ({op_lower} finished/powered off).")
        if "TMUX_ALIVE" in payload:
            print(f">>> Reconnected! Re-attaching to live '{sess}' session...\n", flush=True)
            continue
        if "TMUX_POWEROFF" in payload:
            return finish_session(poweroff_message)
        return finish_session(f">>> Live '{sess}' tmux session already finished while disconnected.")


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
active=$(ps -eo pid=,etime=,args= | grep -vE "bash -c|grep -E|script -qefc |[t]mux " | grep -E __ACTIVE_PROCESS_PATTERN__ || true)
if [ -z "$active" ]; then
    [ -e /run/gcp-build-active ] && { sudo rm -f /run/gcp-build-active 2>/dev/null || rm -f /run/gcp-build-active 2>/dev/null || true; }
    tmux kill-session -t rom-build 2>/dev/null || true
    echo BUILD_SLOT_FREE
    exit 0
fi
if [ -n "$active" ]; then
    echo BUILD_ALREADY_RUNNING
    ACTIVE_LOG_DIR=$(cat "$HOME/build/.active_dir" 2>/dev/null || true)
    if [ -n "$ACTIVE_LOG_DIR" ] && [ -f "$ACTIVE_LOG_DIR/.gcp_build_target" ]; then
        echo "TARGET:$(cat "$ACTIVE_LOG_DIR/.gcp_build_target" 2>/dev/null)"
    else
        for tf in "$HOME"/build/*/*/.gcp_build_target "$HOME"/build/*/.gcp_build_target __TARGET_FILES__; do
            [ -f "$tf" ] && echo "TARGET:$(cat "$tf" 2>/dev/null)" && break
        done
    fi
    [ -e /run/gcp-build-active ] && echo "MARKER:/run/gcp-build-active"
    tmux has-session -t rom-build 2>/dev/null && echo "TMUX:rom-build"
    printf '%s\n' "$active" | while IFS= read -r line; do
        [ -n "${line// }" ] && echo "PROC:$line"
    done
    if [ -n "$ACTIVE_LOG_DIR" ] && [ -f "$ACTIVE_LOG_DIR/build.status" ]; then
        echo "STATUS:$ACTIVE_LOG_DIR/build.status: $(cat "$ACTIVE_LOG_DIR/build.status" 2>/dev/null)"
    else
        for f in "$HOME"/build/*/*/build.status "$HOME"/build/*/build.status __STATUS_FILES__; do
            [ -f "$f" ] && echo "STATUS:$f: $(cat "$f" 2>/dev/null)"
        done
    fi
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
        f"{{ rm -rf {REMOTE_FARM}/scripts {REMOTE_FARM}/configs {REMOTE_FARM}/patches {REMOTE_FARM}/shared 2>/dev/null || "
        f"sudo rm -rf {REMOTE_FARM}/scripts {REMOTE_FARM}/configs {REMOTE_FARM}/patches {REMOTE_FARM}/shared; }} && "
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


def _build_log_subpath(
    target_type: str,
    name: str = "",
    version: str = "",
    *,
    is_reupload: bool = False,
) -> str:
    """Return safe relative subfolder under ~/build for logs & build status."""
    def _clean_part(raw: str) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]+", "_", (raw or "").strip()).strip("_") or "default"

    if is_reupload:
        return "reupload"
    t_part = _clean_part((target_type or "rom").lower().replace("-", "_"))
    n_low = (name or "").strip().lower()
    if n_low == "all" or "," in n_low:
        base = "batch"
    else:
        base = _clean_part(n_low)
    v_part = _clean_part(str(version)) if version else ""
    folder = f"{base}_a{v_part}" if v_part else base
    return f"{t_part}/{folder}"


def _notify_target_desc_for_args(args: list[str]) -> str:
    """Reconstruct the CLI target description used by build.py notifications."""
    target_flags = ("--rom", "--recovery", "--kernel", "--linux", "--port-rom", "--reupload")
    desc = ""
    for idx, tok in enumerate(args):
        if tok in target_flags and idx + 1 < len(args):
            desc = f"{tok} {args[idx + 1]}"
            break
    for flag in ("--ver", "--dev"):
        for idx, tok in enumerate(args):
            if tok == flag and idx + 1 < len(args):
                desc += f" {flag} {args[idx + 1]}"
                break
    return desc


def _abort_launch_cmd(
    notify_target_desc: str,
    *,
    job_id: str = "",
    tmux_session: str = "rom-build",
) -> str:
    """Stop a just-launched session while letting build.py finish its cancellation notification."""
    q_sess = shlex.quote(tmux_session or "rom-build")
    cancel_file = f"/run/gcp-build-cancel-{job_id}" if job_id else "/run/gcp-build-cancel-requested"
    cancel_marker = f"/tmp/.gcp_cancel_notified_{job_id}" if job_id else "/tmp/.gcp_cancel_notified"
    progress_file = f"/tmp/.gcp_notify_progress_{job_id}.json" if job_id else "/tmp/.gcp_notify_progress.json"
    marker_file = f"/run/gcp-build-jobs/{job_id}.json" if job_id else ""
    farm_dir = f"/tmp/gcp_farm_run_{job_id}" if job_id else ""
    runner_file = f"/tmp/gcp_build_runner_{job_id}.sh" if job_id else ""
    return (
        f"sudo touch {shlex.quote(cancel_file)} 2>/dev/null || touch {shlex.quote(cancel_file)} 2>/dev/null || true; "
        f"tmux send-keys -t {q_sess} C-c 2>/dev/null || true; "
        "for _i in $(seq 1 15); do "
        f"[ -f {shlex.quote(cancel_marker)} ] && break; "
        f"tmux has-session -t {q_sess} 2>/dev/null || break; "
        "sleep 1; "
        "done; "
        f"tmux kill-session -t {q_sess} 2>/dev/null || true; "
        + (f"sudo rm -f {shlex.quote(marker_file)} 2>/dev/null || true; " if marker_file else "")
        + (f"sudo rm -rf {shlex.quote(farm_dir)} {shlex.quote(runner_file)} 2>/dev/null || true; " if farm_dir else "")
        + "if [ -z \"$(ls -A /run/gcp-build-jobs/*.json 2>/dev/null)\" ]; then "
        "sudo rm -f /run/gcp-build-active /run/gcp-build-poweroff 2>/dev/null || true; "
        "date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true; "
        "fi; "
        f"if [ ! -f {shlex.quote(cancel_marker)} ] && [ -f {shlex.quote(progress_file)} ]; then "
        f"GCP_NOTIFY_PROGRESS_FILE={shlex.quote(progress_file)} "
        f"GCP_CANCEL_NOTIFY_MARKER={shlex.quote(cancel_marker)} "
        f"GCP_BUILD_TARGET_DESC={shlex.quote(notify_target_desc)} "
        "PYTHONPATH=\"$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts\" timeout 25 python3 - <<'EOF_ABORT_NOTIFY' 2>/dev/null || true\n"
        "import os\n"
        "from shared.notify import load_tg_progress_state, notify_build_result\n"
        "state = load_tg_progress_state()\n"
        "target_desc = state.get('target_desc') or os.environ.get('GCP_BUILD_TARGET_DESC', '') or 'Manually stopped build'\n"
        "notify_build_result([], [], cancelled=True, target_desc=target_desc)\n"
        "EOF_ABORT_NOTIFY\n"
        "fi"
    )


def _runner_script(command: str, branch: str, mount_point: str, variant: str,
                   sf_upload: bool, gofile_upload: bool, auto_shutdown: bool,
                   build_label: str, win_label: str, device: str,
                   target_label: str = "", detail_label: str = "", target_id: str = "", run_id: str = "",
                   log_subpath: str = "misc", target_disk: str = "",
                   *, is_reupload: bool = False, clean_workspace: bool = False,
                   notify_target_desc: str = "", job_id: str = "", tmux_session: str = "rom-build",
                   work_dir: str = "") -> str:
    sess = tmux_session or "rom-build"
    q_sess = shlex.quote(sess)
    net_setup = net_speed_setup_cmd(sess)
    q_mp = shlex.quote(mount_point)
    q_target = shlex.quote(f"{mount_point}/.gcp_build_target")
    safe_log_sub = "/".join(p for p in log_subpath.strip("/").split("/") if p and p not in (".", "..")) or "misc"
    log_dir_expr = f"$HOME/build/{safe_log_sub}"
    q_status_expr = f'"{log_dir_expr}/build.status"'
    q_log_expr = f'"{log_dir_expr}/build.log"'
    q_log_target_expr = f'"{log_dir_expr}/.gcp_build_target"'
    marker = f"{target_id}|{target_label}" if target_id else (target_label or branch)
    op_lower = "re-upload" if is_reupload else "build"
    op_cap = "Re-upload" if is_reupload else "Build"
    effective_job_id = job_id or f"job-{(run_id or 'legacy')[:8]}"
    cancel_file = f"/run/gcp-build-cancel-{effective_job_id}"
    job_file = f"/run/gcp-build-jobs/{effective_job_id}.json"
    result_file = f"/tmp/gcp-build-result-{run_id}.json" if run_id else BUILD_RESULT_FILE
    farm_run_dir = f"/tmp/gcp_farm_run_{effective_job_id}"
    runner_self = f"/tmp/gcp_build_runner_{effective_job_id}.sh"
    notify_prog = f"/tmp/.gcp_notify_progress_{effective_job_id}.json"
    notify_queue = f"/tmp/.gcp_notify_batch_queue_{effective_job_id}.json"
    cancel_marker = f"/tmp/.gcp_cancel_notified_{effective_job_id}"

    ccache_lines = "\n".join(ccache_shell_commands())
    ccache_block = "" if is_reupload else f"""{ccache_lines}
BOOT_AVAIL_MB=$(df -Pm / | awk 'NR==2{{print $4}}')
OTHER_JOBS=$(find /run/gcp-build-jobs -maxdepth 1 -name '*.json' ! -name "$(basename "$GCP_BUILD_JOB_FILE")" 2>/dev/null | wc -l)
if [ -n "$BOOT_AVAIL_MB" ] && [ "$BOOT_AVAIL_MB" -lt 3072 ] 2>/dev/null && [ "${{OTHER_JOBS:-0}}" -eq 0 ]; then
    echo ">>> Boot disk only ${{BOOT_AVAIL_MB}}MB free: clearing ccache before build..."
    ccache -C >/dev/null 2>&1 || rm -rf "$HOME/.ccache"
fi"""

    clean_block = "" if (is_reupload or not clean_workspace) else (
        f"echo '>>> Cleaning previous build folders on {mount_point} (preserving swapfile)...'\n"
        f"{_clean_workspace_shell(mount_point)}\n"
        "echo '>>> Workspace cleanup complete.'"
    )

    target_marker_block = "" if is_reupload else (
        f"echo {shlex.quote(marker)} > {q_log_target_expr} 2>/dev/null || true\n"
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

    job_meta_json = json.dumps({
        "job_id": effective_job_id,
        "run_id": run_id,
        "tmux_session": sess,
        "target_type": branch,
        "label": target_label or detail_label or effective_job_id,
        "device": device,
        "disk": target_disk,
        "mount_point": mount_point,
        "work_dir": work_dir,
        "log_dir": safe_log_sub,
        "cancel_file": cancel_file,
        "phase": "INITIALIZING",
        "auto_shutdown": bool(auto_shutdown),
    })

    return f"""#!/usr/bin/env bash
export BUILD_VARIANT={shlex.quote(variant)}
export DEFAULT_SF_UPLOAD={'true' if sf_upload else 'false'}
export DEFAULT_GOFILE_UPLOAD={'true' if gofile_upload else 'false'}
export DEFAULT_AUTO_SHUTDOWN=false
export WRAPPER_SHUTDOWN={'true' if auto_shutdown else 'false'}
export GCP_BUILD_CLEAN_WORKSPACE={'1' if (clean_workspace and not is_reupload) else '0'}
export GCP_BUILD_DISK={shlex.quote(target_disk)}
export GCP_BUILD_MOUNT_POINT={shlex.quote(mount_point)}
export DEVICE={shlex.quote(device)}
export GCP_BUILD_RUN_ID={shlex.quote(run_id)}
export GCP_BUILD_JOB_ID={shlex.quote(effective_job_id)}
export GCP_BUILD_JOB_FILE={shlex.quote(job_file)}
export GCP_BUILD_CANCEL_FILE={shlex.quote(cancel_file)}
export GCP_BUILD_FARM_DIR={shlex.quote(farm_run_dir)}
export GCP_BUILD_UPLOAD_LOG="/tmp/gcp-build-uploads-$GCP_BUILD_RUN_ID.log"
export GCP_BUILD_UPLOAD_FAILURES="/tmp/gcp-build-upload-failures-$GCP_BUILD_RUN_ID.json"
export GCP_BUILD_RESULT_FILE={shlex.quote(result_file)}
export GCP_BUILD_LOG_DIR="{log_dir_expr}"
export GCP_BUILD_LOG={q_log_expr}
export GCP_BUILD_TARGET_DESC={shlex.quote(notify_target_desc)}
export GCP_NOTIFY_PROGRESS_FILE={shlex.quote(notify_prog)}
export GCP_NOTIFY_BATCH_QUEUE_FILE={shlex.quote(notify_queue)}
export GCP_CANCEL_NOTIFY_MARKER={shlex.quote(cancel_marker)}
export PYTHONPATH="$GCP_BUILD_FARM_DIR:$GCP_BUILD_FARM_DIR/scripts:$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:${{PYTHONPATH:-}}"
mkdir -p "$HOME/build" "$GCP_BUILD_LOG_DIR/archive"
echo "$GCP_BUILD_LOG_DIR" > "$HOME/build/.active_dir"
sudo mkdir -p /run/gcp-build-jobs 2>/dev/null || mkdir -p /run/gcp-build-jobs 2>/dev/null || true
sudo chmod 0777 /run/gcp-build-jobs 2>/dev/null || true
# Clear keep-online flag only when starting fresh with no other active jobs.
if [ -z "$(ls -A /run/gcp-build-jobs/*.json 2>/dev/null)" ]; then
    sudo rm -f /run/gcp-build-keep-online /run/gcp-build-cancel-requested 2>/dev/null || true
fi
sudo rm -f "$GCP_BUILD_CANCEL_FILE" 2>/dev/null || true
python3 - "$GCP_BUILD_JOB_FILE" "$GCP_BUILD_LOG" {shlex.quote(f"{log_dir_expr}/build.status")} <<'EOF_REG_JOB' 2>/dev/null || true
import json, os, sys, time
from pathlib import Path
data = json.loads({job_meta_json!r})
data["pid"] = os.getpid()
data["log_path"] = os.path.expandvars(sys.argv[2])
data["status_file"] = os.path.expandvars(sys.argv[3])
data["started_at"] = time.time()
p = Path(sys.argv[1])
tmp = p.with_name(p.name + ".tmp")
tmp.write_text(json.dumps(data), encoding="utf-8")
try:
    os.chmod(tmp, 0o666)
except OSError:
    pass
os.replace(tmp, p)
EOF_REG_JOB
# Keep the 15 most recent archived logs under ~/build so boot disk stays healthy.
ls -t "$HOME"/build/*/*/archive/*.log "$HOME"/build/*/archive/*.log 2>/dev/null | tail -n +16 | xargs -r rm -f 2>/dev/null || true
rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced" "$GCP_BUILD_UPLOAD_FAILURES" "$GCP_BUILD_RESULT_FILE"
rm -f "$GCP_NOTIFY_PROGRESS_FILE" "$GCP_NOTIFY_BATCH_QUEUE_FILE" "$GCP_CANCEL_NOTIFY_MARKER" 2>/dev/null || true
{net_setup}
{ccache_block}
tmux set-option -t {q_sess} @build_label {shlex.quote(build_label)} 2>/dev/null || true
tmux set-option -t {q_sess} @build_detail {shlex.quote(detail_label)} 2>/dev/null || true
tmux set-option -t {q_sess} @build_icon "⚙" 2>/dev/null || true
tmux set-option -t {q_sess} status-left-length 95 2>/dev/null || true
tmux set-window-option -t {q_sess} window-status-current-format "" 2>/dev/null || true
tmux set-window-option -t {q_sess} window-status-format "" 2>/dev/null || true
tmux set-option -t {q_sess} status-left "#[bg=colour39,fg=colour232,bold] ⚙ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
tmux rename-window {shlex.quote(win_label)} 2>/dev/null || true
sudo touch /run/gcp-build-active 2>/dev/null || true
sudo rm -f /run/gcp-build-shutdown-pending /run/gcp-build-poweroff 2>/dev/null || true
sudo mkdir -p {q_mp}
sudo chown $(id -u):$(id -g) {q_mp} 2>/dev/null || true
{clean_block}
echo {q_mp} | sudo tee {q_mp}/.last_mount >/dev/null 2>&1 || true
{target_marker_block}
for _b in recovery kernel linux port_rom; do
    if [ {shlex.quote(branch)} = "$_b" ] && [ {q_mp} != "/mnt/$_b" ]; then
        if ! mountpoint -q "/mnt/$_b" 2>/dev/null && {{ [ ! -e "/mnt/$_b" ] || [ -L "/mnt/$_b" ]; }}; then
            sudo mkdir -p {q_mp}/$_b && sudo ln -sfn {q_mp}/$_b "/mnt/$_b"
        fi
    fi
done
echo "BUILD_STATUS: RUNNING ($BUILD_VARIANT) - $(date)" > {q_status_expr}
sudo chown $(id -u):$(id -g) {q_mp}/.last_mount 2>/dev/null || true

{swap_block}

stty -ixon -ixoff 2>/dev/null || true
stty stop undef 2>/dev/null || true
stty start undef 2>/dev/null || true

BUILD_SCRIPT_TMP="$GCP_BUILD_FARM_DIR/scripts/build.py"
if [ -s ~/.gcp_farm/scripts/build.py ]; then
    rm -rf "$GCP_BUILD_FARM_DIR"
    mkdir -p "$GCP_BUILD_FARM_DIR/configs" "$GCP_BUILD_FARM_DIR/scripts" "$GCP_BUILD_FARM_DIR/patches" "$GCP_BUILD_FARM_DIR/shared"
    cp -r ~/.gcp_farm/configs/* "$GCP_BUILD_FARM_DIR/configs/" 2>/dev/null || true
    cp -r ~/.gcp_farm/scripts/* "$GCP_BUILD_FARM_DIR/scripts/" 2>/dev/null || true
    cp -r ~/.gcp_farm/patches/* "$GCP_BUILD_FARM_DIR/patches/" 2>/dev/null || true
    cp -r ~/.gcp_farm/shared/* "$GCP_BUILD_FARM_DIR/shared/" 2>/dev/null || true
    BUILD_EXIT=0
else
    echo ">>> [ERROR] Remote build engine ~/.gcp_farm/scripts/build.py is missing" | tee {q_log_expr}
    BUILD_EXIT=1
fi

if [ "$BUILD_EXIT" -eq 0 ]; then
    if [ -f {q_log_expr} ]; then
        cp -f {q_log_expr} "$GCP_BUILD_LOG_DIR/build.log.prev" 2>/dev/null || true
        cp -f {q_log_expr} "$GCP_BUILD_LOG_DIR/archive/build_$(date +%Y%m%d_%H%M%S).log" 2>/dev/null || true
    fi
    if command -v script >/dev/null 2>&1; then
        script -qefc "stdbuf -oL -eL python3 $BUILD_SCRIPT_TMP {command}" {q_log_expr}
        BUILD_EXIT=$?
    else
        set -o pipefail
        stdbuf -oL -eL python3 "$BUILD_SCRIPT_TMP" {command} 2>&1 | tee {q_log_expr}
        BUILD_EXIT=$?
    fi
    if [ -s {q_log_expr} ]; then
        PYTHONPATH="$GCP_BUILD_FARM_DIR:$HOME/.gcp_farm" python3 -m shared.log_clean --in-place {q_log_expr} 2>/dev/null || true
    fi
fi

if [ "$BUILD_EXIT" -eq 130 ] || [ "$BUILD_EXIT" -eq 143 ] || [ -e "$GCP_BUILD_CANCEL_FILE" ] || [ -e /run/gcp-build-cancel-requested ]; then
    if [ ! -f "$GCP_CANCEL_NOTIFY_MARKER" ]; then
        PYTHONPATH="$GCP_BUILD_FARM_DIR:$GCP_BUILD_FARM_DIR/scripts:$HOME/.gcp_farm:$HOME/.gcp_farm/scripts" timeout 25 python3 - <<'EOF_CANCEL_NOTIFY' 2>/dev/null || true
import os
from shared.notify import load_tg_progress_state, notify_build_result
state = load_tg_progress_state()
target_desc = state.get("target_desc") or os.environ.get("GCP_BUILD_TARGET_DESC", "") or "Manually stopped build"
notify_build_result([], [], cancelled=True, target_desc=target_desc)
EOF_CANCEL_NOTIFY
    fi
    tmux set-option -t {q_sess} @build_icon "⏹" 2>/dev/null || true
    tmux set-option -t {q_sess} status-left "#[bg=colour214,fg=colour232,bold] ⏹ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="CANCELLED ($BUILD_VARIANT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" > {q_status_expr}
    echo -e '\\n\\033[1;33m============================================================\\033[0m'
    echo -e '\\033[1;33m [CANCELLED] {op_cap} was stopped before completion.\\033[0m'
    echo -e '\\033[1;33m============================================================\\033[0m'
elif [ "$BUILD_EXIT" -eq 0 ]; then
    tmux set-option -t {q_sess} @build_icon "✓" 2>/dev/null || true
    tmux set-option -t {q_sess} status-left "#[bg=colour82,fg=colour232,bold] ✓ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="SUCCESS ($BUILD_VARIANT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" > {q_status_expr}
    echo -e '\\n\\033[1;32m============================================================\\033[0m'
    echo -e '\\033[1;32m [SUCCESS] {op_cap} completed successfully!\\033[0m'
    echo -e '\\033[1;32m============================================================\\033[0m'
else
    tmux set-option -t {q_sess} @build_icon "✗" 2>/dev/null || true
    tmux set-option -t {q_sess} status-left "#[bg=colour196,fg=colour255,bold] ✗ {build_label} #[bg=colour238,fg=colour255,bold] {detail_label} #{{?pane_in_mode,#[bg=colour214#,fg=colour232#,bold] ⏸ PAUSED (Enter/q=Live) ,}}#[bg=colour235] " 2>/dev/null || true
    GCP_META_STATUS="FAILED (Exit Code $BUILD_EXIT) - $(date '+%Y-%m-%d %I:%M:%S %p %Z')"
    echo "BUILD_STATUS: $GCP_META_STATUS" > {q_status_expr}
    FAIL_LOG="$GCP_BUILD_LOG_DIR/archive/build_failed_$(date +%Y%m%d_%H%M%S).log"
    cp -f {q_log_expr} "$GCP_BUILD_LOG_DIR/build.log.failed" 2>/dev/null || true
    cp -f {q_log_expr} "$FAIL_LOG" 2>/dev/null || true
    echo "FAILED_LOG: $GCP_BUILD_LOG_DIR/build.log.failed" >> {q_status_expr}
    echo "FAILED_ARCHIVE: $FAIL_LOG" >> {q_status_expr}
    echo -e '\\n\\033[1;31m============================================================\\033[0m'
    echo -e "\\033[1;31m [ERROR] {op_cap} stopped or failed with exit code $BUILD_EXIT!\\033[0m"
    echo -e '\\033[1;31m============================================================\\033[0m'
    echo "Full {op_lower} output is saved at: $GCP_BUILD_LOG_DIR/build.log"
    echo "A permanent failure copy is saved at: $GCP_BUILD_LOG_DIR/build.log.failed"
    echo "Historical failure archive is saved at: $FAIL_LOG"
fi

GCP_LINKS_PENDING=false
BUILD_EXIT="$BUILD_EXIT" GCP_META_STATUS="$GCP_META_STATUS" python3 - <<'EOF_META' 2>/dev/null || GCP_LINKS_PENDING=true
import json
import os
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
        from shared.log_clean import clean_log_text
        raw_tail = Path(os.environ["GCP_BUILD_LOG"]).read_bytes()[-131072:].decode("utf-8", errors="replace")
        cleaned_lines = [l.strip() for l in clean_log_text(raw_tail).splitlines() if l.strip()]
        errs = [l for l in cleaned_lines[-150:] if any(k in l.lower() for k in ("failed:", "ninja: build stopped", "error:"))]
        root_err = "\\n".join(errs[-8:])
    except OSError:
        pass
result["cloud_synced"] = _update_gcp_metadata_build_status(status, root_err, result=result)
for target_path in (Path(os.environ["GCP_BUILD_RESULT_FILE"]), Path("{BUILD_RESULT_FILE}")):
    try:
        temporary = target_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(result), encoding="utf-8")
        temporary.replace(target_path)
    except OSError:
        pass
if links and not result["cloud_synced"]:
    print(">>> [WARN] The VM could not sync its upload links. The launcher can retry using its Google Cloud account.")
    raise SystemExit(1)
EOF_META

if [ "$BUILD_EXIT" -eq 0 ]; then
    _BUILD_STATE="succeeded"
elif [ "$BUILD_EXIT" -eq 130 ] || [ "$BUILD_EXIT" -eq 143 ] || [ -e "$GCP_BUILD_CANCEL_FILE" ] || [ -e /run/gcp-build-cancel-requested ]; then
    _BUILD_STATE="cancelled"
else
    _BUILD_STATE="failed"
fi

sudo rm -f "$GCP_BUILD_JOB_FILE" "$GCP_BUILD_CANCEL_FILE" 2>/dev/null || rm -f "$GCP_BUILD_JOB_FILE" "$GCP_BUILD_CANCEL_FILE" 2>/dev/null || true
rm -rf "$GCP_BUILD_FARM_DIR" 2>/dev/null || true

_vm_notify() {{
    PYTHONPATH="$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts" timeout 15 python3 - "$1" "$2" <<'EOF_VM_NOTIFY' 2>/dev/null || true
import sys
from shared.notify import notify_vm_status
notify_vm_status(sys.argv[1], reason=sys.argv[2])
EOF_VM_NOTIFY
}}

if [ "$_BUILD_STATE" != 'succeeded' ] || [ "$WRAPPER_SHUTDOWN" != 'true' ]; then
    sudo touch /run/gcp-build-keep-online 2>/dev/null || true
fi

REMAINING_JOBS=$(find /run/gcp-build-jobs -maxdepth 1 -name '*.json' 2>/dev/null | wc -l)
if [ "${{REMAINING_JOBS:-0}}" -eq 0 ]; then
    sudo rm -f /run/gcp-build-active 2>/dev/null || true
fi

if [ "${{REMAINING_JOBS:-0}}" -gt 0 ]; then
    echo -e "\\n\\033[1;36m>>> Other active job(s) still running ($REMAINING_JOBS); skipping VM auto-shutdown.\\033[0m"
elif [ "$_BUILD_STATE" = 'succeeded' ] && [ "$WRAPPER_SHUTDOWN" = 'true' ] && [ ! -e /run/gcp-build-keep-online ]; then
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
        rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced" "$GCP_BUILD_UPLOAD_FAILURES"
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
    elif [ -e /run/gcp-build-keep-online ]; then
        _vm_notify ONLINE "A parallel job requested keep-online, failed, or was cancelled. Keeping VM online (30-min idle watchdog active)."
        echo -e '\\n\\033[1;33m>>> Keeping VM online because an earlier parallel job had auto-shutdown disabled, failed, or was cancelled (30-min idle watchdog active).\\033[0m'
    else
        _vm_notify ONLINE "Auto-shutdown disabled for this {op_lower}. VM stays online and powers off after 30 minutes of idle."
        echo -e '\\033[1;36m>>> VM will remain alive and automatically power off after 30 minutes of idle.\\033[0m'
    fi
fi
rm -f "$GCP_BUILD_UPLOAD_LOG" "$GCP_BUILD_UPLOAD_LOG.synced" "$GCP_BUILD_UPLOAD_FAILURES" {shlex.quote(runner_self)}

echo -e '\\n\\033[1;36m============================================================\\033[0m'
echo -e "\\033[1;36m {op_cap} session finished (Exit code: $BUILD_EXIT). Closing tmux session...\\033[0m"
echo -e '\\033[1;36m============================================================\\033[0m'
sleep 1
"""


def _watch_failed_build_log(vm: dict, log_dir: str) -> None:
    safe_dir = "/".join(p for p in log_dir.strip("/").split("/") if p and p not in (".", "..")) or "misc"
    status_expr = f'"$HOME/build/{safe_dir}/build.status"'
    log_dir_expr = f'"$HOME/build/{safe_dir}"'
    deadline = time.monotonic() + 36 * 60 * 60
    saw_running = False
    while time.monotonic() < deadline:
        wait_while_mac_locked()
        try:
            state, _ = get_vm_state(vm)
            if state in VM_SHUTDOWN_STATES:
                return
            status = (vm_exec(vm, f"cat {status_expr} 2>/dev/null || true", check=False, timeout=10).stdout or "").upper()
            if "BUILD_STATUS: RUNNING" in status:
                saw_running = True
            elif saw_running and "BUILD_STATUS: FAILED" in status:
                from cli.infra.download import auto_download_failed_log
                resolved_dir = (vm_exec(vm, f"printf '%s' {log_dir_expr}", check=False, timeout=10).stdout or "").strip()
                auto_download_failed_log(vm, resolved_dir or f"build/{safe_dir}")
                return
            elif saw_running and ("BUILD_STATUS: SUCCESS" in status or "CANCELLED" in status):
                return
        except Exception:
            pass
        time.sleep(8)


def _norm_git_url(url: str) -> str:
    return (url or "").strip().rstrip("/").removesuffix(".git").lower()


def _expected_source_spec(target_type: str, target_name: str, version: str = "", kernel_flavor: str = "") -> dict:
    """Resolve expected manifest/repo URL, branches, and Android version for a target."""
    t_type = (target_type or "rom").lower().replace("-", "_")
    t_name = (target_name or "").strip()
    t_ver = str(version or "").strip()
    spec = {"url": "", "branches": set(), "version": t_ver}
    if not t_name or t_name.lower() == "all" or "," in t_name:
        return spec

    try:
        cfg_data = load_config(t_type)
        canonical = resolve_entry(cfg_data, t_name, kind=t_type)
        entry = cfg_data[canonical]
    except Exception:
        return spec

    if t_type == "rom":
        ver_cfg = (entry.get("versions") or {}).get(t_ver) or {}
        if ver_cfg.get("base_manifest_url"):
            spec["url"] = str(ver_cfg["base_manifest_url"])
        if ver_cfg.get("base_manifest_branch"):
            spec["branches"].add(str(ver_cfg["base_manifest_branch"]).strip())
    elif t_type == "kernel":
        ver_cfg = (entry.get("versions") or {}).get(t_ver) or {}
        if entry.get("kernel_repo_url"):
            spec["url"] = str(entry["kernel_repo_url"])
        if ver_cfg.get("kernel_branch"):
            spec["branches"].add(str(ver_cfg["kernel_branch"]).strip())
        if ver_cfg:
            try:
                for _fk, f_cfg in resolve_kernel_flavors(ver_cfg, entry, kernel_flavor):
                    if f_cfg.get("kernel_branch"):
                        spec["branches"].add(str(f_cfg["kernel_branch"]).strip())
            except Exception:
                pass
    elif t_type in ("recovery", "linux"):
        if entry.get("base_manifest_url"):
            spec["url"] = str(entry["base_manifest_url"])
        if entry.get("base_manifest_branch"):
            spec["branches"].add(str(entry["base_manifest_branch"]).strip())
    elif t_type == "port_rom":
        if not spec["version"] and entry.get("android_version"):
            spec["version"] = str(entry["android_version"]).strip()

    return spec


def _repo_meta_matches_expected(repo_meta: dict, exp: dict, *, target_type: str, target_version: str = "") -> bool | None:
    """Compare probed repo/manifest metadata against expected target spec.

    Returns True on positive match, False on definite version/manifest mismatch,
    or None when no manifest/branch metadata was present to decide.
    """
    if not isinstance(repo_meta, dict) or not repo_meta:
        return None
    t_type = (target_type or "").lower()
    exp_branches = {b.lower() for b in (exp.get("branches") or set()) if b}
    exp_url = _norm_git_url(exp.get("url") or "")
    t_ver = str(target_version or exp.get("version") or "").strip()

    if t_type == "kernel":
        src_url = _norm_git_url(repo_meta.get("src_url") or "")
        src_branch = (repo_meta.get("src_branch") or "").strip().lower()
        if src_url and exp_url and src_url != exp_url:
            return False
        if src_branch and exp_branches:
            return src_branch in exp_branches
        return None

    synced_branch = (repo_meta.get("synced_branch") or "").strip().lower()
    manifest_branch = (repo_meta.get("manifest_branch") or "").strip().lower()
    obs_branch = synced_branch or manifest_branch
    obs_url = _norm_git_url(repo_meta.get("manifest_url") or "")
    obs_android_ver = str(repo_meta.get("android_ver") or "").strip()

    if obs_url and exp_url and obs_url != exp_url:
        return False
    # synced_branch reflects the last completed `repo sync`; default.xml android_ver
    # reflects `manifest_branch` (the last `repo init`). When an aborted `repo init`
    # leaves manifest_branch != synced_branch, trust synced_branch over default.xml.
    init_diverged = bool(synced_branch and manifest_branch and synced_branch != manifest_branch)
    if obs_branch and exp_branches:
        if obs_branch in exp_branches:
            if not init_diverged and t_type == "rom" and t_ver and obs_android_ver and obs_android_ver != t_ver:
                return False
            return True
        return False
    if t_type == "rom" and t_ver and obs_android_ver and obs_android_ver != t_ver:
        return False
    return None


def _target_work_folder(target_type: str, name: str, version: str = "") -> str:
    raw = (target_type or "rom").lower()
    cfg_map = {"port-rom": "port_rom"}
    cfg_type = cfg_map.get(raw, raw)
    folder = get_work_folder(cfg_type, name, version)
    return Path(folder).name if folder else name.lower()


_BATCH_NAME_TOKENS = {"all", "multi", "batch"}


def _is_batch_target_name(name: str) -> bool:
    """Return True for ``all``/``multi``/``batch`` and comma-separated batch selections."""
    low = (name or "").strip().lower()
    return low in _BATCH_NAME_TOKENS or "," in low


def _expand_batch_targets(
    target_type: str,
    target_name: str,
    version: str = "",
    kernel_flavor: str = "",
) -> list[dict] | None:
    """Expand a batch selection into individual build sources.

    Returns ``None`` when ``target_name`` is a single target. Each entry contains
    the concrete ``type``/``name``/``version``/``work_folder`` so existing-source
    checks can match a disk that already holds any of the queued builds.
    """
    raw = (target_name or "").strip()
    if not _is_batch_target_name(raw):
        return None

    low = raw.lower()
    t_type = (target_type or "").lower()
    cfg_name = {"port-rom": "port_rom"}.get(t_type, t_type)
    try:
        data = load_config(cfg_name)
    except Exception:
        return []

    keys: list[str] = []
    if low in _BATCH_NAME_TOKENS:
        for key, cfg in data.items():
            if not isinstance(cfg, dict):
                continue
            versions = cfg.get("versions")
            if cfg_name == "rom" and isinstance(versions, dict) and str(version) and str(version) not in versions:
                continue
            keys.append(key)
    else:
        for item in (part.strip() for part in raw.split(",")):
            if not item:
                continue
            try:
                key = resolve_entry(data, item, cfg_name)
            except KeyError:
                continue
            if key not in keys:
                keys.append(key)

    entries: list[dict] = []
    for key in keys:
        entry_ver = str(version or "")
        work_folder = get_work_folder(cfg_name, key, entry_ver) or key.lower()
        entries.append({
            "type": t_type,
            "name": key,
            "version": entry_ver,
            "work_folder": Path(work_folder).name,
            "flavor": kernel_flavor if cfg_name == "kernel" else "",
        })
    return entries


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
    work_meta: dict | None = None,
    kernel_flavor: str = "",
) -> bool:
    batch_entries = _expand_batch_targets(target_type, target_name, version, kernel_flavor)
    if batch_entries is not None:
        # A batch reuses the disk when the previous build is one of the queued
        # targets; the remaining targets are built in place afterwards.
        return any(
            _is_same_build_source(
                prev_id, prev_clean, entry["type"], entry["name"], entry["version"],
                entry["work_folder"], dir_list, mount_point=mount_point,
                disk_mode=disk_mode, work_meta=work_meta, kernel_flavor=entry["flavor"],
            )
            for entry in batch_entries
        )

    t_type, t_name, t_ver = (target_type or "").lower(), (target_name or "").lower(), str(version or "").lower()
    p_clean, p_id = (prev_clean or "").lower(), (prev_id or "").lower()

    exp = _expected_source_spec(t_type, target_name, version, kernel_flavor)
    parts = p_id.split(":") if ":" in p_id else []
    p_type = parts[0] if len(parts) >= 2 else ""
    p_name = parts[1] if len(parts) >= 2 else ""
    p_ver = parts[2] if len(parts) >= 3 else ""

    if target_work_folder and target_work_folder in dir_list:
        repo_match = _repo_meta_matches_expected(work_meta or {}, exp, target_type=t_type, target_version=t_ver)
        if repo_match is not None:
            if repo_match:
                return True
            # Recovery workspaces are re-initialised by the builder, so a stale
            # manifest branch must not force a destructive disk format.
            return t_type == "recovery"
        if t_ver and p_ver and p_ver != t_ver:
            return False
        return True

    tid = f"{t_type}:{t_name}:{t_ver}" if t_ver else f"{t_type}:{t_name}"
    if p_id and p_id == tid:
        return True
    if p_id and p_type == t_type and p_name == t_name and t_ver and p_ver and p_ver != t_ver:
        return False

    if p_type and p_name and _target_work_folder(p_type, p_name, p_ver) == target_work_folder and target_work_folder:
        if t_ver and p_ver and p_ver != t_ver:
            return False
        return True
    if (t_type == "kernel" or mount_point == MOUNT_POINTS["kernel"]) and (
        p_type == "kernel" or target_work_folder in dir_list or any(
            token in p_clean for token in ("kernel", *load_config_tokens("kernel"))
        )
    ):
        if t_ver and p_ver and p_ver != t_ver:
            return False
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
        if t_ver and p_ver and p_ver != t_ver:
            return False
        return True
    if t_name and t_name in p_clean and (not t_ver or t_ver in p_clean or t_type in ("recovery", "linux", "port_rom", "port-rom")):
        return True
    if p_type and t_type and p_type == t_type == "rom" and p_name and t_name and t_name not in ("all",) and "," not in t_name and p_name != t_name:
        return False
    if disk_mode not in ("general", "shared-recovery"):
        if not p_id or any(k in p_clean for k in (t_type, t_name, f"aosp-{t_ver}", f"rom a{t_ver}")):
            return not (t_ver and p_ver and p_ver != t_ver)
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
    kernel_flavor: str = "",
) -> tuple[bool, bool, bool]:
    """Check if disk has data from another target; returns (proceed, clean_requested, full_format)."""
    if not sys.stdin.isatty():
        return True, False, False
    wf = _target_work_folder(target_type, target_name, version)
    py_code = (
        f"import configparser, os, json, re, shutil\nmp = {repr(mount_point)}\nwf = {repr(wf)}\nprev = ''\n"
        "tf = os.path.join(mp, '.gcp_build_target')\n"
        "if os.path.isfile(tf):\n  try: prev = open(tf, encoding='utf-8', errors='ignore').read().strip()\n  except Exception: pass\n"
        "used = ''\n"
        "try:\n  u = shutil.disk_usage(mp); used = f'{u.used/(1024**3):.1f}G / {u.total/(1024**3):.1f}G (Free: {u.free/(1024**3):.1f}G)'\nexcept Exception: pass\n"
        "ign = {'lost+found', '.gcp_build_target', 'swapfile', 'build.log', 'build.status', '.last_mount', '.upload_links.log'}\n"
        "try: dirs = [e for e in sorted(os.listdir(mp)) if e not in ign]\nexcept Exception: dirs = []\n"
        "has_swap = os.path.isfile(os.path.join(mp, 'swapfile'))\n"
        "wmeta = {}\n"
        "base_dir = os.path.join(mp, wf) if wf and os.path.isdir(os.path.join(mp, wf)) else mp\n"
        "mcfg = os.path.join(base_dir, '.repo', 'manifests.git', 'config')\n"
        "if os.path.isfile(mcfg):\n"
        "  cp = configparser.RawConfigParser(strict=False)\n"
        "  try:\n"
        "    cp.read(mcfg, encoding='utf-8')\n"
        "    if cp.has_option('remote \"origin\"', 'url'): wmeta['manifest_url'] = cp.get('remote \"origin\"', 'url').strip()\n"
        "    if cp.has_option('branch \"default\"', 'merge'): wmeta['manifest_branch'] = cp.get('branch \"default\"', 'merge').strip().removeprefix('refs/heads/')\n"
        "    if cp.has_option('repo \"syncstate.branch.default\"', 'merge'): wmeta['synced_branch'] = cp.get('repo \"syncstate.branch.default\"', 'merge').strip().removeprefix('refs/heads/')\n"
        "  except Exception: pass\n"
        "xp = os.path.join(base_dir, '.repo', 'manifests', 'default.xml')\n"
        "if os.path.isfile(xp):\n"
        "  try:\n"
        "    m_ver = re.search(r'refs/tags/android-(\\d+)', open(xp, encoding='utf-8', errors='ignore').read(16384))\n"
        "    if m_ver: wmeta['android_ver'] = m_ver.group(1)\n"
        "  except Exception: pass\n"
        "print(json.dumps({'prev': prev, 'used': used, 'dirs': dirs, 'has_swap': has_swap, 'work_meta': wmeta}))\n"
    )
    b64 = base64.b64encode(py_code.encode()).decode()
    out = (vm_exec(vm, f"printf '%s' '{b64}' | base64 -d | python3 -", check=False, timeout=30).stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except (json.JSONDecodeError, ValueError):
        data = {}

    dir_list: list[str] = data.get("dirs", [])
    if not dir_list:
        return True, False, False
    prev_clean = str(data.get("prev", "")).strip()
    prev_id = prev_clean.split("|")[0].strip().lower() if "|" in prev_clean else prev_clean.lower()
    if _is_same_build_source(
        prev_id=prev_id, prev_clean=prev_clean, target_type=target_type, target_name=target_name,
        version=version, target_work_folder=wf,
        dir_list=dir_list, mount_point=mount_point, disk_mode=disk_mode,
        work_meta=data.get("work_meta") or {}, kernel_flavor=kernel_flavor,
    ):
        return True, False, False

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

    has_swap = bool(data.get("has_swap"))
    prompt_msg = (
        f" Clean previous build folders on '{target_disk}' (keeps swapfile) before starting '{display}'? [y/N, default: N, e=abort]: "
        if has_swap else
        f" Format '{target_disk}' cleanly as ext4 (no swapfile found) before starting '{display}'? [y/N, default: N, e=abort]: "
    )
    try:
        answer = input(prompt_msg).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False, False, False
    if answer in ("e", "q", "quit", "exit"):
        print(">>> Build cancelled; existing workspace contents were kept.")
        return False, False, False
    if answer in ("y", "yes"):
        return (True, True, False) if has_swap else (True, False, True)
    return True, False, False


def _split_mount_relative(artifact_path: str) -> tuple[str, str, str]:
    """Split a remote path into ``(mount_kind, mount_prefix, relative_path)``."""
    normalized = str(artifact_path).replace("\\", "/")
    for mount in sorted(set(MOUNT_POINTS.values()), key=len, reverse=True):
        prefix = mount.rstrip("/") + "/"
        if normalized.startswith(prefix):
            kind = next((k for k, mp in MOUNT_POINTS.items() if mp == mount), "rom")
            return kind, prefix, normalized[len(prefix):]
    return "rom", "", normalized


def _reupload_workspace_kind(workspace: str) -> str:
    """Map a workspace folder name back to its configured target category."""
    if not workspace:
        return ""
    for cfg_name in ("kernel", "recovery", "port_rom", "linux", "rom"):
        try:
            data = load_config(cfg_name)
        except Exception:
            continue
        for cfg in data.values():
            if not isinstance(cfg, dict):
                continue
            versions = cfg.get("versions") or {}
            sub_entries = (
                [sub for sub in versions.values() if isinstance(sub, dict)]
                if versions else [cfg]
            )
            for sub in sub_entries:
                for work_dir in (sub.get("work_dir"), cfg.get("work_dir")):
                    if work_dir and Path(str(work_dir)).name == workspace:
                        return cfg_name
    return ""


def _resolve_reupload_disk(vm: dict, artifact_path: str) -> tuple[str, dict]:
    """Map an artifact path to its target category and disk.

    Re-upload selects artifacts from every mounted disk. A shared/general disk
    can be mounted under another target's mount point (for example /mnt/kernel
    while holding a ROM workspace), so the workspace folder and configured
    work_dir are more reliable than trusting the mount prefix alone.
    """
    fallback_kind, _prefix, rel_path = _split_mount_relative(artifact_path)
    normalized = str(artifact_path).replace("\\", "/")
    target_type = ""
    if kernel_artifact_target(Path(normalized).name):
        target_type = "kernel"
    if not target_type and "/" in rel_path:
        target_type = _reupload_workspace_kind(rel_path.split("/", 1)[0])
    target_type = target_type or fallback_kind
    return target_type, resolve_build_disk(vm, target_type)


def _remap_reupload_path(artifact_path: str, mount_point: str) -> str:
    """Keep the artifact path under the mount point used by the resolved disk."""
    _kind, prefix, rel_path = _split_mount_relative(artifact_path)
    if not prefix or not mount_point:
        return str(artifact_path)
    destination = mount_point.rstrip("/") + "/"
    normalized = str(artifact_path).replace("\\", "/")
    if normalized.startswith(destination):
        return normalized
    return destination + rel_path


def _snap_has_target_source(
    snap: dict,
    *,
    target_type: str,
    target_name: str,
    version: str,
    target_work_folder: str,
    mount_point: str,
    disk_mode: str,
    kernel_flavor: str = "",
) -> bool:
    batch_entries = _expand_batch_targets(target_type, target_name, version, kernel_flavor)
    if batch_entries is not None:
        return any(
            _snap_has_target_source(
                snap, target_type=entry["type"], target_name=entry["name"],
                version=entry["version"], target_work_folder=entry["work_folder"],
                mount_point=mount_point, disk_mode=disk_mode,
                kernel_flavor=entry["flavor"],
            )
            for entry in batch_entries
        )

    t_type = (target_type or "").lower()
    t_low = (target_name or "").lower()
    t_ver = str(version or "").strip()

    exp = _expected_source_spec(t_type, target_name, t_ver, kernel_flavor)
    tid = f"{t_type}:{t_low}:{t_ver.lower()}" if (t_low and t_ver) else (f"{t_type}:{t_low}" if t_low else t_type)
    prev_clean = str(snap.get("prev") or "").strip()
    prev_id = prev_clean.split("|")[0].strip().lower() if "|" in prev_clean else prev_clean.lower()
    prev_parts = prev_id.split(":") if ":" in prev_id else []
    p_ver = prev_parts[2] if len(prev_parts) >= 3 else ""

    dirs = snap.get("dirs") or []
    work_dirs = snap.get("work_dirs") or {}
    if target_work_folder:
        wf_info = work_dirs.get(target_work_folder)
        if wf_info and (wf_info.get("has_repo") or int(wf_info.get("entries") or 0) > 0):
            repo_match = _repo_meta_matches_expected(wf_info, exp, target_type=t_type, target_version=t_ver)
            if repo_match is not None:
                if repo_match:
                    return True
                # Recovery workspaces are re-initialised by the builder, so a
                # stale manifest branch must not force a destructive format of
                # a valid per-flavor workspace folder.
                return t_type == "recovery"
            if t_ver and p_ver and p_ver != t_ver.lower():
                return False
            return bool(wf_info.get("has_repo")) or prev_id == tid

    root_repo = snap.get("root_repo") or {}
    if root_repo:
        root_match = _repo_meta_matches_expected(root_repo, exp, target_type=t_type, target_version=t_ver)
        if root_match is not None:
            return root_match

    if prev_id and prev_id == tid:
        return True
    if t_type == "kernel" and "src" in dirs and work_dirs.get("src", {}).get("entries", 0) > 0:
        if t_ver and p_ver and p_ver != t_ver.lower():
            return False
        return True
    if t_type == "recovery" and ".repo" in dirs and (not prev_id or prev_id.startswith(f"{t_type}:{t_low}")):
        return True
    return False


def _format_disk_summary_line(idx: int, snap: dict, sizes_gb: dict[str, int]) -> str:
    disk = snap["disk"]
    usage = snap.get("used_str") or (
        f"unformatted ({sizes_gb.get(disk, 0)}G)" if not snap.get("has_fs") else f"{sizes_gb.get(disk, 0)}G"
    )
    dirs = snap.get("dirs") or []
    work_dirs = snap.get("work_dirs") or {}
    if not dirs:
        action_note = "empty"
        contents = "(empty)"
    else:
        has_swap = bool(snap.get("has_swap"))
        action_note = "swap: yes -> clean folders" if has_swap else "swap: no -> full format"
        prev = str(snap.get("prev") or "").strip()
        prev_disp = prev.split("|")[1].strip() if "|" in prev else ""
        dir_tags: list[str] = []
        for d in dirs[:5]:
            winfo = work_dirs.get(d) or {}
            s_br = (winfo.get("synced_branch") or "").strip()
            m_br = (winfo.get("manifest_branch") or "").strip()
            br = s_br or m_br or (winfo.get("src_branch") or "").strip()
            av = (winfo.get("android_ver") or "").strip()
            if s_br and m_br and s_br != m_br:
                init_tag = f"{m_br}/A{av}" if av else m_br
                dir_tags.append(f"{d}[{s_br}, init:{init_tag}]")
            elif br and av:
                dir_tags.append(f"{d}[{br}/A{av}]")
            elif br:
                dir_tags.append(f"{d}[{br}]")
            elif av:
                dir_tags.append(f"{d}[A{av}]")
            else:
                dir_tags.append(d)
        top = " ".join(dir_tags)
        contents = f"{top} [{prev_disp}]" if prev_disp else top
    mnt_note = f" [mounted: {snap['mounted_at']}]" if snap.get("mounted_at") else ""
    return f"   {idx}) {disk:<17} | {usage} | {action_note} | {contents}{mnt_note}"


def _prepare_result_for_disk(
    cdisk: str,
    mount_point: str,
    cmode: str,
    snap: dict,
    *,
    force_prepare: bool = False,
    keep_existing: bool = False,
) -> dict:
    has_data = bool(snap.get("dirs") or [])
    has_swap = bool(snap.get("has_swap"))
    if keep_existing or (not has_data and not force_prepare):
        return {
            "disk": cdisk, "mount_point": mount_point, "mode": cmode,
            "clean_workspace": False, "full_format": False, "checked": True,
        }
    if has_swap:
        return {
            "disk": cdisk, "mount_point": mount_point, "mode": cmode,
            "clean_workspace": True, "full_format": False, "checked": True,
        }
    return {
        "disk": cdisk, "mount_point": mount_point, "mode": cmode,
        "clean_workspace": False, "full_format": True, "checked": True,
    }


def _choose_disk_from_candidates(
    vm: dict,
    *,
    cand_info: dict,
    target_type: str,
    target_name: str,
    version: str,
    target_label: str,
    branch: str,
    format_disk: bool,
    is_reupload: bool,
    reupload_path: str | None = None,
    kernel_flavor: str = "",
) -> dict | None:
    """Inspect multiple existing disks (e.g. gcp-rom-disk & gcp-general-disk) and pick/prepare one."""
    mount_point = cand_info["mount_point"]
    disks = cand_info["disks"]
    modes = cand_info["modes"]
    sizes_gb = cand_info.get("sizes_gb") or {}

    rel_path = ""
    if is_reupload and reupload_path:
        norm = str(reupload_path).replace("\\", "/")
        prefix = mount_point.rstrip("/") + "/"
        rel_path = norm[len(prefix):] if norm.startswith(prefix) else ""

    inspected = inspect_disks_on_vm(vm, disks, check_rel_path=rel_path)
    if not inspected:
        return None

    if is_reupload:
        pool = inspected
        if target_name and target_name.lower() != "all" and "," not in target_name:
            wf = _target_work_folder(target_type, target_name, version)
            source_matching = [
                snap for snap in inspected
                if _snap_has_target_source(
                    snap, target_type=target_type, target_name=target_name, version=version,
                    target_work_folder=wf, mount_point=mount_point,
                    disk_mode=modes.get(snap["disk"], "general"),
                    kernel_flavor=kernel_flavor,
                )
            ]
            if not source_matching:
                return None
            pool = source_matching
        for snap in pool:
            if snap.get("has_rel_path"):
                return {
                    "disk": snap["disk"], "mount_point": mount_point,
                    "mode": modes.get(snap["disk"], "general"),
                    "clean_workspace": False, "full_format": False, "checked": True,
                }
        return None

    wf = _target_work_folder(target_type, target_name, version)
    display = target_label or branch
    matching = [
        snap for snap in inspected
        if _snap_has_target_source(
            snap, target_type=target_type, target_name=target_name, version=version,
            target_work_folder=wf, mount_point=mount_point,
            disk_mode=modes.get(snap["disk"], "general"),
            kernel_flavor=kernel_flavor,
        )
    ]

    if len(matching) == 1:
        chosen = matching[0]
        cdisk = chosen["disk"]
        src_desc = "" if _is_batch_target_name(target_name) else f" ({wf}/)" if wf else ""
        print(f">>> Found existing '{display}' source{src_desc} on '{cdisk}' ({chosen.get('used_str') or 'ready'}).")
        print(f">>> Selecting '{cdisk}' -> {mount_point} (other disk mounts will be updated if needed).")
        return _prepare_result_for_disk(
            cdisk, mount_point, modes.get(cdisk, "general"), chosen,
            force_prepare=bool(format_disk), keep_existing=not bool(format_disk),
        )

    if len(matching) >= 2:
        default_snap = next((s for s in matching if s.get("mounted_at") == mount_point), matching[0])
        if not sys.stdin.isatty():
            return _prepare_result_for_disk(
                default_snap["disk"], mount_point, modes.get(default_snap["disk"], "general"),
                default_snap, force_prepare=bool(format_disk), keep_existing=not bool(format_disk),
            )
        print(f"\n>>> Found existing '{display}' source on multiple disks:")
        for idx, snap in enumerate(matching, 1):
            print(_format_disk_summary_line(idx, snap, sizes_gb))
        def_idx = matching.index(default_snap) + 1
        try:
            ans = input(f" Select disk to use [1-{len(matching)}, q=abort, default: {def_idx}]: ").strip().lower() or str(def_idx)
        except (EOFError, KeyboardInterrupt):
            return {"cancelled": True}
        if ans in ("q", "quit", "e", "exit"):
            return {"cancelled": True}
        if not ans.isdigit() or not (1 <= int(ans) <= len(matching)):
            print(">>> Invalid disk selection; cancelling.")
            return {"cancelled": True}
        chosen = matching[int(ans) - 1]
        return _prepare_result_for_disk(
            chosen["disk"], mount_point, modes.get(chosen["disk"], "general"), chosen,
            force_prepare=bool(format_disk), keep_existing=not bool(format_disk),
        )

    # Source was not found on any candidate disk.
    empty_snaps = [s for s in inspected if not (s.get("dirs") or [])]
    if not sys.stdin.isatty():
        chosen = empty_snaps[0] if empty_snaps else inspected[0]
        return _prepare_result_for_disk(
            chosen["disk"], mount_point, modes.get(chosen["disk"], "general"),
            chosen, force_prepare=bool(format_disk), keep_existing=False,
        )

    src_note = "" if _is_batch_target_name(target_name) else (f" ('{wf}/')" if wf else "")
    print(f"\n>>> Existing source for '{display}'{src_note} was not found on any storage disk:")
    for idx, snap in enumerate(inspected, 1):
        print(_format_disk_summary_line(idx, snap, sizes_gb))

    if empty_snaps and not format_disk:
        def_idx = inspected.index(empty_snaps[0]) + 1
        prompt_str = (
            f" Choose disk to use / clean or format [1-{len(inspected)}, 1k-{len(inspected)}k=keep & share, q=abort, default: {def_idx}]: "
        )
    else:
        def_idx = None
        any_swap = any(s.get("has_swap") for s in inspected if s.get("dirs"))
        all_swap = all(s.get("has_swap") for s in inspected if s.get("dirs")) and any_swap
        action_word = "clean folders (keep swapfile)" if all_swap else ("clean/format" if any_swap else "format")
        prompt_str = (
            f" Choose disk to {action_word} [1-{len(inspected)}, 1k-{len(inspected)}k=keep & share, q=abort]: "
        )
    try:
        raw_ans = input(prompt_str).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(">>> Build cancelled.")
        return {"cancelled": True}

    if not raw_ans and def_idx is not None:
        raw_ans = str(def_idx)
    if raw_ans in ("q", "quit", "e", "exit", ""):
        print(">>> Build cancelled; existing disk contents were kept.")
        return {"cancelled": True}

    keep_existing = raw_ans.endswith("k")
    num_part = raw_ans[:-1] if keep_existing else raw_ans
    if not num_part.isdigit() or not (1 <= int(num_part) <= len(inspected)):
        print(">>> Invalid selection; build cancelled.")
        return {"cancelled": True}

    chosen = inspected[int(num_part) - 1]
    cdisk = chosen["disk"]
    cmode = modes.get(cdisk, "general")
    res = _prepare_result_for_disk(
        cdisk, mount_point, cmode, chosen,
        force_prepare=bool(format_disk) or not keep_existing,
        keep_existing=keep_existing,
    )
    if res["clean_workspace"]:
        print(f">>> '{cdisk}' has swapfile: old folders will be cleaned (keeping swapfile).")
    elif res["full_format"]:
        print(f">>> '{cdisk}' has no swapfile: disk will be fully formatted (ext4) before building.")
    elif keep_existing and (chosen.get("dirs") or []):
        print(f">>> Keeping existing data on '{cdisk}' and sharing storage.")
    else:
        print(f">>> Selected empty disk '{cdisk}' -> {mount_point}.")
    return res


def _probe_linux_prebuilt_android(vm: dict, linux_key: str, device: str, variant: str, work_dir: str) -> bool:
    """Return True only when Android HAL build completed successfully for this OS, device, and variant."""
    linux_cfg = load_config("linux").get(linux_key, {})
    os_type = str(linux_cfg.get("os_type") or "").lower()
    if not work_dir or not device or "," in device or device.lower() == "all":
        return False
    wd = work_dir.rstrip("/")
    prod = f"{wd}/out/target/product/{device}"
    marker = f"{wd}/out/.hal_done_{os_type}_{device}"
    checks = [
        f"[ -f {shlex.quote(marker)} ]",
        f"grep -qxF {shlex.quote(f'variant={variant}')} {shlex.quote(marker)}",
    ]
    if os_type == "sailfish":
        ds = f"{wd}/out/droid-system-imgs/{device}"
        reqs = [*(f"{ds}/{p}.img" for p in ("system", "vendor", "odm", "product", "system_ext")), f"{prod}/hybris-boot.img", f"{prod}/dtbo.img"]
        checks.extend(f"[ -s {shlex.quote(p)} ]" for p in reqs)
    elif os_type == "ubuntu":
        stage = f"{wd}/out/ubuntu-touch-{device}"
        reqs = [f"{stage}/vendor.img", f"{stage}/odm.img", f"{stage}/android-system.img", f"{prod}/dtb.img"]
        checks.extend(f"[ -s {shlex.quote(p)} ]" for p in reqs)
        checks.append(
            f"( [ -s {shlex.quote(prod + '/obj/KERNEL_OBJ/arch/arm64/boot/Image.gz')} ] || [ -s {shlex.quote(prod + '/kernel')} ] )"
        )
    elif os_type == "droidian":
        reqs = [f"{prod}/{p}.img" for p in ("system", "vendor", "odm", "dtbo", "dtb")]
        checks.extend(f"[ -s {shlex.quote(p)} ]" for p in reqs)
        checks.append(
            f"( [ -s {shlex.quote(prod + '/obj/KERNEL_OBJ/arch/arm64/boot/Image.gz')} ] || [ -s {shlex.quote(prod + '/kernel')} ] )"
        )
    else:
        return False
    res = vm_exec(vm, " && ".join(checks), check=False, timeout=20)
    return res.returncode == 0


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
    skip_hal: bool = False,
    kernel_flavor: str = "",
    donor_input: str = "",
    base_source: str = "auto",
    permissive: bool = True,
    reupload_path: str | None = None,
    reupload_remote_subdir: str | None = None,
    reupload_extra_paths: list[str] | None = None,
) -> bool:
    """Deploy and launch a build pipeline inside the remote tmux session."""
    target_type = (target_type or "rom").lower()
    is_reupload = bool(reupload_path)
    source_name = (name or "").strip()

    from cli.infra.monitor import list_active_jobs

    active_jobs = list_active_jobs(vm)["jobs"] if get_vm_state(vm)[0] == "RUNNING" else []
    if is_reupload and active_jobs:
        print(">>> [ERROR] Active build job(s) are running; wait for them to finish before starting a re-upload.")
        return False

    # Re-upload mode: skip builder spec resolution, use inline spec
    if is_reupload:
        artifact_name = Path(reupload_path).name
        target_type, resolved = _resolve_reupload_disk(vm, reupload_path)
        reupload_path = _remap_reupload_path(reupload_path, resolved["mount_point"])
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
        for extra_path in reupload_extra_paths or []:
            remapped_extra = _remap_reupload_path(extra_path, resolved["mount_point"])
            if remapped_extra and remapped_extra != reupload_path:
                args.extend(["--reupload-extra", remapped_extra])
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

    print(f"\n>>> Initializing VM and storage ({mount_point})...")
    if not ensure_vm_online(vm):
        print(">>> Error: Could not prepare the VM.")
        return False

    from cli.infra.tool import sync_env_to_vm, sync_sf_key_to_vm

    if not sync_env_to_vm(vm):
        print(">>> Error: Could not sync the local environment to the VM; refusing to start.")
        return False
    if sf_upload:
        sync_sf_key_to_vm(vm)

    multi_disk_checked = False
    clean_workspace = False
    full_format_disk = False
    target_cat = target_type if is_reupload else (str(version or "rom") if target_type == "rom" else target_type)
    cand_info = candidate_build_disks(vm, target_cat, include_rom_fallback=is_reupload)
    if len(cand_info.get("disks", [])) >= 2:
        choice = _choose_disk_from_candidates(
            vm,
            cand_info=cand_info,
            target_type=target_type,
            target_name=(source_name or name) if is_reupload else name,
            version=str(version),
            target_label=target_label,
            branch=branch,
            format_disk=format_disk,
            is_reupload=is_reupload,
            reupload_path=reupload_path,
            kernel_flavor=kernel_flavor,
        )
        if choice:
            if choice.get("cancelled"):
                return False
            target_disk = choice["disk"]
            mount_point = choice["mount_point"]
            disk_mode = choice["mode"]
            clean_workspace = bool(choice.get("clean_workspace"))
            full_format_disk = bool(choice.get("full_format"))
            multi_disk_checked = bool(choice.get("checked"))
        elif is_reupload:
            print(f">>> Error: Could not locate re-upload artifact '{reupload_path}' on any build disk.")
            return False

    if full_format_disk and not is_reupload:
        busy_on_disk = next((j for j in active_jobs if j.get("disk") == target_disk), None)
        if busy_on_disk:
            print(
                f">>> [ERROR] Cannot format '{target_disk}': active job "
                f"'{busy_on_disk.get('label') or busy_on_disk.get('job_id')}' is using it."
            )
            return False
        if not format_disk_gcp(vm, target_disk):
            print(f">>> Error: Could not format '{target_disk}'.")
            return False

    if not is_reupload:
        mount_point = resolve_safe_mount_point(vm, target_disk, mount_point, active_jobs=active_jobs)
        wf = _target_work_folder(target_type, name, str(version))
        effective_work_dir = f"{mount_point.rstrip('/')}/{wf}" if wf else mount_point.rstrip("/")
        collision = next(
            (
                j for j in active_jobs
                if str(j.get("work_dir") or "").rstrip("/") == effective_work_dir.rstrip("/")
                and effective_work_dir
            ),
            None,
        )
        if collision:
            print("=" * 65)
            print("                 WORKSPACE ALREADY IN USE")
            print("=" * 65)
            print(f" [ERROR] Workspace '{effective_work_dir}' is already active:")
            print(f" Job     : {collision.get('label') or collision.get('job_id')} [{collision.get('phase') or 'RUNNING'}]")
            print(f" Session : {collision.get('tmux_session')}")
            print(" Tip     : Pick a different ROM/recovery/kernel or wait for this job to finish.")
            print("=" * 65)
            return False
        same_disk = next((j for j in active_jobs if j.get("disk") == target_disk), None)
        if same_disk:
            print(
                f">>> [WARN] Disk '{target_disk}' is already used by '{same_disk.get('label') or same_disk.get('job_id')}'. "
                "Continuing because workspace paths differ — watch disk space & I/O."
            )
        elif active_jobs:
            mode_note = (
                "Kernel will sync & compile in parallel (gentle priority when Soong is busy)."
                if target_type == "kernel"
                else "Sources will sync in parallel; Soong compilation will wait for the active build lock."
            )
            print(f">>> [PARALLEL] {len(active_jobs)} active job(s) already running. {mode_note}")
    else:
        effective_work_dir = ""

    if not ensure_running(vm, target_disk, mount_point, active_jobs=active_jobs):
        print(">>> Error: Could not prepare the VM or build disk.")
        return False

    deploy_watchdog(vm)
    if not is_reupload:
        ensure_and_report_swap(vm, mount_point)

    sync_build_tools_to_vm(vm, label="upload tools and configs" if is_reupload else "build tools and configs")

    if not multi_disk_checked:
        if format_disk:
            if is_reupload:
                print(">>> [REUPLOAD] Ignoring format request; the source artifact must be preserved.")
            else:
                has_swap = vm_exec(vm, f"test -f {shlex.quote(mount_point + '/swapfile')}", check=False, timeout=15).returncode == 0
                if has_swap:
                    clean_workspace = True
                else:
                    if not format_disk_gcp(vm, target_disk):
                        print(f">>> Error: Could not format '{target_disk}'.")
                        return False
                    if not ensure_running(vm, target_disk, mount_point):
                        print(">>> Error: Could not remount formatted build disk.")
                        return False
        elif not is_reupload:
            proceed, clean_workspace, single_full_format = _check_existing_disk_data(
                vm, target_disk=target_disk, mount_point=mount_point, branch=branch,
                target_label=target_label, target_type=target_type, target_name=name,
                version=str(version), disk_mode=disk_mode, kernel_flavor=kernel_flavor,
            )
            if not proceed:
                return False
            if single_full_format:
                if not format_disk_gcp(vm, target_disk):
                    print(f">>> Error: Could not format '{target_disk}'.")
                    return False
                if not ensure_running(vm, target_disk, mount_point):
                    print(">>> Error: Could not remount formatted build disk.")
                    return False

    if (
        target_type == "linux"
        and not is_reupload
        and not clean_workspace
        and not full_format_disk
        and not skip_hal
        and sys.stdin.isatty()
        and _probe_linux_prebuilt_android(vm, name.lower(), device, variant, effective_work_dir)
    ):
        print(f"\n>>> Found existing Android base images for {target_label} ({device}) in {effective_work_dir}.")
        print("   1) Continue from boot / SDK / rootfs (skip Android rebuild, refresh adaptation repo)")
        print("   2) Rebuild Android from scratch (sync & recompile everything)")
        try:
            ans = input(" Select action [1-2, q=abort, default: 1]: ").strip().lower() or "1"
        except (EOFError, KeyboardInterrupt):
            return False
        if ans in ("q", "quit", "e", "exit"):
            return False
        if ans == "1":
            skip_hal = True
            print(">>> Skipping Android rebuild; continuing directly from boot / SDK / rootfs.")
        elif ans != "2":
            print(">>> Invalid selection; cancelling.")
            return False

    if skip_hal and "--skip-hal" not in args:
        args.append("--skip-hal")

    args.append("--sf" if sf_upload else "--no-sf")
    args.append("--gofile" if gofile_upload else "--no-gofile")

    log_subpath = _build_log_subpath(target_type, name, str(version), is_reupload=is_reupload)
    run_id = uuid4().hex
    job_id = _make_job_id(target_type, name or device, run_id)
    tmux_session = f"build-{job_id}"
    runner_path = f"/tmp/gcp_build_runner_{job_id}.sh"
    notify_target_desc = _notify_target_desc_for_args(args)
    runner = _runner_script(
        command=" ".join(shlex.quote(a) for a in args), branch=branch, mount_point=mount_point,
        variant=variant, sf_upload=sf_upload, gofile_upload=gofile_upload,
        auto_shutdown=auto_shutdown, build_label=build_label,
        win_label=win_label, device=device, target_label=target_label,
        detail_label=detail_label, target_id=target_id, run_id=run_id,
        log_subpath=log_subpath, target_disk=target_disk,
        is_reupload=is_reupload, clean_workspace=clean_workspace,
        notify_target_desc=notify_target_desc,
        job_id=job_id, tmux_session=tmux_session, work_dir=effective_work_dir,
    )
    runner_b64 = base64.b64encode(runner.encode()).decode()

    start_desc = f"re-upload ({name})" if is_reupload else f"{build_label} ({name})"
    print(f"\n>>> Starting {start_desc} in tmux session '{tmux_session}' on VM...")
    print("Tip: Detach anytime with Ctrl+B then D.\n")

    launch_cmd = (
        f"printf '%s' '{runner_b64}' | base64 -d > {shlex.quote(runner_path)} && "
        f"chmod +x {shlex.quote(runner_path)} && "
        f"{{ tmux kill-session -t {shlex.quote(tmux_session)} 2>/dev/null || true; }} && "
        f"tmux new-session -d -s {shlex.quote(tmux_session)} {shlex.quote(f'bash {runner_path}')}"
    )
    try:
        res = vm_exec(vm, launch_cmd, check=False, timeout=90)
    except KeyboardInterrupt:
        print(
            f"\n>>> [CANCELLED] Launch interrupted before handoff — cancelling remote '{tmux_session}' session...",
            flush=True,
        )
        cancelled_cleanly = False
        try:
            from cli.infra.monitor import stop_active_build

            cancelled_cleanly = stop_active_build(vm, job_id=job_id)
        except Exception as exc:
            print(f">>> [WARN] Graceful cancel failed: {exc}", flush=True)
        if cancelled_cleanly:
            print(">>> Remote launch cancelled cleanly.", flush=True)
            return False
        abort_cmd = _abort_launch_cmd(notify_target_desc, job_id=job_id, tmux_session=tmux_session)
        try:
            vm_exec(vm, abort_cmd, check=False, timeout=60)
            print(">>> Remote launch aborted cleanly.", flush=True)
        except Exception:
            print(">>> [WARN] Could not confirm remote abort; check Dashboard option 10 (Stop Active Build).", flush=True)
        return False
    if res.returncode != 0:
        print("[ERROR] Could not create the remote tmux build session.")
        print((res.stderr or res.stdout or "").strip())
        return False

    if not is_reupload:
        threading.Thread(
            target=_watch_failed_build_log, args=(vm, log_subpath),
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
        print(f"\nConnecting to live {'re-upload' if is_reupload else 'build'} session '{tmux_session}' in tmux... (Detach: Ctrl+B then D)\n")
        try:
            attach_tmux_session(
                vm,
                on_complete=_show_build_links if auto_shutdown else None,
                op_label="re-upload" if is_reupload else "build",
                session_name=tmux_session,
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

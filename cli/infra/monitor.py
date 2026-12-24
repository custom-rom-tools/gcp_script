"""Live Build Monitoring, Remote Status Collection & Log Scanning."""

from __future__ import annotations

import json
import shlex
import tempfile
import time
from pathlib import Path

from cli.infra.gcloud import run_gcloud
from cli.infra.ssh import VM_SHUTDOWN_STATES, get_vm_state, is_mac_screen_locked, is_vm_running, reset_ssh_control_sockets, vm_exec, vm_exec_tty, wait_for_ssh_reconnect, wait_while_mac_locked
from shared.config import get_build_defaults, load_config

BUILD_MOUNTS = {
    target: get_build_defaults(target)["disk_mount"].rstrip("/")
    for target in ("rom", "recovery", "kernel", "linux", "port_rom")
}
STATUS_PATHS = " ".join(f"{mount}/build.status" for mount in BUILD_MOUNTS.values()) + " /tmp/build.status"
LOG_PATHS = " ".join(f"{mount}/build.log" for mount in BUILD_MOUNTS.values()) + " /tmp/build.log"
_DISK_CONFIG = load_config("vm_preset")["disks"]
_ROM_DISK_DEVICES = " ".join(
    shlex.quote(f"/dev/disk/by-id/google-{_DISK_CONFIG[key]['device_name']}")
    for key in ("rom", "general")
)
_MOUNT_CHECKS = " && ".join(
    f"! mountpoint -q {shlex.quote(mount)}"
    for mount in BUILD_MOUNTS.values()
)
_ROM_MOUNT = shlex.quote(BUILD_MOUNTS["rom"])

_STATUS_SCRIPT = r"""
_newest_file() {
  ls -t "$@" 2>/dev/null | head -n 1
}

ACTIVE_DIR=""
[ -f "$HOME/build/.active_dir" ] && ACTIVE_DIR=$(cat "$HOME/build/.active_dir" 2>/dev/null || true)

STATUS_FILE=""
if [ -n "$ACTIVE_DIR" ] && [ -f "$ACTIVE_DIR/build.status" ]; then
  STATUS_FILE="$ACTIVE_DIR/build.status"
else
  STATUS_FILE=$(find "$HOME/build" -maxdepth 4 -type f -name 'build.status' -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n 1 | cut -d' ' -f2-)
fi
if [ -z "$STATUS_FILE" ]; then
  STATUS_FILE=$(_newest_file """ + STATUS_PATHS + r""")
fi

ST="NO ACTIVE BUILD (Wait or Launch)"
BUILD_DIR=""
if [ -n "$STATUS_FILE" ] && [ -f "$STATUS_FILE" ]; then
  ST=$(cat "$STATUS_FILE")
  BUILD_DIR=$(dirname "$STATUS_FILE")
fi

if [ -n "$BUILD_DIR" ] && [ -f "$BUILD_DIR/build.log" ]; then
  LOG="$BUILD_DIR/build.log"
else
  LOG=$(find "$HOME/build" -maxdepth 4 -type f -name 'build.log' -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n 1 | cut -d' ' -f2-)
  [ -z "$LOG" ] && LOG=$(_newest_file """ + LOG_PATHS + r""")
fi

PROCS_COUNT=$(pgrep -fa '[s]oong_ui|[s]oong_build|[n]inja|[c]kati|[r]epo/main\.py|[m]kfs\.|[c]lang|[c]cache|[r]sync|[c]url|[a]ria2c|[p]ayload-dumper-go|[m]ke2fs|[b]rotli' 2>/dev/null | grep -vE 'bash -c|pgrep' | wc -l)
RUNNER_COUNT=$(ps -eo args= | grep -E '^([^ ]*/)?(bash|sh) /tmp/gcp_build_runner(_[^ ]+)?[.]sh($| )|^([^ ]*/)?python[0-9.]* /tmp/(gcp_build_script[.]py|gcp_farm_run_[^/]+/scripts/build[.]py)($| )' | wc -l)
if echo "$ST" | grep -qi "RUNNING" && [ "$PROCS_COUNT" -eq 0 ] && [ "$RUNNER_COUNT" -eq 0 ]; then
  ST="STOPPED / KILLED (Interrupted - check logs)"
fi

WD="INACTIVE"
[ -f /run/idle_watchdog.status ] && WD=$(cat /run/idle_watchdog.status)

_sum_net() {
  rx=0; tx=0
  while IFS=: read -r iface line; do
    [ -z "$line" ] && continue
    iface=$(printf "%s" "$iface" | tr -d " ")
    case "$iface" in
      ""|lo|veth*|docker*|br-*|virbr*) continue ;;
    esac
    set -- $line
    rx=$((rx + ${1:-0}))
    tx=$((tx + ${9:-0}))
  done < /proc/net/dev
  echo "$rx $tx"
}
read -r R1 T1 <<EOF_N1
$(_sum_net)
EOF_N1
sleep 1
read -r R2 T2 <<EOF_N2
$(_sum_net)
EOF_N2
NET_SPEED=$(awk -v dr="$((R2 - R1))" -v dt="$((T2 - T1))" "function fmt(b){if(b>=1048576)return sprintf(\"%.1f MB/s\",b/1048576);if(b>=1024)return sprintf(\"%.0f KB/s\",b/1024);return sprintf(\"%.0f B/s\",b)}BEGIN{if(dr<0)dr=0;if(dt<0)dt=0;printf \"DL %s | UL %s\",fmt(dr),fmt(dt)}" 2>/dev/null || echo "N/A")

LOG_SIZE="N/A"
PROGRESS="N/A"
LAST_LINES=""
ROOT_ERR=""
if [ -n "$LOG" ] && [ -f "$LOG" ]; then
  LOG_SIZE=$(du -h "$LOG" 2>/dev/null | cut -f1)
  CLEAN_TAIL=$(
    if [ -f "$HOME/.gcp_farm/shared/log_clean.py" ]; then
      tail -c 262144 "$LOG" 2>/dev/null | python3 "$HOME/.gcp_farm/shared/log_clean.py" 2>/dev/null
    else
      tail -c 262144 "$LOG" 2>/dev/null | tr "\r" "\n" | sed -E "s/\x1b\[[0-9;?]*[A-Za-z]//g"
    fi
  )
  PROGRESS=$(printf "%s\n" "$CLEAN_TAIL" | grep -E "^\[ *[0-9]+%|^Syncing:|Fetching:|Checking out:|Checking for bloat:" | tail -n 1 | cut -c1-220)
  LAST_LINES=$(printf "%s\n" "$CLEAN_TAIL" | grep -v "^$" | tail -n 20 | cut -c1-300)
  ROOT_ERR=$(printf "%s\n" "$CLEAN_TAIL" | grep -iE "FAILED:|ninja: build stopped|(^|[[:space:]])error:" | tail -n 3 | cut -c1-300)
fi

TARGET_LABEL=""
if [ -n "$BUILD_DIR" ] && [ -f "$BUILD_DIR/.gcp_build_target" ]; then
  TARGET_LABEL=$(cat "$BUILD_DIR/.gcp_build_target" 2>/dev/null)
fi

echo "===META_START==="
echo "STATUS: $ST"
echo "STATUS_FILE: $STATUS_FILE"
echo "BUILD_DIR: $BUILD_DIR"
echo "TARGET: $TARGET_LABEL"
echo "PROCS_COUNT: $PROCS_COUNT"
echo "WATCHDOG: $WD"
echo "NET_SPEED: $NET_SPEED"
echo "PROGRESS: $PROGRESS"
echo "LOG_PATH: $LOG"
echo "LOG_SIZE: $LOG_SIZE"
echo "===META_END==="
echo "===ERROR_START==="
echo "$ROOT_ERR"
echo "===ERROR_END==="
echo "===LOG_START==="
echo "$LAST_LINES"
echo "===LOG_END==="
"""


def _parse_sections(raw: str) -> dict:
    data: dict = {
        "status": "UNKNOWN", "status_file": "", "build_dir": "", "target": "",
        "procs": "0", "watchdog": "UNKNOWN", "net_speed": "N/A",
        "progress": "N/A", "log_path": "", "log_size": "N/A",
        "errors": [], "tail": [], "proc_count": 0,
    }
    meta: dict[str, str] = {}
    errors: list[str] = []
    tail: list[str] = []
    section = ""
    for raw_line in (raw or "").splitlines():
        line = raw_line.rstrip("\r\n")
        if line in ("===META_START===", "===ERROR_START===", "===LOG_START==="):
            section = line.strip("=").split("_")[0].lower()
            if section == "log":
                section = "tail"
            elif section == "error":
                section = "errors"
            continue
        if line in ("===META_END===", "===ERROR_END===", "===LOG_END==="):
            section = ""
            continue
        if section == "meta" and ": " in line:
            k, v = line.split(": ", 1)
            meta[k.strip()] = v.strip()
        elif section == "errors" and line.strip():
            errors.append(line)
        elif section == "tail":
            tail.append(line)

    data.update({
        "status": meta.get("STATUS", "UNKNOWN") or "UNKNOWN",
        "status_file": meta.get("STATUS_FILE", ""),
        "build_dir": meta.get("BUILD_DIR", ""),
        "target": meta.get("TARGET", ""),
        "procs": meta.get("PROCS_COUNT", "0") or "0",
        "watchdog": meta.get("WATCHDOG", "INACTIVE") or "INACTIVE",
        "net_speed": meta.get("NET_SPEED", "N/A") or "N/A",
        "progress": meta.get("PROGRESS", "N/A") or "N/A",
        "log_path": meta.get("LOG_PATH", ""),
        "log_size": meta.get("LOG_SIZE", "N/A") or "N/A",
        "errors": errors,
        "tail": tail,
    })
    try:
        data["proc_count"] = int(str(data["procs"]).strip() or 0)
    except ValueError:
        data["proc_count"] = 0
    return data


def collect_build_status(vm: dict) -> dict:
    if not is_vm_running(vm):
        data = _parse_sections("")
        data["active_jobs"] = []
        data["soong_holder"] = {}
        return data
    res = vm_exec(vm, _STATUS_SCRIPT, check=False, timeout=60)
    data = _parse_sections(res.stdout or "")
    jobs_info = list_active_jobs(vm)
    data["active_jobs"] = jobs_info["jobs"]
    data["soong_holder"] = jobs_info["soong_holder"]
    return data


def list_active_jobs(vm: dict) -> dict:
    """Return active per-job markers (pruning stale ones) and the current Soong lock holder."""
    if not is_vm_running(vm):
        return {"jobs": [], "soong_holder": {}}
    script = r"""
python3 - <<'EOF_LIST_JOBS'
import json, subprocess, time
from pathlib import Path

jobs_dir = Path("/run/gcp-build-jobs")
alive = []
if jobs_dir.is_dir():
    for path in sorted(jobs_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        tmux_sess = str(data.get("tmux_session") or "")
        tmux_ok = False
        if tmux_sess:
            tmux_ok = subprocess.run(
                ["tmux", "has-session", "-t", tmux_sess],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode == 0
        pid = int(data.get("pid") or 0) if str(data.get("pid") or "").isdigit() else 0
        pid_ok = pid > 0 and Path(f"/proc/{pid}").exists()
        if not tmux_ok and not pid_ok:
            # Prune dead job markers safely.
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        data["tmux_alive"] = tmux_ok
        alive.append(data)

# Legacy single-job fallback
if not alive:
    leg = subprocess.run(
        ["tmux", "has-session", "-t", "rom-build"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0
    if leg:
        alive.append({
            "job_id": "legacy",
            "tmux_session": "rom-build",
            "label": "Active Build (rom-build)",
            "target_type": "unknown",
            "disk": "",
            "mount_point": "",
            "work_dir": "",
            "phase": "RUNNING",
            "legacy": True,
            "tmux_alive": True,
        })

holder = {}
hp = Path("/run/gcp-build-jobs/.soong.holder")
if hp.is_file():
    try:
        cand = json.loads(hp.read_text(encoding="utf-8"))
        if isinstance(cand, dict):
            pid = int(cand.get("pid") or 0) if str(cand.get("pid") or "").isdigit() else 0
            if pid <= 0 or Path(f"/proc/{pid}").exists():
                holder = cand
    except Exception:
        pass

print(json.dumps({"jobs": alive, "soong_holder": holder}))
EOF_LIST_JOBS
"""
    res = vm_exec(vm, script, check=False, timeout=20)
    raw = (res.stdout or "").strip()
    if not raw:
        return {"jobs": [], "soong_holder": {}}
    try:
        parsed = json.loads(raw.splitlines()[-1])
        if isinstance(parsed, dict):
            return {
                "jobs": list(parsed.get("jobs") or []),
                "soong_holder": dict(parsed.get("soong_holder") or {}),
            }
    except Exception:
        pass
    return {"jobs": [], "soong_holder": {}}


def get_active_log_path(vm: dict) -> str:
    script = (
        'ACTIVE_DIR=""; [ -f "$HOME/build/.active_dir" ] && ACTIVE_DIR=$(cat "$HOME/build/.active_dir" 2>/dev/null || true); '
        'if [ -n "$ACTIVE_DIR" ] && [ -f "$ACTIVE_DIR/build.log" ]; then echo "$ACTIVE_DIR/build.log"; exit 0; fi; '
        'HOME_LOG=$(find "$HOME/build" -maxdepth 4 -type f \\( -name "build.log" -o -name "build.log.failed" \\) -printf "%T@ %p\\n" 2>/dev/null | sort -rn | head -n 1 | cut -d" " -f2-); '
        'if [ -n "$HOME_LOG" ] && [ -f "$HOME_LOG" ]; then echo "$HOME_LOG"; exit 0; fi; '
        f"S=$(ls -t {STATUS_PATHS} 2>/dev/null | head -n 1); "
        '[ -n "$S" ] && [ -f "$(dirname "$S")/build.log" ] && { echo "$(dirname "$S")/build.log"; exit 0; }; '
        f"if {_MOUNT_CHECKS}; then "
        f"for d in {_ROM_DISK_DEVICES} /dev/sdb; do "
        f'if [ -b "$d" ]; then mkdir -p {_ROM_MOUNT}; sudo mount -o discard,defaults,noatime,nofail "$d" {_ROM_MOUNT} 2>/dev/null || true; '
        'break; fi; done; fi; '
        f"ls -t {LOG_PATHS} /mnt/*/build.log* /mnt/*/logs/*.log /mnt/*/*/logs/*.log /tmp/build_failed_*.log 2>/dev/null | head -n 1"
    )
    res = vm_exec(vm, script, check=False, timeout=25)
    lines = [l.strip() for l in (res.stdout or "").replace("\r", "").splitlines() if l.strip()]
    return lines[0] if lines else ""


def list_available_build_logs(vm: dict) -> list[dict]:
    if not is_vm_running(vm):
        return []
    build_log_paths = " ".join(
        shlex.quote(f"{mount}/{filename}")
        for mount in BUILD_MOUNTS.values()
        for filename in ("build.log", "build.log.failed")
    )
    previous_rom_log = shlex.quote(f"{BUILD_MOUNTS['rom']}/build.log.prev")
    script = (
        '{ '
        'find "$HOME/build" -maxdepth 4 -type f \\( -name "build.log" -o -name "build.log.failed" -o -name "build.log.prev" -o -name "*.log" \\) -printf "%T@|%s|%p\\n" 2>/dev/null; '
        f"for p in {build_log_paths} {previous_rom_log} "
        '/tmp/build.log /mnt/*/build.log* /mnt/*/logs/*.log /mnt/*/*/logs/*.log /tmp/build_failed_*.log; do '
        '[ -f "$p" ] && stat -c "%Y|%s|%n" "$p" 2>/dev/null; '
        'done; '
        '} | sort -rn -t"|" -k1,1 | awk -F"|" \'!seen[$3]++ {printf "%d|%s|%s\\n", int($1), $2, $3}\' | head -n 25'
    )
    res = vm_exec(vm, script, check=False, timeout=25)
    logs: list[dict] = []
    for line in (res.stdout or "").replace("\r", "").splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3:
            try:
                logs.append({"mtime": int(parts[0]), "size": int(parts[1]), "path": parts[2]})
            except ValueError:
                pass
    return logs


def read_metadata_state(vm: dict) -> dict:
    if not vm or not vm.get("instance") or not vm.get("zone"):
        return {}
    args = ["compute", "instances", "describe", vm["instance"], f"--zone={vm['zone']}", "--format=json"]
    if vm.get("project"):
        args.append(f"--project={vm['project']}")
    res = run_gcloud(args, check=False, timeout=15)
    if res.returncode != 0 or not res.stdout:
        return {}
    try:
        info = json.loads(res.stdout)
    except Exception:
        return {}
    keys = {"last-build-status", "last-build-error", "last-build-timestamp", "last-build-result", "upload-links"}
    state = {it["key"]: it.get("value") or "" for it in (info.get("metadata", {}).get("items") or []) if it.get("key") in keys}
    state["instance-status"] = info.get("status", "")
    return state


def write_metadata_build_status(vm: dict, status: str, error: str = "") -> bool:
    if not vm or not vm.get("instance") or not vm.get("zone") or not status:
        return False
    stamp = time.strftime("%Y-%m-%d %I:%M:%S %p %Z")
    args = [
        "compute", "instances", "add-metadata", vm["instance"], f"--zone={vm['zone']}",
        f"--metadata=last-build-status={status.strip()},last-build-timestamp={stamp}",
    ]
    if vm.get("project"):
        args.append(f"--project={vm['project']}")
    tf_path = None
    try:
        if error:
            with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tf:
                tf.write(error.strip() + "\n")
                tf_path = tf.name
            args.append(f"--metadata-from-file=last-build-error={tf_path}")
        return run_gcloud(args, check=False, timeout=20).returncode == 0
    except Exception:
        return False
    finally:
        if tf_path:
            Path(tf_path).unlink(missing_ok=True)


def follow_live_logs(vm: dict, lines: int = 400, log_path: str = "") -> int:
    if not is_vm_running(vm):
        print(">>> VM is offline.")
        return 1
    path = log_path or get_active_log_path(vm)
    if not path:
        print(">>> No build log found.")
        return 1
    print(f">>> Following {path} in realtime (last {lines} lines, Ctrl+C to stop)\n")
    cmd = f"tail -n {int(lines)} -F -- {shlex.quote(path)}"
    while True:
        wait_while_mac_locked()
        rc = vm_exec_tty(vm, cmd, pause_on_mac_lock=True)
        if rc not in (254, 255):
            return rc
        reset_ssh_control_sockets()
        if rc == 254 or is_mac_screen_locked():
            print("\n>>> Mac locked — paused live log stream. Will resume cleanly on unlock... (Ctrl+C to stop)", flush=True)
        else:
            state, _ = get_vm_state(vm, refresh=True)
            if state in VM_SHUTDOWN_STATES:
                print(f"\n>>> VM '{vm.get('instance', '')}' is now {state}.")
                return 0
            print("\n>>> Log stream disconnected (Mac sleep/network drop). Auto-reconnecting... (Ctrl+C to stop)", flush=True)
        status, payload = wait_for_ssh_reconnect(vm)
        if status == "CANCELLED":
            print("\n>>> Stopped live log stream.", flush=True)
            return 130
        if status == "SHUTDOWN":
            print(f"\n>>> VM '{vm.get('instance', '')}' is now {payload}.")
            return 0
        print(">>> Reconnected! Resuming live log stream...\n", flush=True)


def view_log_snapshot(vm: dict, log_path: str = "") -> int:
    if not is_vm_running(vm):
        print(">>> VM is offline.")
        return 1
    path = log_path or get_active_log_path(vm)
    if not path:
        print(">>> No build log found.")
        return 1
    quoted = shlex.quote(path)
    return vm_exec_tty(
        vm,
        f"if [ -f {quoted} ]; then "
        "if [ -f \"$HOME/.gcp_farm/shared/log_clean.py\" ]; then "
        f"python3 \"$HOME/.gcp_farm/shared/log_clean.py\" {quoted} | less -R --mouse +G; "
        "else "
        f"tr '\\r' '\\n' < {quoted} | sed -E 's/\\x1b\\[[0-9;?]*[A-Za-z]//g' | less -R --mouse +G; "
        "fi; "
        "else echo 'No log file found.'; fi",
    )


def scan_log_for_errors(vm: dict, log_path: str = "") -> str:
    if not is_vm_running(vm):
        print(">>> VM is offline.")
        return ""
    path = log_path or get_active_log_path(vm)
    if not path:
        print(">>> No build log found.")
        return ""
    quoted = shlex.quote(path)
    cmd = f"""
LOG={quoted}
[ -f "$LOG" ] || {{ echo "Error: log file not found: $LOG"; exit 1; }}
CLEAN=$(mktemp)
trap 'rm -f "$CLEAN"' EXIT
if [ -f "$HOME/.gcp_farm/shared/log_clean.py" ]; then
    python3 "$HOME/.gcp_farm/shared/log_clean.py" "$LOG" "$CLEAN"
else
    tr '\\r' '\\n' < "$LOG" | sed -E 's/\\x1b\\[[0-9;?]*[A-Za-z]//g' > "$CLEAN"
fi
FAILED_N=$(grep -acE 'FAILED:' "$CLEAN" || true)
ERROR_N=$(grep -acE '(^|: )error:|^ERROR|^ninja: build stopped' "$CLEAN" || true)
echo ">>> 1. TARGET FAILURES (FAILED: with 12 lines of context) [$FAILED_N matches]"
echo '-----------------------------------------------------------------'
if [ "${{FAILED_N:-0}}" -gt 0 ]; then
    grep -anE -B 1 -A 12 'FAILED:' "$CLEAN" | tail -n 140
else
    echo 'No FAILED targets found in this log.'
fi
echo ''
echo ">>> 2. COMPILER / NINJA ROOT CAUSES [$ERROR_N matches]"
echo '-----------------------------------------------------------------'
if [ "${{ERROR_N:-0}}" -gt 0 ]; then
    grep -anE -B 1 -A 6 '(^|: )error:|^ERROR|^ninja: build stopped' "$CLEAN" | tail -n 100
else
    echo 'No explicit compiler errors found.'
fi
echo '-----------------------------------------------------------------'
"""
    output = (vm_exec(vm, cmd, check=False, timeout=90).stdout or "").strip()
    if output:
        print(output)
    return output


def _ensure_cancel_notification(vm: dict, *, timeout: int = 60) -> bool:
    """Ensure the cancelled build's Telegram/DC card was updated, retrying once if needed."""
    script = r"""
if [ -f /tmp/.gcp_cancel_notified ]; then echo CANCEL_ALREADY; exit 0; fi
PYTHONPATH="$HOME/.gcp_farm:$HOME/.gcp_farm/scripts:/tmp:/tmp/scripts" timeout 45 python3 - <<'EOF_CANCEL_ENSURE'
import os
from shared.notify import cancel_notify_marked, load_tg_progress_state, notify_build_result
state = load_tg_progress_state()
target_desc = state.get("target_desc") or os.environ.get("GCP_BUILD_TARGET_DESC", "") or "Manually stopped build"
notify_build_result([], [], cancelled=True, target_desc=target_desc)
raise SystemExit(0 if cancel_notify_marked() else 1)
EOF_CANCEL_ENSURE
rc=$?
if [ "$rc" -eq 0 ] || [ -f /tmp/.gcp_cancel_notified ]; then echo CANCEL_NOTIFIED; exit 0; fi
echo CANCEL_NOTIFY_FAILED
exit 1
"""
    try:
        res = vm_exec(vm, script, check=False, timeout=timeout)
    except Exception:
        return False
    output = (res.stdout or "").strip()
    return res.returncode == 0 and ("CANCEL_ALREADY" in output or "CANCEL_NOTIFIED" in output)


def _stop_single_job_marker(vm: dict, job: dict) -> bool:
    """Gracefully stop one registered job (or force-stop only its tmux/process tree)."""
    job_id = str(job.get("job_id") or "")
    tmux_sess = str(job.get("tmux_session") or "rom-build")
    cancel_file = str(job.get("cancel_file") or f"/run/gcp-build-cancel-{job_id}")
    status_file = str(job.get("status_file") or "")
    marker_file = f"/run/gcp-build-jobs/{job_id}.json" if job_id and not job.get("legacy") else ""
    q_sess = shlex.quote(tmux_sess)
    q_cancel = shlex.quote(cancel_file)
    q_status = shlex.quote(status_file)
    q_marker = shlex.quote(marker_file)
    cmd = f"""
sudo touch {q_cancel} 2>/dev/null || touch {q_cancel} 2>/dev/null || true
sudo touch /run/gcp-build-keep-online 2>/dev/null || true
tmux send-keys -t {q_sess} C-c 2>/dev/null || true
for _ in $(seq 1 45); do
    tmux has-session -t {q_sess} 2>/dev/null || {{ echo JOB_CANCELLED; exit 0; }}
    if [ -n {q_status} ] && [ -f {q_status} ]; then
        st=$(cat {q_status} 2>/dev/null || true)
        case "$st" in
            *CANCELLED*) echo JOB_CANCELLED; exit 0 ;;
            *SUCCESS*|*FAILED*) echo "JOB_FINISHED:$st"; exit 0 ;;
        esac
    fi
    sleep 1
done
echo JOB_CANCEL_TIMEOUT
"""
    res = vm_exec(vm, cmd, check=False, timeout=60)
    out = (res.stdout or "").strip()
    if "JOB_CANCELLED" in out:
        print(f">>> Cancelled job '{job.get('label') or job_id}'.")
        return True
    if out.startswith("JOB_FINISHED:"):
        print(f">>> Job '{job.get('label') or job_id}' finished before cancel: {out.split(':', 1)[1]}")
        return False

    print(f">>> Force-stopping job '{job.get('label') or job_id}'...")
    force_cmd = (
        f"tmux kill-session -t {q_sess} 2>/dev/null || true; "
        f"[ -n {q_status} ] && echo \"BUILD_STATUS: CANCELLED (forced stop, $(date))\" | sudo tee {q_status} >/dev/null 2>&1 || true; "
        f"[ -n {q_marker} ] && sudo rm -f {q_marker} 2>/dev/null || true; "
        f"if [ -n {shlex.quote(job_id)} ] && [ {shlex.quote(job_id)} != 'legacy' ]; then "
        f"  pkill -9 -f {shlex.quote(f'gcp_build_runner_{job_id}.sh')} 2>/dev/null || true; "
        f"  pkill -9 -f {shlex.quote(f'gcp_farm_run_{job_id}/')} 2>/dev/null || true; "
        f"  sudo rm -rf {shlex.quote(f'/tmp/gcp_farm_run_{job_id}')} {shlex.quote(f'/tmp/gcp_build_runner_{job_id}.sh')} 2>/dev/null || true; "
        "fi; "
        "if [ -z \"$(ls -A /run/gcp-build-jobs/*.json 2>/dev/null)\" ]; then "
        "  sudo rm -f /run/gcp-build-active /run/gcp-build-poweroff 2>/dev/null || true; "
        "  date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true; "
        "fi"
    )
    vm_exec(vm, force_cmd, check=False, timeout=30)
    print(f">>> Job '{job.get('label') or job_id}' forcibly stopped.")
    return True


def stop_active_build(vm: dict, job_id: str = "") -> bool:
    if not is_vm_running(vm):
        print(">>> VM is offline.")
        return False

    jobs = list_active_jobs(vm)["jobs"]
    if job_id == "all" and jobs:
        ok = False
        for job in jobs:
            if _stop_single_job_marker(vm, job):
                ok = True
        return ok
    if job_id:
        match = next((j for j in jobs if j.get("job_id") == job_id), None)
        if not match:
            print(f">>> Active job '{job_id}' was not found.")
            return False
        return _stop_single_job_marker(vm, match)
    if jobs:
        if len(jobs) == 1 and not jobs[0].get("legacy"):
            return _stop_single_job_marker(vm, jobs[0])
        if len(jobs) > 1:
            ok = False
            for job in jobs:
                if _stop_single_job_marker(vm, job):
                    ok = True
            return ok

    cmd = f"""
status_file=""
active_dir=""
[ -f "$HOME/build/.active_dir" ] && active_dir=$(cat "$HOME/build/.active_dir" 2>/dev/null || true)
for st in "$active_dir/build.status" "$HOME"/build/*/*/build.status "$HOME"/build/*/build.status {STATUS_PATHS}; do
    [ -n "$st" ] && [ -f "$st" ] && grep -q '^BUILD_STATUS: RUNNING' "$st" 2>/dev/null && {{
        status_file="$st"
        break
    }}
done
if [ -z "$status_file" ]; then
    echo BUILD_NOT_RUNNING
    exit 0
fi
sudo touch /run/gcp-build-cancel-requested
tmux send-keys -t rom-build C-c 2>/dev/null || true
for _ in $(seq 1 60); do
    status=$(cat "$status_file" 2>/dev/null || true)
    case "$status" in
        *CANCELLED*) echo BUILD_CANCELLED; exit 0 ;;
        *SUCCESS*|*FAILED*) echo "BUILD_FINISHED:$status"; exit 0 ;;
    esac
    sleep 1
done
echo "BUILD_CANCEL_TIMEOUT:$status_file"
"""
    res = vm_exec(vm, cmd, check=False, timeout=75)
    output = (res.stdout or "").strip()
    if "BUILD_CANCELLED" in output:
        if _ensure_cancel_notification(vm):
            print(">>> Build cancelled; cancellation notification delivered.")
        else:
            print(">>> Build cancelled, but the cancellation notification could not be delivered.")
        return True
    if "BUILD_NOT_RUNNING" in output:
        print(">>> No active build was found.")
        return False
    if output.startswith("BUILD_FINISHED:"):
        print(f">>> Build finished before cancellation: {output.split(':', 1)[1]}")
        return False

    status_path = next(
        (line.split(":", 1)[1] for line in output.splitlines() if line.startswith("BUILD_CANCEL_TIMEOUT:")),
        "",
    )
    if not status_path:
        print(f">>> Error: Could not confirm build cancellation: {(res.stderr or output).strip()}")
        return False

    print(">>> Cancellation did not finish in time; stopping remaining build processes...")
    fallback = (
        f"echo \"BUILD_STATUS: CANCELLED (forced stop, $(date))\" | sudo tee {shlex.quote(status_path)} >/dev/null; "
        "tmux kill-session -t rom-build 2>/dev/null || true; "
        "sudo rm -f /run/gcp-build-active /run/gcp-build-poweroff 2>/dev/null || true; "
        "date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true; "
        "pkill -9 -f '^python3 /tmp/gcp_build_script\\.py' 2>/dev/null || true; "
        "pkill -9 -f '^bash /tmp/gcp_build_runner\\.sh$' 2>/dev/null || true; "
        "pkill -9 -x soong_ui 2>/dev/null || true; "
        "pkill -9 -x soong_build 2>/dev/null || true; "
        "pkill -9 -x ninja 2>/dev/null || true; "
        "pkill -9 -x ckati 2>/dev/null || true; "
        "pkill -9 -x repo 2>/dev/null || true; "
        "pkill -9 -x aria2c 2>/dev/null || true"
    )
    fallback_res = vm_exec(vm, fallback, check=False, timeout=45)
    if fallback_res.returncode != 0:
        print(f">>> Warning: build was stopped, but cleanup reported: {(fallback_res.stderr or fallback_res.stdout).strip()}")
    if _ensure_cancel_notification(vm):
        print(">>> Build forcibly stopped; cancellation status and notification sent.")
    else:
        print(">>> Warning: build was forcibly stopped, but cancellation notification failed.")
    return True


def get_running_build_processes(vm: dict) -> list[str]:
    if not is_vm_running(vm):
        return []
    cmd = (
        "pgrep -fa -E 'gcp_build_script\\.py|gcp_build_runner(_[^ ]+)?\\.sh|gcp_farm_run_[^/]+/scripts/build\\.py|soong_ui|soong_build|ninja|ckati|repo/main\\.py|clang|rustc|mka|payload-dumper-go|aria2c' 2>/dev/null "
        "| grep -v -E 'pgrep|bash -c' | head -n 20"
    )
    res = vm_exec(vm, cmd, check=False, timeout=15)
    return [l.strip() for l in (res.stdout or "").splitlines() if l.strip()]

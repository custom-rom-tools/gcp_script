#!/usr/bin/env bash
# ==============================================================================
# idle_watchdog.sh - Automatic VM Idle Shutdown Watchdog
# Prevents runaway GCP compute billing (~$0.726/hr) by automatically powering off
# the instance after 30 minutes of complete inactivity.
#
# Build and transfer processes, terminal jobs and recent input reset the timer.
# An open prompt can stay attached while the machine counts down.
# ==============================================================================

IDLE_THRESHOLD_MINUTES=30
CHECK_INTERVAL_SECONDS=60
# Linux tty access timestamps can trail the latest input by up to seven seconds.
TERMINAL_INPUT_WINDOW_SECONDS=$((CHECK_INTERVAL_SECONDS + 8))
STATUS_FILE="/run/idle_watchdog.status"
LOG_TAG="idle-watchdog"

last_active=$SECONDS
last_idle_minute=0
last_pending_id=""

log_msg() {
    echo "[$(date '+%Y-%m-%d %I:%M:%S %p')] $1"
    logger -t "$LOG_TAG" "$1" 2>/dev/null || true
}

terminal_activity() {
    local job now tty accessed

    # Inspect all jobs with a terminal, including background jobs and detached
    # tmux panes. Sleeping shells and terminal/privilege wrappers can be prompts.
    job=$(ps -eo tty=,stat=,comm= | awk '
        $1 !~ /^(pts\/[0-9]+|tty[0-9]+)$/ || $2 ~ /^[XZ]/ { next }
        $3 ~ /^(tmux:?|screen|SCREEN|sshd(-session)?|script|agetty|getty|login|sudo|su|runuser|doas)$/ { next }
        $3 ~ /^(bash|sh|dash|ash|zsh|fish|ksh|mksh|csh|tcsh|nu)$/ && $2 !~ /^[RDTt]/ { next }
        { print $3 " on " $1; exit }
    ')
    if [ -n "$job" ]; then
        echo "TERMINAL_JOB ($job)"
        return 0
    fi

    # Terminal reads update atime. Status redraws and command output update mtime.
    now=$(date +%s)
    for tty in /dev/pts/[0-9]*; do
        [ -c "$tty" ] || continue
        accessed=$(stat -c %X -- "$tty" 2>/dev/null) || continue
        if [ "$((now - accessed))" -le "$TERMINAL_INPUT_WINDOW_SECONDS" ]; then
            echo "TERMINAL_INPUT (${tty#/dev/})"
            return 0
        fi
    done

    return 1
}

is_busy() {
    # Check per-job runtime markers (covers jobs syncing or queued on the Soong lock).
    if [ -d /run/gcp-build-jobs ]; then
        local jf j_tmux
        for jf in /run/gcp-build-jobs/*.json; do
            [ -f "$jf" ] || continue
            j_tmux=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("tmux_session",""))' "$jf" 2>/dev/null || true)
            if [ -n "$j_tmux" ] && tmux has-session -t "$j_tmux" 2>/dev/null; then
                echo "BUILD_JOB_ACTIVE ($j_tmux)"
                return 0
            fi
        done
    fi

    # The runner clears this marker before it offers an interactive prompt.
    if [ -e /run/gcp-build-active ] &&
        pgrep -f '^([^[:space:]]*/)?(bash|sh)[[:space:]]+/tmp/gcp_build_runner([_][^[:space:]]+)?[.]sh([[:space:]]|$)' >/dev/null; then
        echo "BUILD_RUNNER_ACTIVE"
        return 0
    fi

    # Match executables and scripts being run, rather than launcher arguments.
    local build_procs
    local exact_procs pattern_procs
    exact_procs=$(pgrep -x 'soong_ui|soong_build|ninja|ckati|siso|m|mka|repo|aria2c|rclone|clang|clang[+][+]|ld[.]lld|lld|gcc|g[+][+]|make|rustc|javac|java|kotlinc|metalava|aapt2|soong_zip|signapk|zipalign|git|git-remote-http|rsync|scp|sftp|sftp-server|curl|wget|tar|zip|unzip|7z|7za|xz|zstd|gzip|pigz|mb2|rpmbuild|debootstrap|mksquashfs|dtc|mkbootimg|hadk' 2>/dev/null | wc -l)
    pattern_procs=$(pgrep -f '^(([^[:space:]]*/)?(bash|sh|python([0-9]+([.][0-9]+)?)?)[[:space:]]+)?([^[:space:]]*/)?(rom_build[.]sh|gcp_build_script[.]py|scripts/build[.]py|build/soong/bin/m|repo/main[.]py|repo/repo|repo|upload[.]py|payload-dumper-go)([[:space:]]|$)|^sshd[^:]*: [^[:space:]]+@internal-sftp([[:space:]]|$)' 2>/dev/null | wc -l)
    build_procs=$((exact_procs + pattern_procs))
    if [ "$build_procs" -gt 0 ]; then
        echo "BUILD_ACTIVE ($build_procs build/transfer processes running)"
        return 0
    fi

    terminal_activity
}

record_activity() {
    if [ "$last_idle_minute" -gt 0 ]; then
        log_msg "Activity detected ($1). Resetting idle timer."
    fi
    last_active=$SECONDS
    last_idle_minute=0
    echo "BUSY: $1" > "$STATUS_FILE" 2>/dev/null || true
}

log_msg "Starting GCP Build Farm Idle Shutdown Watchdog (Threshold: ${IDLE_THRESHOLD_MINUTES}m)..."
echo "INIT: Watchdog started (threshold: ${IDLE_THRESHOLD_MINUTES}m)" > "$STATUS_FILE" 2>/dev/null || true

while true; do
    sleep "$CHECK_INTERVAL_SECONDS"

    pending_id=$(cat /run/gcp-build-shutdown-pending 2>/dev/null || true)
    if [ -n "$pending_id" ] && [ "$pending_id" != "$last_pending_id" ]; then
        last_active=$SECONDS
        last_idle_minute=0
        log_msg "Delayed shutdown requested. Starting a fresh 30-minute idle timer."
    fi
    last_pending_id="$pending_id"

    if busy_reason=$(is_busy); then
        record_activity "$busy_reason"
    else
        idle_count=$(((SECONDS - last_active) / 60))
        echo "IDLE: ${idle_count}/${IDLE_THRESHOLD_MINUTES} minutes" > "$STATUS_FILE" 2>/dev/null || true

        # Log to journal/syslog every 5 minutes or when nearing threshold
        if [ "$idle_count" -ne "$last_idle_minute" ] &&
            { [ $((idle_count % 5)) -eq 0 ] || [ "$idle_count" -ge $((IDLE_THRESHOLD_MINUTES - 2)) ]; }; then
            log_msg "VM idle for ${idle_count}/${IDLE_THRESHOLD_MINUTES} minutes."
        fi
        last_idle_minute=$idle_count

        if [ "$idle_count" -ge "$IDLE_THRESHOLD_MINUTES" ]; then
            log_msg "Idle threshold reached (${IDLE_THRESHOLD_MINUTES}m). Powering off VM to pause compute billing..."
            echo "SHUTTING_DOWN: Idle for ${IDLE_THRESHOLD_MINUTES} minutes" > "$STATUS_FILE" 2>/dev/null || true
            wall ">>> GCP Auto-Idle Watchdog: Instance idle for ${IDLE_THRESHOLD_MINUTES} minutes. Powering down to pause compute billing..." 2>/dev/null || true
            for _notify_py in /home/*/.gcp_farm/shared/notify.py /root/.gcp_farm/shared/notify.py; do
                if [ -f "$_notify_py" ]; then
                    PYTHONPATH="$(dirname "$(dirname "$_notify_py")")" timeout 15 python3 "$_notify_py" \
                        --message "Auto-Idle Watchdog: VM $(hostname) was idle for ${IDLE_THRESHOLD_MINUTES} minutes and is powering off to stop billing." >/dev/null 2>&1 || true
                    break
                fi
            done
            sync
            if busy_reason=$(is_busy); then
                record_activity "$busy_reason"
                continue
            fi
            systemctl poweroff --force --force 2>/dev/null || /sbin/poweroff -f 2>/dev/null || shutdown -h now 2>/dev/null || true
            exit 0
        fi
    fi
done

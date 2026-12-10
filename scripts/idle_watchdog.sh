#!/usr/bin/env bash
# ==============================================================================
# idle_watchdog.sh - Automatic VM Idle Shutdown Watchdog
# Prevents runaway GCP compute billing (~$0.726/hr) by automatically powering off
# the instance after 30 minutes of complete inactivity.
#
# Activity checks:
# 1. ROM/Recovery/Kernel/Linux Compilation, Sync & Upload:
#    Active /run/gcp-build-active lockfile or running build/sync/transfer/archive tools
# 2. Interactive User SSH Sessions:
#    Active established SSH connection with recent terminal input (within last 90s).
#    Once input stops and no processes are running, the 30-minute idle timer counts up.
# ==============================================================================

IDLE_THRESHOLD_MINUTES=30
CHECK_INTERVAL_SECONDS=60
SSH_RECENT_ACTIVE_SECONDS=90
STATUS_FILE="/run/idle_watchdog.status"
LOG_TAG="idle-watchdog"

idle_count=0
last_pending_id=""

log_msg() {
    echo "[$(date '+%Y-%m-%d %I:%M:%S %p')] $1"
    logger -t "$LOG_TAG" "$1" 2>/dev/null || true
}

is_busy() {
    # Protect the active wrapper, including a keep-alive failure prompt.
    if [ -e /run/gcp-build-active ]; then
        echo "BUILD_RUNNER_ACTIVE"
        return 0
    fi

    # 1. Check for active build, sync, packaging, transfer, or upload processes
    local build_procs=0
    local exact_procs pattern_procs
    exact_procs=$(pgrep -x 'soong_ui|soong_build|ninja|ckati|siso|m|mka|repo|aria2c|rclone|clang|clang++|ld.lld|lld|gcc|g++|make|rustc|javac|java|kotlinc|metalava|aapt2|soong_zip|signapk|zipalign|git|git-remote-http|git-remote-https|rsync|scp|sftp|curl|wget|tar|zip|unzip|7z|7za|xz|zstd|gzip|pigz|mb2|rpmbuild|debootstrap|mksquashfs|dtc|mkbootimg' 2>/dev/null | wc -l)
    pattern_procs=$(pgrep -f '[r]om_build\.sh|[g]cp_build_script|/tmp/gcp_build_runner\.sh|scripts/build\.py|build/soong/bin/m|repo/main\.py|repo/repo|/usr/local/bin/repo|[u]pload\.py|hadk' 2>/dev/null | wc -l)
    build_procs=$((exact_procs + pattern_procs))
    if [ "$build_procs" -gt 0 ]; then
        echo "BUILD_ACTIVE ($build_procs build/transfer processes running)"
        return 0
    fi

    # 2. Check for active interactive user SSH sessions
    # Check if any established TCP connections exist on port 22 (SSH)
    local active_ssh_sockets
    active_ssh_sockets=$(ss -H -t state established '( sport = :22 )' 2>/dev/null | grep -vE '127\.0\.0\.1|::1' | wc -l)

    if [ "$active_ssh_sockets" -gt 0 ]; then
        # An SSH connection exists. Check if user had terminal input recently.
        local now
        now=$(date +%s)
        local min_idle_sec=999999
        local found_pts=0

        for pts in /dev/pts/[0-9]*; do
            if [ -c "$pts" ]; then
                found_pts=1
                local pts_atime
                pts_atime=$(stat -c %X "$pts" 2>/dev/null || stat -c %Y "$pts" 2>/dev/null || echo 0)
                local pts_idle=$((now - pts_atime))
                if [ "$pts_idle" -lt "$min_idle_sec" ]; then
                    min_idle_sec="$pts_idle"
                fi
            fi
        done

        # Reset the idle counter only while input happened recently, so total
        # inactivity before shutdown stays ~30 minutes (not 30m + 30m).
        if [ "$found_pts" -eq 1 ] && [ "$min_idle_sec" -lt "$SSH_RECENT_ACTIVE_SECONDS" ]; then
            echo "SSH_ACTIVE ($active_ssh_sockets socket(s), input ${min_idle_sec}s ago)"
            return 0
        fi
    fi

    return 1
}

log_msg "Starting GCP Build Farm Idle Shutdown Watchdog (Threshold: ${IDLE_THRESHOLD_MINUTES}m)..."
echo "INIT: Watchdog started (threshold: ${IDLE_THRESHOLD_MINUTES}m)" > "$STATUS_FILE" 2>/dev/null || true

while true; do
    sleep "$CHECK_INTERVAL_SECONDS"

    pending_id=$(cat /run/gcp-build-shutdown-pending 2>/dev/null || true)
    if [ -n "$pending_id" ] && [ "$pending_id" != "$last_pending_id" ]; then
        idle_count=0
        log_msg "Delayed shutdown requested; starting a fresh 30-minute build-idle timer."
    fi
    last_pending_id="$pending_id"

    busy_reason=$(is_busy)
    if [ -n "$busy_reason" ]; then
        if [ "$idle_count" -gt 0 ]; then
            log_msg "Activity detected ($busy_reason). Resetting idle timer."
        fi
        idle_count=0
        echo "BUSY: $busy_reason" > "$STATUS_FILE" 2>/dev/null || true
    else
        idle_count=$((idle_count + 1))
        echo "IDLE: ${idle_count}/${IDLE_THRESHOLD_MINUTES} minutes" > "$STATUS_FILE" 2>/dev/null || true

        # Log to journal/syslog every 5 minutes or when nearing threshold
        if [ $((idle_count % 5)) -eq 0 ] || [ "$idle_count" -ge $((IDLE_THRESHOLD_MINUTES - 2)) ]; then
            log_msg "VM idle for ${idle_count}/${IDLE_THRESHOLD_MINUTES} minutes (no builds, no active SSH sessions)."
        fi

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
            systemctl poweroff --force --force 2>/dev/null || /sbin/poweroff -f 2>/dev/null || shutdown -h now 2>/dev/null || true
            exit 0
        fi
    fi
done

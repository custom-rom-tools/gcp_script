#!/bin/bash
# ==============================================================================
# VM Startup Script: Auto-mounts secondary ROM disks to dedicated paths upon boot
# and ensures the 30-minute Auto-Idle Shutdown Watchdog is installed & running.
# Runs automatically by google-startup-scripts.service at every instance boot.
# ==============================================================================

mount_secondary_disk() {
    local mount_pt="$1"
    shift
    for disk_id in "$@"; do
        local dev="/dev/disk/by-id/$disk_id"
        if [ -b "$dev" ]; then
            mkdir -p "$mount_pt"
            if ! mountpoint -q "$mount_pt"; then
                mount -o discard,defaults,noatime,nofail "$dev" "$mount_pt" 2>/dev/null || true
            fi
            resize2fs "$dev" 2>/dev/null || true
            break
        fi
    done
}

# 1. Mount dedicated build disks if attached
mount_secondary_disk /mnt/kernel google-kernel-disk google-rom-kernel
mount_secondary_disk /mnt/recovery google-recovery-disk google-rom-recovery
mount_secondary_disk /mnt/rom google-rom-disk google-general-disk google-rom-general

# Fallback: if secondary disk /dev/sdb is attached and none of /mnt/rom, /mnt/recovery, /mnt/kernel, /mnt/linux, or /mnt/port_rom is mounted
if ! mountpoint -q /mnt/rom && ! mountpoint -q /mnt/recovery && ! mountpoint -q /mnt/kernel && ! mountpoint -q /mnt/linux && ! mountpoint -q /mnt/port_rom; then
    for gen_dev in /dev/disk/by-id/google-rom-* /dev/sdb; do
        if [ -b "$gen_dev" ]; then
            mkdir -p /mnt/rom
            mount -o discard,defaults,noatime,nofail "$gen_dev" /mnt/rom 2>/dev/null || true
            if mountpoint -q /mnt/rom; then
                break
            fi
        fi
    done
fi

# 2. Configure SSH keepalive to terminate dead sessions
mkdir -p /etc/ssh/sshd_config.d
cat << 'EOF_SSH' > /etc/ssh/sshd_config.d/99-watchdog-keepalive.conf
ClientAliveInterval 60
ClientAliveCountMax 3
EOF_SSH
systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null || true

# 3. Ensure Auto-Idle Shutdown Watchdog script is installed
cat << 'EOF_WATCHDOG' > /usr/local/bin/idle_watchdog.sh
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
    # The runner clears this marker before it offers an interactive prompt.
    if [ -e /run/gcp-build-active ] &&
        pgrep -f '^([^[:space:]]*/)?(bash|sh)[[:space:]]+/tmp/gcp_build_runner[.]sh([[:space:]]|$)' >/dev/null; then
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
EOF_WATCHDOG
chmod +x /usr/local/bin/idle_watchdog.sh

# 4. Install / Update systemd idle-shutdown unit
cat << 'EOF_UNIT' > /etc/systemd/system/idle-shutdown.service
[Unit]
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
EOF_UNIT

# 5. Enable and start Watchdog immediately
systemctl daemon-reload
systemctl enable --now idle-shutdown.service 2>/dev/null || true

# 6. Install live network speed helper & configure tmux status bar (sync with scripts/host/)
cat << 'EOF_NETSPEED' > /usr/local/bin/vm_net_speed.sh
#!/usr/bin/env bash
# GCP-NET-SPEED-V5
MODE="$1"
STATE_FILE="/tmp/vm_net_speed_$(id -u).state"

read -r now_t _ < /proc/uptime || exit 0
read -r rx tx < <(awk '
  /:/ { gsub(/:/, " "); if ($1 != "lo" && $1 !~ /^(veth|docker|br-|virbr)/) { rx += $2; tx += $10; } }
  END { printf "%.0f %.0f\n", rx, tx }
' /proc/net/dev)

read -r _ u n s i w irq sirq st _ < /proc/stat
cpu_total=$((u + n + s + i + w + irq + sirq + st))
cpu_idle=$((i + w))

read -r mem_total mem_avail swap_total swap_free < <(awk '
  /^MemTotal:/ { t = $2 }
  /^MemAvailable:/ { a = $2 }
  /^SwapTotal:/ { st = $2 }
  /^SwapFree:/ { sf = $2 }
  END { printf "%.0f %.0f %.0f %.0f\n", t, a, st, sf }
' /proc/meminfo)

[ -r "$STATE_FILE" ] && read -r prev_t prev_rx prev_tx prev_cpu_total prev_cpu_idle < "$STATE_FILE" 2>/dev/null || true
printf '%s %s %s %s %s\n' "$now_t" "$rx" "$tx" "$cpu_total" "$cpu_idle" > "$STATE_FILE" 2>/dev/null || true

awk -v mode="$MODE" -v now_t="$now_t" -v rx="$rx" -v tx="$tx" \
    -v prev_t="${prev_t:-0}" -v prev_rx="${prev_rx:-0}" -v prev_tx="${prev_tx:-0}" \
    -v cpu_tot="$cpu_total" -v cpu_idl="$cpu_idle" \
    -v prev_cpu_tot="${prev_cpu_total:-0}" -v prev_cpu_idl="${prev_cpu_idle:-0}" \
    -v m_tot="$mem_total" -v m_avail="$mem_avail" \
    -v s_tot="$swap_total" -v s_free="$swap_free" '
  function fmt(b) {
    if (b >= 1048576) return sprintf("%.1f MB/s", b / 1048576);
    if (b >= 1024)    return sprintf("%.0f KB/s", b / 1024);
    return "0 KB/s";
  }
  BEGIN {
    d_tot = cpu_tot - prev_cpu_tot;
    d_idl = cpu_idl - prev_cpu_idl;
    if (d_tot > 0 && d_idl >= 0) {
      cpu_pct = int(100 * (d_tot - d_idl) / d_tot);
      if (cpu_pct < 0) cpu_pct = 0;
      if (cpu_pct > 100) cpu_pct = 100;
    } else {
      cpu_pct = 0;
    }

    if (m_tot > 0) {
      ram_pct = int(100 * (m_tot - m_avail) / m_tot);
    } else {
      ram_pct = 0;
    }

    if (s_tot > 0) {
      swap_pct = int(100 * (s_tot - s_free) / s_tot);
      if (swap_pct < 0) swap_pct = 0;
      if (swap_pct > 100) swap_pct = 100;
    } else {
      swap_pct = 0;
    }

    dt = now_t - prev_t;
    if (prev_t <= 0 || dt <= 0 || dt > 60 || rx < prev_rx || tx < prev_tx) {
      dl_str = "DL 0 KB/s";
      ul_str = "UL 0 KB/s";
    } else {
      dl_str = sprintf("DL %s", fmt((rx - prev_rx) / dt));
      ul_str = sprintf("UL %s", fmt((tx - prev_tx) / dt));
    }

    if (mode == "--tmux") {
      if (cpu_pct >= 85) c_cpu = "#[fg=colour196,bold]";
      else if (cpu_pct >= 50) c_cpu = "#[fg=colour220,bold]";
      else c_cpu = "#[fg=colour82,bold]";

      if (ram_pct >= 85) c_ram = "#[fg=colour196,bold]";
      else if (ram_pct >= 70) c_ram = "#[fg=colour220,bold]";
      else c_ram = "#[fg=colour51,bold]";

      if (swap_pct >= 80) c_swap = "#[fg=colour196,bold]";
      else if (swap_pct >= 40) c_swap = "#[fg=colour220,bold]";
      else if (s_tot > 0) c_swap = "#[fg=colour141,bold]";
      else c_swap = "#[fg=colour245]";

      printf "%sCPU %d%% #[fg=colour242]| %sRAM %d%% #[fg=colour242]| %sSWAP %d%% #[fg=colour242]| #[fg=colour82,bold]%s #[fg=colour242]| #[fg=colour214,bold]%s\n",
             c_cpu, cpu_pct, c_ram, ram_pct, c_swap, swap_pct, dl_str, ul_str;
    } else {
      printf "CPU %d%% | RAM %d%% | SWAP %d%% | %s | %s\n", cpu_pct, ram_pct, swap_pct, dl_str, ul_str;
    }
  }
'
EOF_NETSPEED
chmod +x /usr/local/bin/vm_net_speed.sh

if ! grep -q "GCP-TMUX-STYLE-V20" /etc/tmux.conf 2>/dev/null; then
  sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  cat << 'EOF_TMUX' >> /etc/tmux.conf

# GCP-TMUX-STYLE-V20: low-latency SSH scrolling, mouse copy, type-to-exit scrollback, 3s refresh, CPU/RAM/Swap/Net monitor
set -sg escape-time 10
set -g repeat-time 250
set -g focus-events off
set -g mouse on
set -g set-clipboard on
set -ag terminal-overrides ",xterm*:Ms=\E]52;%p1%s;%p2%s\007,screen*:Ms=\E]52;%p1%s;%p2%s\007,tmux*:Ms=\E]52;%p1%s;%p2%s\007"
bind-key m set-option -g mouse \; display-message "Mouse scroll #{?mouse,ON,OFF}"
bind-key -T root WheelUpPane if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send-keys -M" "copy-mode -e"
bind-key -T copy-mode-vi MouseDown1Pane select-pane \; send-keys -X clear-selection
bind-key -T copy-mode MouseDown1Pane select-pane \; send-keys -X clear-selection
bind-key -T copy-mode-vi MouseDrag1Pane select-pane \; send-keys -X begin-selection
bind-key -T copy-mode MouseDrag1Pane select-pane \; send-keys -X begin-selection
bind-key -T copy-mode-vi DoubleClick1Pane select-pane \; send-keys -X select-word \; send-keys -X copy-selection-no-clear
bind-key -T copy-mode DoubleClick1Pane select-pane \; send-keys -X select-word \; send-keys -X copy-selection-no-clear
bind-key -T copy-mode-vi TripleClick1Pane select-pane \; send-keys -X select-line \; send-keys -X copy-selection-no-clear
bind-key -T copy-mode TripleClick1Pane select-pane \; send-keys -X select-line \; send-keys -X copy-selection-no-clear
bind-key -T copy-mode-vi MouseDragEnd1Pane send-keys -X copy-selection-no-clear
bind-key -T copy-mode MouseDragEnd1Pane send-keys -X copy-selection-no-clear
bind-key -T copy-mode-vi WheelUpPane send-keys -X -N 2 scroll-up
bind-key -T copy-mode WheelUpPane send-keys -X -N 2 scroll-up
bind-key -T copy-mode-vi WheelDownPane send-keys -X -N 2 scroll-down
bind-key -T copy-mode WheelDownPane send-keys -X -N 2 scroll-down
bind-key -T copy-mode-vi S-WheelUpPane send-keys -X halfpage-up
bind-key -T copy-mode S-WheelUpPane send-keys -X halfpage-up
bind-key -T copy-mode-vi S-WheelDownPane send-keys -X halfpage-down
bind-key -T copy-mode S-WheelDownPane send-keys -X halfpage-down
bind-key -T copy-mode-vi Escape send-keys -X cancel
bind-key -T copy-mode Escape send-keys -X cancel
bind-key -T copy-mode-vi C-c send-keys -X cancel
bind-key -T copy-mode C-c send-keys -X cancel
bind-key -T copy-mode-vi Enter if-shell -F "#{selection_present}" "send-keys -X copy-selection-and-cancel" "send-keys -X cancel ; send-keys Enter"
bind-key -T copy-mode Enter if-shell -F "#{selection_present}" "send-keys -X copy-selection-and-cancel" "send-keys -X cancel ; send-keys Enter"
bind-key -T copy-mode-vi Space send-keys -X cancel \; send-keys Space
bind-key -T copy-mode Space send-keys -X cancel \; send-keys Space
bind-key -T copy-mode-vi BSpace send-keys -X cancel \; send-keys BSpace
bind-key -T copy-mode BSpace send-keys -X cancel \; send-keys BSpace
bind-key -T copy-mode-vi DC send-keys -X cancel \; send-keys DC
bind-key -T copy-mode DC send-keys -X cancel \; send-keys DC
bind-key -T copy-mode-vi Tab send-keys -X cancel \; send-keys Tab
bind-key -T copy-mode Tab send-keys -X cancel \; send-keys Tab
bind-key -T copy-mode-vi '!' send-keys -X cancel \; send-keys -H 21
bind-key -T copy-mode '!' send-keys -X cancel \; send-keys -H 21
bind-key -T copy-mode-vi '"' send-keys -X cancel \; send-keys -H 22
bind-key -T copy-mode '"' send-keys -X cancel \; send-keys -H 22
bind-key -T copy-mode-vi '#' send-keys -X cancel \; send-keys -H 23
bind-key -T copy-mode '#' send-keys -X cancel \; send-keys -H 23
bind-key -T copy-mode-vi '$' send-keys -X cancel \; send-keys -H 24
bind-key -T copy-mode '$' send-keys -X cancel \; send-keys -H 24
bind-key -T copy-mode-vi '%' send-keys -X cancel \; send-keys -H 25
bind-key -T copy-mode '%' send-keys -X cancel \; send-keys -H 25
bind-key -T copy-mode-vi '&' send-keys -X cancel \; send-keys -H 26
bind-key -T copy-mode '&' send-keys -X cancel \; send-keys -H 26
bind-key -T copy-mode-vi "'" send-keys -X cancel \; send-keys -H 27
bind-key -T copy-mode "'" send-keys -X cancel \; send-keys -H 27
bind-key -T copy-mode-vi '(' send-keys -X cancel \; send-keys -H 28
bind-key -T copy-mode '(' send-keys -X cancel \; send-keys -H 28
bind-key -T copy-mode-vi ')' send-keys -X cancel \; send-keys -H 29
bind-key -T copy-mode ')' send-keys -X cancel \; send-keys -H 29
bind-key -T copy-mode-vi '*' send-keys -X cancel \; send-keys -H 2a
bind-key -T copy-mode '*' send-keys -X cancel \; send-keys -H 2a
bind-key -T copy-mode-vi '+' send-keys -X cancel \; send-keys -H 2b
bind-key -T copy-mode '+' send-keys -X cancel \; send-keys -H 2b
bind-key -T copy-mode-vi ',' send-keys -X cancel \; send-keys -H 2c
bind-key -T copy-mode ',' send-keys -X cancel \; send-keys -H 2c
bind-key -T copy-mode-vi '-' send-keys -X cancel \; send-keys -H 2d
bind-key -T copy-mode '-' send-keys -X cancel \; send-keys -H 2d
bind-key -T copy-mode-vi '.' send-keys -X cancel \; send-keys -H 2e
bind-key -T copy-mode '.' send-keys -X cancel \; send-keys -H 2e
bind-key -T copy-mode-vi '/' send-keys -X cancel \; send-keys -H 2f
bind-key -T copy-mode '/' send-keys -X cancel \; send-keys -H 2f
bind-key -T copy-mode-vi 0 send-keys -X cancel \; send-keys -H 30
bind-key -T copy-mode 0 send-keys -X cancel \; send-keys -H 30
bind-key -T copy-mode-vi 1 send-keys -X cancel \; send-keys -H 31
bind-key -T copy-mode 1 send-keys -X cancel \; send-keys -H 31
bind-key -T copy-mode-vi 2 send-keys -X cancel \; send-keys -H 32
bind-key -T copy-mode 2 send-keys -X cancel \; send-keys -H 32
bind-key -T copy-mode-vi 3 send-keys -X cancel \; send-keys -H 33
bind-key -T copy-mode 3 send-keys -X cancel \; send-keys -H 33
bind-key -T copy-mode-vi 4 send-keys -X cancel \; send-keys -H 34
bind-key -T copy-mode 4 send-keys -X cancel \; send-keys -H 34
bind-key -T copy-mode-vi 5 send-keys -X cancel \; send-keys -H 35
bind-key -T copy-mode 5 send-keys -X cancel \; send-keys -H 35
bind-key -T copy-mode-vi 6 send-keys -X cancel \; send-keys -H 36
bind-key -T copy-mode 6 send-keys -X cancel \; send-keys -H 36
bind-key -T copy-mode-vi 7 send-keys -X cancel \; send-keys -H 37
bind-key -T copy-mode 7 send-keys -X cancel \; send-keys -H 37
bind-key -T copy-mode-vi 8 send-keys -X cancel \; send-keys -H 38
bind-key -T copy-mode 8 send-keys -X cancel \; send-keys -H 38
bind-key -T copy-mode-vi 9 send-keys -X cancel \; send-keys -H 39
bind-key -T copy-mode 9 send-keys -X cancel \; send-keys -H 39
bind-key -T copy-mode-vi ':' send-keys -X cancel \; send-keys -H 3a
bind-key -T copy-mode ':' send-keys -X cancel \; send-keys -H 3a
bind-key -T copy-mode-vi ';' send-keys -X cancel \; send-keys -H 3b
bind-key -T copy-mode ';' send-keys -X cancel \; send-keys -H 3b
bind-key -T copy-mode-vi '<' send-keys -X cancel \; send-keys -H 3c
bind-key -T copy-mode '<' send-keys -X cancel \; send-keys -H 3c
bind-key -T copy-mode-vi '=' send-keys -X cancel \; send-keys -H 3d
bind-key -T copy-mode '=' send-keys -X cancel \; send-keys -H 3d
bind-key -T copy-mode-vi '>' send-keys -X cancel \; send-keys -H 3e
bind-key -T copy-mode '>' send-keys -X cancel \; send-keys -H 3e
bind-key -T copy-mode-vi '?' send-keys -X cancel \; send-keys -H 3f
bind-key -T copy-mode '?' send-keys -X cancel \; send-keys -H 3f
bind-key -T copy-mode-vi '@' send-keys -X cancel \; send-keys -H 40
bind-key -T copy-mode '@' send-keys -X cancel \; send-keys -H 40
bind-key -T copy-mode-vi A send-keys -X cancel \; send-keys -H 41
bind-key -T copy-mode A send-keys -X cancel \; send-keys -H 41
bind-key -T copy-mode-vi B send-keys -X cancel \; send-keys -H 42
bind-key -T copy-mode B send-keys -X cancel \; send-keys -H 42
bind-key -T copy-mode-vi C send-keys -X cancel \; send-keys -H 43
bind-key -T copy-mode C send-keys -X cancel \; send-keys -H 43
bind-key -T copy-mode-vi D send-keys -X cancel \; send-keys -H 44
bind-key -T copy-mode D send-keys -X cancel \; send-keys -H 44
bind-key -T copy-mode-vi E send-keys -X cancel \; send-keys -H 45
bind-key -T copy-mode E send-keys -X cancel \; send-keys -H 45
bind-key -T copy-mode-vi F send-keys -X cancel \; send-keys -H 46
bind-key -T copy-mode F send-keys -X cancel \; send-keys -H 46
bind-key -T copy-mode-vi G send-keys -X cancel \; send-keys -H 47
bind-key -T copy-mode G send-keys -X cancel \; send-keys -H 47
bind-key -T copy-mode-vi H send-keys -X cancel \; send-keys -H 48
bind-key -T copy-mode H send-keys -X cancel \; send-keys -H 48
bind-key -T copy-mode-vi I send-keys -X cancel \; send-keys -H 49
bind-key -T copy-mode I send-keys -X cancel \; send-keys -H 49
bind-key -T copy-mode-vi J send-keys -X cancel \; send-keys -H 4a
bind-key -T copy-mode J send-keys -X cancel \; send-keys -H 4a
bind-key -T copy-mode-vi K send-keys -X cancel \; send-keys -H 4b
bind-key -T copy-mode K send-keys -X cancel \; send-keys -H 4b
bind-key -T copy-mode-vi L send-keys -X cancel \; send-keys -H 4c
bind-key -T copy-mode L send-keys -X cancel \; send-keys -H 4c
bind-key -T copy-mode-vi M send-keys -X cancel \; send-keys -H 4d
bind-key -T copy-mode M send-keys -X cancel \; send-keys -H 4d
bind-key -T copy-mode-vi N send-keys -X cancel \; send-keys -H 4e
bind-key -T copy-mode N send-keys -X cancel \; send-keys -H 4e
bind-key -T copy-mode-vi O send-keys -X cancel \; send-keys -H 4f
bind-key -T copy-mode O send-keys -X cancel \; send-keys -H 4f
bind-key -T copy-mode-vi P send-keys -X cancel \; send-keys -H 50
bind-key -T copy-mode P send-keys -X cancel \; send-keys -H 50
bind-key -T copy-mode-vi Q send-keys -X cancel \; send-keys -H 51
bind-key -T copy-mode Q send-keys -X cancel \; send-keys -H 51
bind-key -T copy-mode-vi R send-keys -X cancel \; send-keys -H 52
bind-key -T copy-mode R send-keys -X cancel \; send-keys -H 52
bind-key -T copy-mode-vi S send-keys -X cancel \; send-keys -H 53
bind-key -T copy-mode S send-keys -X cancel \; send-keys -H 53
bind-key -T copy-mode-vi T send-keys -X cancel \; send-keys -H 54
bind-key -T copy-mode T send-keys -X cancel \; send-keys -H 54
bind-key -T copy-mode-vi U send-keys -X cancel \; send-keys -H 55
bind-key -T copy-mode U send-keys -X cancel \; send-keys -H 55
bind-key -T copy-mode-vi V send-keys -X cancel \; send-keys -H 56
bind-key -T copy-mode V send-keys -X cancel \; send-keys -H 56
bind-key -T copy-mode-vi W send-keys -X cancel \; send-keys -H 57
bind-key -T copy-mode W send-keys -X cancel \; send-keys -H 57
bind-key -T copy-mode-vi X send-keys -X cancel \; send-keys -H 58
bind-key -T copy-mode X send-keys -X cancel \; send-keys -H 58
bind-key -T copy-mode-vi Y send-keys -X cancel \; send-keys -H 59
bind-key -T copy-mode Y send-keys -X cancel \; send-keys -H 59
bind-key -T copy-mode-vi Z send-keys -X cancel \; send-keys -H 5a
bind-key -T copy-mode Z send-keys -X cancel \; send-keys -H 5a
bind-key -T copy-mode-vi '[' send-keys -X cancel \; send-keys -H 5b
bind-key -T copy-mode '[' send-keys -X cancel \; send-keys -H 5b
bind-key -T copy-mode-vi ']' send-keys -X cancel \; send-keys -H 5d
bind-key -T copy-mode ']' send-keys -X cancel \; send-keys -H 5d
bind-key -T copy-mode-vi '^' send-keys -X cancel \; send-keys -H 5e
bind-key -T copy-mode '^' send-keys -X cancel \; send-keys -H 5e
bind-key -T copy-mode-vi '_' send-keys -X cancel \; send-keys -H 5f
bind-key -T copy-mode '_' send-keys -X cancel \; send-keys -H 5f
bind-key -T copy-mode-vi '`' send-keys -X cancel \; send-keys -H 60
bind-key -T copy-mode '`' send-keys -X cancel \; send-keys -H 60
bind-key -T copy-mode-vi a send-keys -X cancel \; send-keys -H 61
bind-key -T copy-mode a send-keys -X cancel \; send-keys -H 61
bind-key -T copy-mode-vi b send-keys -X cancel \; send-keys -H 62
bind-key -T copy-mode b send-keys -X cancel \; send-keys -H 62
bind-key -T copy-mode-vi c send-keys -X cancel \; send-keys -H 63
bind-key -T copy-mode c send-keys -X cancel \; send-keys -H 63
bind-key -T copy-mode-vi d send-keys -X cancel \; send-keys -H 64
bind-key -T copy-mode d send-keys -X cancel \; send-keys -H 64
bind-key -T copy-mode-vi e send-keys -X cancel \; send-keys -H 65
bind-key -T copy-mode e send-keys -X cancel \; send-keys -H 65
bind-key -T copy-mode-vi f send-keys -X cancel \; send-keys -H 66
bind-key -T copy-mode f send-keys -X cancel \; send-keys -H 66
bind-key -T copy-mode-vi g send-keys -X cancel \; send-keys -H 67
bind-key -T copy-mode g send-keys -X cancel \; send-keys -H 67
bind-key -T copy-mode-vi h send-keys -X cancel \; send-keys -H 68
bind-key -T copy-mode h send-keys -X cancel \; send-keys -H 68
bind-key -T copy-mode-vi i send-keys -X cancel \; send-keys -H 69
bind-key -T copy-mode i send-keys -X cancel \; send-keys -H 69
bind-key -T copy-mode-vi j send-keys -X cancel \; send-keys -H 6a
bind-key -T copy-mode j send-keys -X cancel \; send-keys -H 6a
bind-key -T copy-mode-vi k send-keys -X cancel \; send-keys -H 6b
bind-key -T copy-mode k send-keys -X cancel \; send-keys -H 6b
bind-key -T copy-mode-vi l send-keys -X cancel \; send-keys -H 6c
bind-key -T copy-mode l send-keys -X cancel \; send-keys -H 6c
bind-key -T copy-mode-vi m send-keys -X cancel \; send-keys -H 6d
bind-key -T copy-mode m send-keys -X cancel \; send-keys -H 6d
bind-key -T copy-mode-vi n send-keys -X cancel \; send-keys -H 6e
bind-key -T copy-mode n send-keys -X cancel \; send-keys -H 6e
bind-key -T copy-mode-vi o send-keys -X cancel \; send-keys -H 6f
bind-key -T copy-mode o send-keys -X cancel \; send-keys -H 6f
bind-key -T copy-mode-vi p send-keys -X cancel \; send-keys -H 70
bind-key -T copy-mode p send-keys -X cancel \; send-keys -H 70
bind-key -T copy-mode-vi q send-keys -X cancel \; send-keys -H 71
bind-key -T copy-mode q send-keys -X cancel \; send-keys -H 71
bind-key -T copy-mode-vi r send-keys -X cancel \; send-keys -H 72
bind-key -T copy-mode r send-keys -X cancel \; send-keys -H 72
bind-key -T copy-mode-vi s send-keys -X cancel \; send-keys -H 73
bind-key -T copy-mode s send-keys -X cancel \; send-keys -H 73
bind-key -T copy-mode-vi t send-keys -X cancel \; send-keys -H 74
bind-key -T copy-mode t send-keys -X cancel \; send-keys -H 74
bind-key -T copy-mode-vi u send-keys -X cancel \; send-keys -H 75
bind-key -T copy-mode u send-keys -X cancel \; send-keys -H 75
bind-key -T copy-mode-vi v send-keys -X cancel \; send-keys -H 76
bind-key -T copy-mode v send-keys -X cancel \; send-keys -H 76
bind-key -T copy-mode-vi w send-keys -X cancel \; send-keys -H 77
bind-key -T copy-mode w send-keys -X cancel \; send-keys -H 77
bind-key -T copy-mode-vi x send-keys -X cancel \; send-keys -H 78
bind-key -T copy-mode x send-keys -X cancel \; send-keys -H 78
bind-key -T copy-mode-vi y send-keys -X cancel \; send-keys -H 79
bind-key -T copy-mode y send-keys -X cancel \; send-keys -H 79
bind-key -T copy-mode-vi z send-keys -X cancel \; send-keys -H 7a
bind-key -T copy-mode z send-keys -X cancel \; send-keys -H 7a
bind-key -T copy-mode-vi '{' send-keys -X cancel \; send-keys -H 7b
bind-key -T copy-mode '{' send-keys -X cancel \; send-keys -H 7b
bind-key -T copy-mode-vi '|' send-keys -X cancel \; send-keys -H 7c
bind-key -T copy-mode '|' send-keys -X cancel \; send-keys -H 7c
bind-key -T copy-mode-vi '}' send-keys -X cancel \; send-keys -H 7d
bind-key -T copy-mode '}' send-keys -X cancel \; send-keys -H 7d
bind-key -T copy-mode-vi '~' send-keys -X cancel \; send-keys -H 7e
bind-key -T copy-mode '~' send-keys -X cancel \; send-keys -H 7e
set -g mode-style "bg=colour214,fg=colour232,bold"
set -g history-limit 20000
set -g status-interval 3
set -g status-style "bg=colour235,fg=colour252"
set -g status-left-length 65
set -g status-left "#[bg=colour39,fg=colour232,bold] #{?@build_icon,#{@build_icon},⚙} #{?@build_label,#{@build_label},BUILD} #[bg=colour238,fg=colour255,bold] #{?@build_detail,#{@build_detail},#W} #[bg=colour235] "
set -g window-status-current-format ""
set -g window-status-format ""
set -g status-right-length 180
set -g status-right "#[fg=colour245]Detach #[fg=colour82,bold]Ctrl+b d #[fg=colour242]| #(/usr/local/bin/vm_net_speed.sh --tmux) #[fg=colour242]| #[fg=colour117]#h #[fg=colour252]%I:%M %p %d-%b "
EOF_TMUX
fi
systemctl restart idle-shutdown.service 2>/dev/null || true

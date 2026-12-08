#!/bin/bash
# ==============================================================================
# VM Startup Script: Auto-mounts secondary ROM disks to dedicated paths upon boot
# and ensures the 30-minute Auto-Idle Shutdown Watchdog is installed & running.
# Runs automatically by google-startup-scripts.service at every instance boot.
# ==============================================================================

# 1. Mount Kernel disk to /mnt/kernel if attached
for kern_id in google-kernel-disk google-rom-kernel; do
    dev="/dev/disk/by-id/$kern_id"
    if [ -b "$dev" ]; then
        mkdir -p /mnt/kernel
        if ! mountpoint -q /mnt/kernel; then
            mount -o discard,defaults,noatime,nofail "$dev" /mnt/kernel 2>/dev/null || true
        fi
        resize2fs "$dev" 2>/dev/null || true
        break
    fi
done

# 2. Mount Recovery disk to /mnt/recovery if attached
for rec_id in google-recovery-disk google-rom-recovery; do
    dev="/dev/disk/by-id/$rec_id"
    if [ -b "$dev" ]; then
        mkdir -p /mnt/recovery
        if ! mountpoint -q /mnt/recovery; then
            mount -o discard,defaults,noatime,nofail "$dev" /mnt/recovery 2>/dev/null || true
        fi
        resize2fs "$dev" 2>/dev/null || true
        break
    fi
done

# 2b. Mount Port disk to /mnt/port if attached
for port_id in google-port-disk google-rom-port; do
    dev="/dev/disk/by-id/$port_id"
    if [ -b "$dev" ]; then
        mkdir -p /mnt/port
        if ! mountpoint -q /mnt/port; then
            mount -o discard,defaults,noatime,nofail "$dev" /mnt/port 2>/dev/null || true
        fi
        resize2fs "$dev" 2>/dev/null || true
        break
    fi
done

# 2c. Mount Port ROM Kitchen disk to /mnt/port-rom if attached
for port_rom_id in google-port-rom-disk google-rom-port-rom; do
    dev="/dev/disk/by-id/$port_rom_id"
    if [ -b "$dev" ]; then
        mkdir -p /mnt/port-rom
        if ! mountpoint -q /mnt/port-rom; then
            mount -o discard,defaults,noatime,nofail "$dev" /mnt/port-rom 2>/dev/null || true
        fi
        resize2fs "$dev" 2>/dev/null || true
        break
    fi
done

# 3. Mount ROM disk to /mnt/rom if attached
for rom_id in google-rom-disk google-rom-general google-rom-a16 google-rom-a17; do
    dev="/dev/disk/by-id/$rom_id"
    if [ -b "$dev" ]; then
        mkdir -p /mnt/rom
        if ! mountpoint -q /mnt/rom; then
            mount -o discard,defaults,noatime,nofail "$dev" /mnt/rom 2>/dev/null || true
        fi
        resize2fs "$dev" 2>/dev/null || true
        break
    fi
done

# Fallback: if secondary disk /dev/sdb is attached and none of /mnt/rom, /mnt/recovery, or /mnt/kernel is mounted
if ! mountpoint -q /mnt/rom && ! mountpoint -q /mnt/recovery && ! mountpoint -q /mnt/kernel && ! mountpoint -q /mnt/port && ! mountpoint -q /mnt/port-rom; then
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
IDLE_THRESHOLD_MINUTES=30
CHECK_INTERVAL_SECONDS=60
STATUS_FILE="/run/idle_watchdog.status"
LOG_TAG="idle-watchdog"

idle_count=0
last_pending_id=""

log_msg() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
    logger -t "$LOG_TAG" "$1" 2>/dev/null || true
}

is_busy() {
    if [ -e /run/gcp-build-active ]; then
        echo "BUILD_RUNNER_ACTIVE"
        return 0
    fi

    local build_procs
    build_procs=$(pgrep -f '[s]oong_ui|[s]oong_build|[n]inja|[c]kati|[s]iso|[b]uild/soong/bin/m|[r]om_build\.sh|[g]cp_build_script|repo/main\.py|repo/repo|/usr/local/bin/repo|[u]pload\.py|[s]ignapk|[z]ipalign|[g]it-remote-https|[a]ria2c|[r]clone|[c]lang|[r]ustc|[j]avac|[j]ava|[k]otlinc|[m]etalava|[a]apt2|[s]oong_zip|/d8([[:space:]]|$)|/r8([[:space:]]|$)|/bin/mka' 2>/dev/null | wc -l)
    if [ "$build_procs" -gt 0 ]; then
        echo "BUILD_ACTIVE ($build_procs build processes running)"
        return 0
    fi

    local active_ssh_sockets
    active_ssh_sockets=$(ss -t state established '( sport = :22 )' 2>/dev/null | grep -v 'Local Address' | grep -v '127.0.0.1' | grep -v '::1' | wc -l)

    if [ "$active_ssh_sockets" -gt 0 ]; then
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

        if [ "$found_pts" -eq 1 ] && [ "$min_idle_sec" -lt $((IDLE_THRESHOLD_MINUTES * 60)) ]; then
            local idle_min=$((min_idle_sec / 60))
            echo "SSH_ACTIVE ($active_ssh_sockets socket(s), active ${idle_min}m ago)"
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

        if [ $((idle_count % 5)) -eq 0 ] || [ "$idle_count" -ge $((IDLE_THRESHOLD_MINUTES - 2)) ]; then
            log_msg "VM idle for ${idle_count}/${IDLE_THRESHOLD_MINUTES} minutes (no builds, no active SSH sessions)."
        fi

        if [ "$idle_count" -ge "$IDLE_THRESHOLD_MINUTES" ]; then
            log_msg "Idle threshold reached (${IDLE_THRESHOLD_MINUTES}m). Powering off VM to pause compute billing..."
            echo "SHUTTING_DOWN: Idle for ${IDLE_THRESHOLD_MINUTES} minutes" > "$STATUS_FILE" 2>/dev/null || true
            wall ">>> GCP Auto-Idle Watchdog: Instance idle for ${IDLE_THRESHOLD_MINUTES} minutes. Powering down to pause compute billing..." 2>/dev/null || true
            sync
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

# 6. Install live network speed helper & configure tmux status bar
cat << 'EOF_NETSPEED' > /usr/local/bin/vm_net_speed.sh
#!/usr/bin/env bash
# GCP-NET-SPEED-V4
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

read -r mem_total mem_avail < <(awk '
  /^MemTotal:/ { t = $2 }
  /^MemAvailable:/ { a = $2 }
  END { printf "%.0f %.0f\n", t, a }
' /proc/meminfo)

[ -r "$STATE_FILE" ] && read -r prev_t prev_rx prev_tx prev_cpu_total prev_cpu_idle < "$STATE_FILE" 2>/dev/null || true
printf '%s %s %s %s %s\n' "$now_t" "$rx" "$tx" "$cpu_total" "$cpu_idle" > "$STATE_FILE" 2>/dev/null || true

awk -v mode="$MODE" -v now_t="$now_t" -v rx="$rx" -v tx="$tx" \
    -v prev_t="${prev_t:-0}" -v prev_rx="${prev_rx:-0}" -v prev_tx="${prev_tx:-0}" \
    -v cpu_tot="$cpu_total" -v cpu_idl="$cpu_idle" \
    -v prev_cpu_tot="${prev_cpu_total:-0}" -v prev_cpu_idl="${prev_cpu_idle:-0}" \
    -v m_tot="$mem_total" -v m_avail="$mem_avail" '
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

      printf "%sCPU %d%% #[fg=colour242]| %sRAM %d%% #[fg=colour242]| #[fg=colour82,bold]%s #[fg=colour242]| #[fg=colour214,bold]%s\n",
             c_cpu, cpu_pct, c_ram, ram_pct, dl_str, ul_str;
    } else {
      printf "CPU %d%% | RAM %d%% | %s | %s\n", cpu_pct, ram_pct, dl_str, ul_str;
    }
  }
'
EOF_NETSPEED
chmod +x /usr/local/bin/vm_net_speed.sh

if ! grep -q "GCP-TMUX-STYLE-V11" /etc/tmux.conf 2>/dev/null; then
  sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  cat << 'EOF_TMUX' >> /etc/tmux.conf

# GCP-TMUX-STYLE-V11: high-contrast dark footer, 1s refresh, CPU/RAM/Net monitor, dynamic build pills & shortcuts
set -g mouse on
set -g set-clipboard on
bind-key m set-option -g mouse
bind-key -T copy-mode-vi MouseDown1Pane select-pane \; send-keys -X cancel
bind-key -T copy-mode MouseDown1Pane select-pane \; send-keys -X cancel
bind-key -T copy-mode-vi MouseDragEnd1Pane send-keys -X copy-pipe-and-cancel
bind-key -T copy-mode MouseDragEnd1Pane send-keys -X copy-pipe-and-cancel
set -g history-limit 50000
set -g status-interval 1
set -g status-style "bg=colour235,fg=colour252"
set -g status-left-length 60
set -g status-left "#[bg=colour39,fg=colour232,bold] #{?@build_icon,#{@build_icon},⚙} #{?@build_label,#{@build_label},BUILD} #[bg=colour238,fg=colour255,bold] #{?@build_detail,#{@build_detail},#W} #[bg=colour235] "
set -g window-status-current-format ""
set -g window-status-format ""
set -g status-right-length 160
set -g status-right "#[fg=colour245]Detach #[fg=colour82,bold]Ctrl+b d #[fg=colour242]| #(/usr/local/bin/vm_net_speed.sh --tmux) #[fg=colour242]| #[fg=colour117]#h #[fg=colour252]%H:%M %d-%b "
EOF_TMUX
fi
systemctl restart idle-shutdown.service 2>/dev/null || true

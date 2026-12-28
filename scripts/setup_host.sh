#!/usr/bin/env bash
# ==============================================================================
# setup_host.sh: Host Environment Provisioning on GCP 30GB Boot Disk
# Installs all OS dependencies, repo, ccache, and git on the persistent boot disk.
# Secondary ROM disk provisioning is completely decoupled and optional.
# ==============================================================================
set -e

export DEBIAN_FRONTEND=noninteractive

echo "============================================================"
echo " [1/5] Installing Android Build Packages on 30GB Boot Disk..."
echo "============================================================"
sudo DEBIAN_FRONTEND=noninteractive apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
    bc \
    bison \
    build-essential \
    ccache \
    curl \
    flex \
    g++-multilib \
    gcc-multilib \
    git \
    git-lfs \
    gnupg \
    gperf \
    htop \
    imagemagick \
    jq \
    libc6-dev-i386 \
    libelf-dev \
    libgl1-mesa-dev \
    libncurses-dev \
    libssl-dev \
    libxml2 \
    libxml2-utils \
    lzop \
    ninja-build \
    pngcrush \
    python3 \
    python3-pip \
    python-is-python3 \
    rsync \
    schedtool \
    squashfs-tools \
    tmux \
    tree \
    unzip \
    xsltproc \
    zip \
    zlib1g-dev \
    aria2 \
    p7zip-full \
    e2fsprogs \
    brotli

_avail_opt=()
for _opt_pkg in openjdk-17-jdk libsdl1.2-dev libncurses5 libncurses5-dev lib32ncurses5-dev lib32ncurses-dev lib32readline-dev lib32z1-dev erofs-utils android-sdk-libsparse-utils; do
    if apt-cache show "$_opt_pkg" >/dev/null 2>&1; then
        _avail_opt+=("$_opt_pkg")
    fi
done
if [ "${#_avail_opt[@]}" -gt 0 ]; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "${_avail_opt[@]}" || true
fi

echo "============================================================"
echo " [2/5] Installing Google repo Tool on 30GB Boot Disk..."
echo "============================================================"
sudo curl -s https://storage.googleapis.com/git-repo-downloads/repo > /tmp/repo
sudo chmod a+x /tmp/repo
sudo mv /tmp/repo /usr/local/bin/repo

echo "============================================================"
echo " [3/5] Configuring Git & CCache on Boot Disk..."
echo "============================================================"
if [ -z "$(git config --global user.name 2>/dev/null)" ]; then
    git config --global user.name "Android Builder"
fi
if [ -z "$(git config --global user.email 2>/dev/null)" ]; then
    git config --global user.email "android-builder@noreply.github.com"
fi
git config --global color.ui auto

# Persistent ccache on the boot disk (cap configured via configs/vm_preset.json)
CCACHE_CAP=""
for _preset in "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/configs/vm_preset.json" \
               "$HOME/.gcp_farm/configs/vm_preset.json" \
               "$HOME/vm_preset.json"; do
    if [ -f "$_preset" ]; then
        CCACHE_CAP=$(python3 - "$_preset" <<'EOF_CC' 2>/dev/null || true
import json, re, sys
try:
    raw = str(json.load(open(sys.argv[1], encoding="utf-8")).get("ccache_size", "")).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:([kKmMgGtT])[iI]?[bB]?)?", raw)
    if m:
        print(f"{m.group(1)}{(m.group(2) or 'G').upper()}")
    elif raw:
        print(raw)
except Exception:
    pass
EOF_CC
)
        [ -n "$CCACHE_CAP" ] && break
    fi
done
CCACHE_CAP="${CCACHE_CAP:-20G}"
CCACHE_CAP_CONF=$(python3 - "$CCACHE_CAP" <<'EOF_CONF' 2>/dev/null || echo "$CCACHE_CAP"
import re, sys
v = sys.argv[1].strip()
m = re.fullmatch(r"(\d+)([KMGT])", v, re.I)
print(f"{m.group(1)}.0{m.group(2).upper()}" if m else v)
EOF_CONF
)
echo "Configuring ccache max_size=${CCACHE_CAP}..."

mkdir -p "$HOME/.ccache"
ccache -M "$CCACHE_CAP"
ccache -o max_size="$CCACHE_CAP"
ccache -o compression=true

# Enforce in ~/.ccache/ccache.conf
cat << EOF > "$HOME/.ccache/ccache.conf"
max_size = ${CCACHE_CAP_CONF}
compression = true
EOF

# Enforce OS-level default in /etc/ccache.conf
sudo mkdir -p /etc
sudo tee /etc/ccache.conf > /dev/null << EOF
max_size = ${CCACHE_CAP_CONF}
compression = true
EOF

# Enforce system-wide in /etc/profile.d/ccache.sh (no override allowed)
sudo tee /etc/profile.d/ccache.sh > /dev/null << EOF
export CCACHE_DIR="\${HOME}/.ccache"
export CCACHE_MAXSIZE="${CCACHE_CAP}"
readonly CCACHE_MAXSIZE
export USE_CCACHE=1
export CCACHE_EXEC="\$(which ccache 2>/dev/null || echo /usr/bin/ccache)"
export PATH="/usr/lib/ccache:\${PATH}"
EOF
sudo chmod 644 /etc/profile.d/ccache.sh

# Update environment variables in ~/.bashrc (no override allowed)
sed -i '/# Android Build Environment (CCache on Boot Disk)/,/ANDROID_JACK_VM_ARGS/d' "$HOME/.bashrc" 2>/dev/null || true
sed -i '/USE_CCACHE/d' "$HOME/.bashrc" 2>/dev/null || true
sed -i '/CCACHE_MAXSIZE/d' "$HOME/.bashrc" 2>/dev/null || true

cat << EOF >> "$HOME/.bashrc"

# Android Build Environment (CCache on Boot Disk - ${CCACHE_CAP} cap enforced)
export USE_CCACHE=1
export CCACHE_DIR="\$HOME/.ccache"
export CCACHE_EXEC="\$(which ccache 2>/dev/null || echo /usr/bin/ccache)"
export CCACHE_MAXSIZE="${CCACHE_CAP}"
readonly CCACHE_MAXSIZE
export PATH="/usr/lib/ccache:\$PATH"
export ANDROID_JACK_VM_ARGS="-Dfile.encoding=UTF-8 -XX:+TieredCompilation -Xmx4G"
EOF

# Ensure user SSH directory exists with safe permissions
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"

echo "============================================================"
echo " [4/5] Checking Secondary ROM Storage Disk (Optional)..."
echo "============================================================"
# Mount ROM disk to /mnt/rom, Recovery disk to /mnt/recovery, and Kernel disk to /mnt/kernel.
FOUND_SECONDARY=0

mount_secondary_disk() {
    local label="$1" mount_pt="$2"
    shift 2
    for disk_id in "$@"; do
        local dev_path="/dev/disk/by-id/$disk_id"
        if [ -b "$dev_path" ]; then
            local real_dev
            real_dev=$(readlink -f "$dev_path" 2>/dev/null || echo "$dev_path")
            FOUND_SECONDARY=1
            echo "Detected ${label} disk: $dev_path -> $mount_pt"
            if [ -z "$(findmnt -rn -S "$real_dev" 2>/dev/null || true)" ] && \
               ! sudo blkid "$real_dev" 2>/dev/null | grep -q 'TYPE="ext4"'; then
                echo "Formatting $dev_path with ext4..."
                sudo mkfs.ext4 -m 1 -F "$real_dev"
            else
                echo "Existing ext4 filesystem detected on $dev_path (skipping format)."
            fi
            sudo mkdir -p "$mount_pt"
            if ! mountpoint -q "$mount_pt"; then
                sudo mount -o discard,defaults,noatime,nofail "$real_dev" "$mount_pt"
            elif findmnt -rn -M "$mount_pt" -o OPTIONS 2>/dev/null | tr ',' '\n' | grep -qx 'ro'; then
                sudo mount -o remount,rw,discard,noatime "$mount_pt"
            fi
            sudo resize2fs "$real_dev" 2>/dev/null || true
            sudo chown "$USER:$USER" "$mount_pt"
            echo "${label} storage mounted successfully at $mount_pt."
            break
        fi
    done
}

mount_secondary_disk "Kernel" /mnt/kernel google-kernel-disk google-rom-kernel
mount_secondary_disk "Recovery" /mnt/recovery google-recovery-disk google-rom-recovery
mount_secondary_disk "ROM & General" /mnt/rom google-rom-disk google-general-disk google-rom-general

if [ "$FOUND_SECONDARY" -eq 0 ]; then
    echo "No secondary ROM disk attached at the moment."
    echo "Boot disk packages, ccache, repo and SSH keys are 100% ready."
fi

echo "============================================================"
echo " [5/5] Configuring 30-Minute Auto-Idle Shutdown Watchdog..."
echo "============================================================"
RAW_BASE="https://raw.githubusercontent.com/custom-rom-tools/gcp_script/main/scripts"
install_host_asset() {
    local rel="$1" dest="$2" mode="$3" local_home="$4"
    if [ -n "$local_home" ] && [ -f "$local_home" ]; then
        sudo install -m "$mode" "$local_home" "$dest"
    elif [ -f "$HOME/.gcp_farm/scripts/$rel" ]; then
        sudo install -m "$mode" "$HOME/.gcp_farm/scripts/$rel" "$dest"
    else
        curl -fsSL "$RAW_BASE/$rel" | sudo tee "$dest" > /dev/null
        sudo chmod "$mode" "$dest"
    fi
}

install_host_asset "idle_watchdog.sh" /usr/local/bin/idle_watchdog.sh 755 "$HOME/idle_watchdog.sh"

sudo tee /etc/systemd/system/idle-shutdown.service > /dev/null << 'EOF_UNIT'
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

sudo systemctl daemon-reload
sudo systemctl enable --now idle-shutdown.service
sudo systemctl restart idle-shutdown.service
echo "Auto-Idle Shutdown Watchdog active (30 min threshold)."

# Install live network speed reporter and tmux styling from single source of truth
install_host_asset "host/vm_net_speed.sh" /usr/local/bin/vm_net_speed.sh 755 "$HOME/vm_net_speed.sh"

if ! grep -q "GCP-TMUX-STYLE-V25" /etc/tmux.conf 2>/dev/null; then
  sudo sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  TMP_TMUX="/tmp/gcp_tmux_conf.$$"
  install_host_asset "host/tmux.conf" "$TMP_TMUX" 644 "$HOME/tmux.conf"
  printf '\n' | sudo tee -a /etc/tmux.conf > /dev/null
  cat "$TMP_TMUX" | sudo tee -a /etc/tmux.conf > /dev/null
  sudo rm -f "$TMP_TMUX"
  tmux source-file /etc/tmux.conf 2>/dev/null || true
fi

echo "============================================================"
echo " Verification:"
echo "============================================================"
df -h / /mnt/rom /mnt/recovery /mnt/kernel /mnt/linux /mnt/port_rom 2>/dev/null || true
swapon --show
ccache -s

echo "=== Host Setup Complete! ==="

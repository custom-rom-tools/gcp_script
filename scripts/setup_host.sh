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
sudo apt-get update -y
sudo apt-get install -y \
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
    lib32ncurses5-dev \
    lib32readline-dev \
    lib32z1-dev \
    libc6-dev-i386 \
    libelf-dev \
    libgl1-mesa-dev \
    libncurses5 \
    libncurses5-dev \
    libsdl1.2-dev \
    libssl-dev \
    libxml2 \
    libxml2-utils \
    lzop \
    ninja-build \
    openjdk-17-jdk \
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

sudo apt-get install -y erofs-utils android-sdk-libsparse-utils 2>/dev/null || true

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

# Persistent ccache on the boot disk (enforced 15 GB cap, system-wide)
mkdir -p "$HOME/.ccache"
ccache -M 15G
ccache -o max_size=15G
ccache -o compression=true

# Enforce in ~/.ccache/ccache.conf
cat << 'EOF' > "$HOME/.ccache/ccache.conf"
max_size = 15.0G
compression = true
EOF

# Enforce OS-level default in /etc/ccache.conf
sudo mkdir -p /etc
sudo tee /etc/ccache.conf > /dev/null << 'EOF'
max_size = 15.0G
compression = true
EOF

# Enforce system-wide in /etc/profile.d/ccache.sh (no override allowed)
sudo tee /etc/profile.d/ccache.sh > /dev/null << 'EOF'
export CCACHE_DIR="${HOME}/.ccache"
export CCACHE_MAXSIZE="15G"
readonly CCACHE_MAXSIZE
export USE_CCACHE=1
export CCACHE_EXEC="$(which ccache 2>/dev/null || echo /usr/bin/ccache)"
export PATH="/usr/lib/ccache:${PATH}"
EOF
sudo chmod 644 /etc/profile.d/ccache.sh

# Update environment variables in ~/.bashrc (no override allowed)
sed -i '/# Android Build Environment (CCache on Boot Disk)/,/ANDROID_JACK_VM_ARGS/d' "$HOME/.bashrc" 2>/dev/null || true
sed -i '/USE_CCACHE/d' "$HOME/.bashrc" 2>/dev/null || true
sed -i '/CCACHE_MAXSIZE/d' "$HOME/.bashrc" 2>/dev/null || true

cat << 'EOF' >> "$HOME/.bashrc"

# Android Build Environment (CCache on Boot Disk - 15GB cap enforced)
export USE_CCACHE=1
export CCACHE_DIR="$HOME/.ccache"
export CCACHE_EXEC="$(which ccache 2>/dev/null || echo /usr/bin/ccache)"
export CCACHE_MAXSIZE="15G"
readonly CCACHE_MAXSIZE
export PATH="/usr/lib/ccache:$PATH"
export ANDROID_JACK_VM_ARGS="-Dfile.encoding=UTF-8 -XX:+TieredCompilation -Xmx4G"
EOF

# Ensure user SSH directory exists with safe permissions
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"

echo "============================================================"
echo " [4/5] Checking Secondary ROM Storage Disk (Optional)..."
echo "============================================================"
# Mount ROM disk to /mnt/rom, Recovery disk to /mnt/recovery, Kernel disk to /mnt/kernel, Linux OS disk to /mnt/port, and Port ROM disk to /mnt/port-rom.
FOUND_SECONDARY=0

# 0a. Port ROM Kitchen Disk -> /mnt/port-rom
for port_rom_id in google-port-rom-disk google-rom-port-rom; do
    PORT_ROM_DEV="/dev/disk/by-id/$port_rom_id"
    if [ -b "$PORT_ROM_DEV" ]; then
        FOUND_SECONDARY=1
        echo "Detected Port ROM Kitchen disk: $PORT_ROM_DEV -> /mnt/port-rom"
        if ! blkid "$PORT_ROM_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
            echo "Formatting $PORT_ROM_DEV with ext4..."
            sudo mkfs.ext4 -m 1 -F "$PORT_ROM_DEV"
        fi
        sudo mkdir -p /mnt/port-rom
        if ! mountpoint -q /mnt/port-rom; then
            sudo mount -o discard,defaults,noatime,nofail "$PORT_ROM_DEV" /mnt/port-rom
        fi
        sudo resize2fs "$PORT_ROM_DEV" 2>/dev/null || true
        sudo chown "$USER:$USER" /mnt/port-rom
        echo "Port ROM Kitchen storage mounted successfully at /mnt/port-rom."
        break
    fi
done

# 0. Port Disk -> /mnt/port
for port_id in google-port-disk google-rom-port; do
    PORT_DEV="/dev/disk/by-id/$port_id"
    if [ -b "$PORT_DEV" ]; then
        FOUND_SECONDARY=1
        echo "Detected Linux Port disk: $PORT_DEV -> /mnt/port"
        if ! blkid "$PORT_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
            echo "Formatting $PORT_DEV with ext4..."
            sudo mkfs.ext4 -m 1 -F "$PORT_DEV"
        fi
        sudo mkdir -p /mnt/port
        if ! mountpoint -q /mnt/port; then
            sudo mount -o discard,defaults,noatime,nofail "$PORT_DEV" /mnt/port
        fi
        sudo resize2fs "$PORT_DEV" 2>/dev/null || true
        sudo chown "$USER:$USER" /mnt/port
        echo "Port storage mounted successfully at /mnt/port."
        break
    fi
done

# 1. Kernel Disk -> /mnt/kernel
for kern_id in google-kernel-disk google-rom-kernel; do
    KERN_DEV="/dev/disk/by-id/$kern_id"
    if [ -b "$KERN_DEV" ]; then
        FOUND_SECONDARY=1
        echo "Detected Kernel disk: $KERN_DEV -> /mnt/kernel"
        if ! blkid "$KERN_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
            echo "Formatting $KERN_DEV with ext4..."
            sudo mkfs.ext4 -m 1 -F "$KERN_DEV"
        fi
        sudo mkdir -p /mnt/kernel
        if ! mountpoint -q /mnt/kernel; then
            sudo mount -o discard,defaults,noatime,nofail "$KERN_DEV" /mnt/kernel
        fi
        sudo resize2fs "$KERN_DEV" 2>/dev/null || true
        sudo chown "$USER:$USER" /mnt/kernel
        echo "Kernel storage mounted successfully at /mnt/kernel."
        break
    fi
done

# 2. Recovery Disk -> /mnt/recovery
for rec_id in google-recovery-disk google-rom-recovery; do
    REC_DEV="/dev/disk/by-id/$rec_id"
    if [ -b "$REC_DEV" ]; then
        FOUND_SECONDARY=1
        echo "Detected Recovery disk: $REC_DEV -> /mnt/recovery"
        if ! blkid "$REC_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
            echo "Formatting $REC_DEV with ext4..."
            sudo mkfs.ext4 -m 1 -F "$REC_DEV"
        fi
        sudo mkdir -p /mnt/recovery
        if ! mountpoint -q /mnt/recovery; then
            sudo mount -o discard,defaults,noatime,nofail "$REC_DEV" /mnt/recovery
        fi
        sudo resize2fs "$REC_DEV" 2>/dev/null || true
        sudo chown "$USER:$USER" /mnt/recovery
        echo "Recovery storage mounted successfully at /mnt/recovery."
        break
    fi
done

# 2. ROM & Kernel Disk -> /mnt/rom
for rom_id in google-rom-disk google-rom-general google-rom-a16 google-rom-a17; do
    ROM_DEV="/dev/disk/by-id/$rom_id"
    if [ -b "$ROM_DEV" ]; then
        FOUND_SECONDARY=1
        echo "Detected ROM & Kernel disk: $ROM_DEV -> /mnt/rom"
        if ! blkid "$ROM_DEV" 2>/dev/null | grep -q 'TYPE="ext4"'; then
            echo "Formatting $ROM_DEV with ext4..."
            sudo mkfs.ext4 -m 1 -F "$ROM_DEV"
        fi
        sudo mkdir -p /mnt/rom
        if ! mountpoint -q /mnt/rom; then
            sudo mount -o discard,defaults,noatime,nofail "$ROM_DEV" /mnt/rom
        fi
        sudo resize2fs "$ROM_DEV" 2>/dev/null || true
        sudo chown "$USER:$USER" /mnt/rom
        echo "ROM storage mounted successfully at /mnt/rom."
        break
    fi
done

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

if ! grep -q "GCP-TMUX-STYLE-V17" /etc/tmux.conf 2>/dev/null; then
  sudo sed -i '/# GCP Build Farm:/,$d;/# GCP-TMUX-STYLE-V/,$d' /etc/tmux.conf 2>/dev/null || true
  TMP_TMUX="/tmp/gcp_tmux_conf.$$"
  install_host_asset "host/tmux.conf" "$TMP_TMUX" 644 "$HOME/tmux.conf"
  printf '\n' | sudo tee -a /etc/tmux.conf > /dev/null
  cat "$TMP_TMUX" | sudo tee -a /etc/tmux.conf > /dev/null
  rm -f "$TMP_TMUX"
fi

echo "============================================================"
echo " Verification:"
echo "============================================================"
df -h / /mnt/rom /mnt/recovery /mnt/kernel /mnt/port /mnt/port-rom 2>/dev/null || true
swapon --show
ccache -s

echo "=== Host Setup Complete! ==="

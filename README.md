# GCP Build Farm for Android ROMs, Recoveries & Kernels

Cloud build automation and management CLI for compiling custom Android ROMs,
recoveries and kernels for Realme Atoll devices (`sm7125`, `RMX2061`, `RMX2170`,
`RMX3081`).

The project uses a single modular Python branch: the interactive dashboard,
build pipelines, VM lifecycle and storage helpers all live together under
`cli/` and `scripts/`.

---

## Architecture & Storage Design

* **Compute instance (`c2d-standard-16`)**:
  * 16 AMD EPYC Milan vCPUs, 64 GB physical RAM, `us-central1-a` by default.
  * Compute-optimised for Clang/Soong/Ninja throughput; billing only while RUNNING.
* **Boot disk (`30-50 GB pd-standard`)**:
  * Ubuntu 22.04 LTS, toolchains, `repo`, Ninja, Python and a persistent ccache
    (5 GB cap) on the boot disk.
* **Build data disks (`pd-balanced SSD`, 4 disks total)**:
  * `gcp-rom-disk` (500 GB) -> `/mnt/rom` (Android ROM builds)
  * `gcp-recovery-disk` (300 GB) -> `/mnt/recovery` (OrangeFox, TWRP)
  * `gcp-kernel-disk` (100 GB) -> `/mnt/kernel` (Standalone AnyKernel3 kernel)
  * `gcp-general-disk` (500 GB) -> shared fallback for any build (mounted on demand at `/mnt/rom`, `/mnt/recovery`, `/mnt/kernel`, `/mnt/linux`, or `/mnt/port_rom`; guest device name `rom-general`).
  * Workspaces stay isolated: `/mnt/rom/evox`, `/mnt/port_rom/nothingos`,
    `/mnt/recovery/ofrp`, `/mnt/kernel/atoll`, `/mnt/linux/halium-11.0`.
* **Memory & swap**:
  * Pure 64 GB RAM mode by default.
  * On-demand swapfiles can be created on `/mnt/rom`,
    `/mnt/recovery` or the boot disk.

### Remote execution & caching

The CLI talks to the VM through direct `ssh`/`scp` with
`ControlMaster`/`ControlPersist`, falling back to `gcloud compute ssh` only when
the local Google key is unavailable. VM state/IP lookups and GCP API results are
cached for a few seconds, so menu redraws do not repeatedly hit the API.

Builds run inside the remote `rom-build` tmux session. The runner writes
`build.status`, `build.log` and `.gcp_build_target` at the root of the active
mount, and deploys the 30-minute idle-shutdown systemd watchdog before launch.

---

## Quick Start

```bash
./gcp_menu.sh            # Interactive dashboard (VM selector first)
./gcp_menu.sh setup      # First-time host provisioning on the VM
./gcp_menu.sh upload-key # Upload ~/.ssh/sf_key for SourceForge uploads
```

The startup selector discovers all VMs in the project and lets you choose the
active build target, create a VM, delete a VM, or start/stop any VM.

The selector's **Billing & Credits** page reads the active project's linked
billing account and configured budgets. It builds a direct link to that
account's Google Cloud Credits page, which shows the current Welcome credit
balance and expiry. Google does not expose those promotional-credit details
through its supported Cloud Billing REST API, so the tool does not estimate
them from incomplete billing exports or require you to enter a grant amount.
The billing page does not configure BigQuery exports or run BigQuery cost
queries. Billing account and budget details require the signed-in `gcloud`
account to have the matching Cloud Billing viewer permissions.

---

## Interactive Dashboard

```
[BUILD TARGETS]                             [DOWNLOADS TO MAC]
 1) Android 16 ROMs                          7) Download ROM (.zip)
 2) Android 17 ROMs                          8) Download Port ROM (.zip)
 3) Port ROMs (A16 OEM Kitchen)              9) Download Recovery (.img/.zip)
 4) Recovery                                10) Download Kernel (.zip/.img)
 5) Kernel (AnyKernel3)                     11) Download Linux OS (UT / SFOS)
 6) Linux OS (Ubuntu Touch / Sailfish)      12) Download Build Log (.log)

[MONITOR]                                   [VM MANAGEMENT & TOOLS]
13) Live Build Progress (tmux)              17-20) VM Info / Start / Stop / Restart
14) Build Status & Error Logs               21-24) Disk / Swap / Machine / SSH
15) Stop Active Build                       25-26) Setup & Tools / Upload Links
16) Live System Monitor (htop/top/net)          0) Switch VM   r) Reload   q) Quit
```

Device menus mirror the original shell menu:
* ROM: `RMX2170`, `RMX2061`, `RMX3081`, or all-devices batch.
* Recovery: unified `sm7125` first, then each device, then the batch.
* Kernel builds produce standalone AnyKernel3 ZIPs for Android 16 and 17.

Interactive builds ask for the variant, SourceForge/Gofile upload and shutdown
behaviour. Disk formatting is a CLI-only option (`--format`); the general disk
prompts before wiping existing data when a different target is detected.

---

## Command-Line Usage

### Build ROM
```bash
# Defaults: evolution / 16 / RMX2170 (userdebug)
./gcp_menu.sh build

# Evolution X 16, Realme 7 Pro, SourceForge upload
./gcp_menu.sh build --rom evolution --ver 16 --dev RMX2170 --sf

# LineageOS 17, Realme 6 Pro, user build
./gcp_menu.sh build --rom lineage --ver 17 --dev RMX2061 --type user

# All devices batch, clean disk first
./gcp_menu.sh build --rom evolution --ver 16 --dev all --format

# Keep the VM running after the build (default CLI behaviour is shutdown)
./gcp_menu.sh build --rom evolution --dev RMX2170 --keep-alive
```

### Build Recovery
```bash
# Defaults: ofrp / sm7125 (eng)
./gcp_menu.sh recovery

# TWRP for a single device
./gcp_menu.sh recovery --flavor twrp --dev RMX2170 --type userdebug

# OrangeFox + TWRP batch for all devices
./gcp_menu.sh recovery --flavor all --dev all --format
```

### Build Kernel

The default Android 16 build produces one unified `sm7125` ZIP per custom
flavor for RMX2061, RMX2170 and RMX3081. The `custom` group includes
KernelSU-Next, SukiSU-Ultra, BakaSU and MamboSU. Use `all` to include
the stock kernel or select individual flavors by name.

```bash
./gcp_menu.sh kernel
./gcp_menu.sh kernel --ver 16 --dev sm7125 --flavor bakasu
./gcp_menu.sh kernel --ver 17 --dev sm7125 --flavor mambosu
./gcp_menu.sh kernel --ver 17 --flavor bakasu,mambosu
./gcp_menu.sh kernel --ver 16 --flavor all
```

The standalone builder uses the branches in `configs/kernel.json` and writes
AnyKernel3 ZIPs to `/mnt/kernel/atoll/out/kernel`. Uploads go under
`DEVICE/Kernel/<version>`. To check a selection locally without a VM, run
`python3 scripts/build.py --kernel atoll --ver 17 --dev sm7125 --kernel-flavor custom --dry-run`.

### Downloads
```bash
./gcp_menu.sh download-rom              # Interactive file picker
./gcp_menu.sh download-recovery
./gcp_menu.sh download-kernel
./gcp_menu.sh download-log

./gcp_menu.sh download-rom --all        # Download every matching artifact
./gcp_menu.sh download-kernel --pick 1,3
```

ROM and recovery downloads scan the product output tree. Kernel downloads
also include the standalone ZIPs. In the interactive menu you can pick individual files
(`1,3`), a range (`1-3`), all files (Enter/`all`), or cancel (`q`). All files
land in `~/Downloads`. Log downloads save one cleaned file named
`build_rom_<timestamp>.log`, with ANSI escapes and carriage returns removed.

### VM, Disk, Swap & Session Management
```bash
./gcp_menu.sh status                  # VM state, IP, machine type, zone
./gcp_menu.sh start | stop            # Power lifecycle with capacity failover
./gcp_menu.sh ssh                     # Interactive SSH shell
./gcp_menu.sh tmux | attach           # Attach to the live build session
./gcp_menu.sh htop | top | net        # Live process / network monitor
./gcp_menu.sh vms                     # Switch active VM
./gcp_menu.sh links                   # Show upload links (works while stopped)
./gcp_menu.sh info                    # Farm specifications and rates

./gcp_menu.sh create-disk general 500
./gcp_menu.sh delete-disk general
./gcp_menu.sh attach-disk | detach-disk [name]
./gcp_menu.sh format-disk general     # accepts rom/recovery/general or full name
./gcp_menu.sh swap                    # Interactive swap manager
./gcp_menu.sh swap-create 16 /mnt/rom/swapfile
./gcp_menu.sh swap-off

./gcp_menu.sh logs                    # Build status dashboard
./gcp_menu.sh log-errors              # Scan newest log for FAILED/error lines
./gcp_menu.sh stop-build              # Kill the runner and compiler processes
./gcp_menu.sh machine-type [type]     # Switch machine type in place
```

---

## Machine Types & Auto-Failover

| Rank | Machine Type | CPU Architecture | Hourly Cost | Notes |
| :---: | :--- | :--- | :---: | :--- |
| **1** | **`c2d-standard-16`** *(Default)* | AMD EPYC Milan (Compute-Opt) | **~$0.726 / hr** | Fastest AOSP build: large L3 cache and high boost. |
| **2** | **`t2d-standard-16`** | AMD EPYC Milan (1:1 Cores) | **~$0.675 / hr** | Cheapest 16-core option. |
| **3** | **`c2-standard-16`** | Intel Xeon Cascade Lake | **~$0.835 / hr** | Intel fallback pool. |

Startup follows the 32/16/8 rule: a stopped 32-core VM tries 32-core types
only, from cheapest to costliest. A stopped 16-core or 8-core VM starts in
the 16-core tier, also from cheapest to costliest. Persistent disks,
mountpoints, ccache and workspaces are preserved.

---

## Cost Protection

1. **30-minute idle watchdog**:
   * `idle-shutdown.service` runs `/usr/local/bin/idle_watchdog.sh` every minute.
   * The VM powers off only after 30 minutes without build or transfer activity,
     running terminal jobs, or recent terminal input. An untouched tmux or SSH prompt can time out.
   * Deploy or inspect it from **Setup & Tools -> 4**, or CLI
     `./gcp_menu.sh watchdog`.
2. **Post-build shutdown**:
   * CLI builds shut down on success by default; `--keep-alive` or
     `--shutdown false` keeps the VM running.
   * Failed builds stay online for debugging and rely on the idle watchdog.
3. **Disk lifecycle**:
   * Storage is billed while disks exist. Delete unused disks from the Disk
     Manager (option 8) or `./gcp_menu.sh delete-disk`.
   * Missing disks are recreated/attached automatically when a build starts.

---

## Repository Layout

Each build target domain is isolated across config (`configs/`), local control panel (`cli/targets/`), and VM execution (`scripts/builders/`):

```
configs/
  rom.json            Android 16/17 ROM manifests, versions, devices
  port_rom.json       A16 Port ROM Kitchen targets & verified donor presets
  linux.json          Linux Mobile OS targets (Ubuntu Touch, Sailfish OS)
  kernel.json         Standalone AnyKernel3 kernel flavors & branches
  recovery.json       OrangeFox / TWRP recovery flavors
  vm_preset.json      Disk presets, mountpoints, and VM defaults

shared/
  config.py           Centralized JSON config loader & TARGET_CONFIGS helpers

cli/
  main.py             Thin dashboard + CLI entrypoint delegating to cli/targets/
  targets/            Per-target menus, prompts, CLI args, runner & download specs
    __init__.py       Registry (TARGET_MODULES, resolve_runner_spec, DOWNLOAD_SPECS)
    android.py        Android ROMs (A16 / A17)
    port_rom.py       A16 OEM Port Kitchen (OOS, COS, RUI, HyperOS, OneUI, ...)
    linux.py          Linux OS (Ubuntu Touch / Sailfish OS)
    kernel.py         Standalone AnyKernel3 kernel
    recovery.py       OrangeFox / TWRP recovery
  ui/
    prompts.py        Shared ANSI styling, tables, variant & upload option prompts
    ops_menu.py       Downloads, live logs, tmux attach, link viewer
    storage_menu.py   Disk & swap management UI
    setup_menu.py     VM provisioning & key/env setup UI
    vm_menu.py        Cluster VM selector & lifecycle UI
  infra/              VM/SSH, disk, download, runner, monitor, billing, link, swap

scripts/
  build.py            Thin VM build dispatcher delegating to scripts/builders/
  clean.py            Workspace cleanup
  patch.py            ROM & port-rom patch applier
  upload.py           Artifact upload orchestrator
  builders/           Per-target VM build pipelines + run_cli entrypoints
    common.py         Shared repo, sync, command, and upload helpers
    rom.py            Android ROM & ROM-kernel compiler
    recovery.py       OrangeFox / TWRP compiler
    kernel.py         Standalone AnyKernel3 compiler & zip packager
    linux.py          Halium / Hybris Linux OS compiler & zip packager
    port_rom/         A16 Port ROM Kitchen package:
      pipeline.py     Port ROM Kitchen orchestrator (`build_port_rom`, `run_cli`)
      donor.py        Preset resolvers (danielspringer, xmfirmware, pixelota, lolinet, git-lfs)
      unpack.py       payload.bin / super / sparsechunk / git dump unpacker & boot patcher
      stage.py        Extraction, debloating, prop patching, subpartition merge, e2fsdroid SELinux
      package.py      Edify (.new.dat.br + op_list) & lptools/fastbootd hybrid zip packager
  uploader/           Discovery, metadata generation, and Gofile/SF providers
```

### Adding a New Build Target in the Future
1. Add its JSON config in `configs/<target>.json` and append `<target>` to `TARGET_CONFIGS` in `shared/config.py`.
   Build catalogs must declare `default_variant`, `disk_mount`, and `disk_name` in root `_defaults`; the Python loader validates and applies them to target/version entries.
2. Add its VM pipeline + `run_cli` in `scripts/builders/<target>.py` and register its flag in `scripts/build.py` `_BUILD_RUNNERS`.
3. Add `cli/targets/<target>.py` (menus, prompts, `CLI_COMMANDS`, `DOWNLOAD_SPECS`, `runner_spec`, `run_cli`) and add it to `cli/targets/__init__.py` `TARGET_MODULES`.

Upload history is merged from `~/.gcp_upload_links.log`, the VM's
`~/.upload_links.log` and the GCP `upload-links` metadata entry, so links remain
visible even when the VM is stopped.

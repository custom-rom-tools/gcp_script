#!/usr/bin/env python3
"""
Unified Android ROM, Recovery & Kernel Build Engine (scripts/build.py)

This is the remote-side counterpart of the original per-branch shell scripts.
It keeps the exact build flows used by the ``main`` GCP menu while being fully
parameterised through ``configs/*.json``:

  ROM      : repo init -> local manifest -> clean/sync -> lunch -> m <target>
  Recovery : OrangeFox/TWRP base repo -> local manifest -> clean/sync ->
             qcom deps -> lunch fallbacks -> m recoveryimage
  Kernel   : Standalone kernel build (kernel repo + prebuilt Clang/GCC +
             libufdt/mkdtboimg + AnyKernel3) -> flashable AnyKernel3 .zip

Typical invocation (from the remote tmux runner):

  python3 scripts/build.py --rom evolution --ver 16 --dev all --variant userdebug
  python3 scripts/build.py --recovery ofrp --dev sm7125 --variant eng
  python3 scripts/build.py --kernel atoll --ver 16 --dev sm7125
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if SCRIPT_DIR.name == "tmp" or SCRIPT_DIR.parent == Path("/") or str(SCRIPT_DIR).startswith("/private/tmp"):
    gcp_farm = Path.home() / ".gcp_farm"
    if (gcp_farm / "configs").is_dir():
        REPO_ROOT = gcp_farm
        SCRIPT_DIR = gcp_farm / "scripts"
    else:
        REPO_ROOT = Path("/tmp")
else:
    REPO_ROOT = SCRIPT_DIR.parent

CONFIGS_DIR = REPO_ROOT / "configs"

DEVICE_ORDER = ["RMX2170", "RMX2061", "RMX3081"]
QCOM_COMMON_REPO = "https://github.com/TeamWin/android_device_qcom_common.git"
QCOM_TWRP_COMMON_REPO = "https://github.com/TeamWin/android_device_qcom_twrp-common.git"
QCOM_BRANCH = "android-12.1"


class UploadQueue:
    """Run artifact uploads in the background, serialized to protect link metadata."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="artifact-upload")
        self._jobs: list[tuple[str, Future[bool]]] = []

    def submit(self, device: str, *args, **kwargs) -> None:
        print(f">>> Upload for {device} started in background; continuing with the next device.", flush=True)
        self._jobs.append((device, self._executor.submit(upload_artifacts, *args, **kwargs)))

    def finish(self) -> list[str]:
        failures = []
        for device, future in self._jobs:
            try:
                if not future.result():
                    failures.append(f"{device} (upload failed)")
            except Exception as exc:
                failures.append(f"{device} (upload failed: {exc})")
        self._jobs.clear()
        return failures

    def close(self) -> None:
        self._executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Configuration / environment helpers
# ---------------------------------------------------------------------------

def load_env() -> None:
    """Load persistent variables from ``~/.build_env`` or a local ``.env``."""
    candidates = [
        Path.home() / ".build_env",
        REPO_ROOT / ".env",
        Path.cwd() / ".env",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
        except OSError:
            pass


def load_json_config(filename: str) -> dict:
    candidates = [
        CONFIGS_DIR / filename,
        Path.home() / ".gcp_farm" / "configs" / filename,
        Path("/tmp/configs") / filename,
        SCRIPT_DIR.parent / "configs" / filename,
        Path("/configs") / filename,
    ]
    for path in candidates:
        if path.is_file():
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
    raise FileNotFoundError(f"Configuration file not found: {filename} (searched: {[str(c) for c in candidates]})")


def env_truthy(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def resolve_entry(data: dict, key: str, kind: str) -> str:
    """Resolve an alias to its canonical configuration key."""
    key_lower = (key or "").lower()
    for canonical, cfg in data.items():
        aliases = [str(a).lower() for a in cfg.get("aliases", [])]
        if key_lower == canonical.lower() or key_lower in aliases:
            return canonical
    raise KeyError(
        f"Unknown {kind} '{key}'. Available: {', '.join(data.keys())}"
    )


def resolve_device(devices: dict, device: str) -> str:
    """Resolve a device code case-insensitively (config keys are upper-case)."""
    wanted = (device or "").strip()
    for code in devices:
        if code.lower() == wanted.lower():
            return code
    raise KeyError(
        f"Unknown device '{device}'. Available: {', '.join(devices.keys())}"
    )


def ordered_devices(devices: dict) -> list[str]:
    """Return ``all`` targets in the exact order used by the old shell scripts."""
    known = [code for code in DEVICE_ORDER if code in devices]
    return known or list(devices.keys())


# ---------------------------------------------------------------------------
# Console & process helpers
# ---------------------------------------------------------------------------

def banner(title: str, char: str = "=") -> None:
    line = char * 60
    print(f"\n{line}\n {title}\n{line}", flush=True)


def step(number: int, total: int, title: str) -> None:
    print(f"\n[{number}/{total}] {title}", flush=True)


def run_command(
    command: str,
    cwd: Path | str | None = None,
    *,
    label: str | None = None,
    check: bool = True,
    pty: bool = False,
    env: dict | None = None,
) -> int:
    """Run a shell command, streaming output in real time."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    if label:
        print(f"\n>>> {label}", flush=True)
    elif len(command) <= 240:
        print(f"\n>>> [EXEC] {command}", flush=True)

    # ``script`` gives repo/ninja a real PTY so progress bars render.  When
    # build.py already runs under one (the tmux runner), run directly to avoid
    # nesting typescript wrappers.
    if pty and not os.isatty(2) and shutil.which("script"):
        argv = ["script", "-qefc", command, "/dev/null"]
        result = subprocess.run(argv, cwd=cwd, env=merged_env)
    else:
        result = subprocess.run(
            command, shell=True, cwd=cwd, env=merged_env, executable="/bin/bash"
        )

    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, command)
    return result.returncode


def invoke_helper(script_name: str, args: list[str], cwd: Path) -> int:
    candidates = [
        SCRIPT_DIR / script_name,
        Path.home() / ".gcp_farm" / "scripts" / script_name,
        Path.home() / script_name,
        Path("/tmp/scripts") / script_name,
        Path("/tmp") / script_name,
    ]
    script = next((c for c in candidates if c.is_file()), None)
    if not script:
        print(f">>> [WARN] Helper {script_name} not found; skipping.", flush=True)
        return 0
    command = " ".join(
        ["python3", shlex.quote(str(script))]
        + [shlex.quote(str(a)) for a in args]
    )
    return run_command(command, cwd=cwd, check=False)


def shell_join(parts: list[str]) -> str:
    return " && ".join(parts)


# ---------------------------------------------------------------------------
# Shared source preparation
# ---------------------------------------------------------------------------

def clean_sources(work_dir: Path) -> None:
    invoke_helper("clean.py", [], work_dir)


def sync_sources(work_dir: Path) -> None:
    """Run ``repo sync`` with adaptive parallelism and backoff on rate limits."""
    # Retry strategy for Google Source rate limiting (HTTP 429):
    # - Start with the host's full CPU count so an unrestricted sync is as fast
    #   as possible (for example, a 32-core host starts with repo sync -j32).
    # - If repo sync fails, wait, clean stale repo locks, and retry with half
    #   the previous job count: 32 -> 16 -> 8 -> 4 -> 2 -> 1.
    # - Keep halving until -j1 has been attempted. The return code does not
    #   identify the failure reason, so any failed sync currently uses this
    #   fallback; 429 errors are the expected case, but network errors do too.
    # - Backoff waits grow between retries to give Google's rate-limit bucket
    #   time to refill. Extra retries use the longest configured wait.
    initial_jobs = max(1, os.cpu_count() or 1)
    retry_jobs = [initial_jobs]
    while retry_jobs[-1] > 1:
        retry_jobs.append(max(1, retry_jobs[-1] // 2))
    retry_delays = [45, 60, 90, 120]

    for attempt, jobs in enumerate(retry_jobs, start=1):
        sync_cmd = (
            f"repo sync -c -j{jobs} --force-sync --no-clone-bundle --no-tags --retry-fetches=3"
        )
        print(f"\n>>> [SYNC] Running repo sync with -j{jobs} (attempt {attempt}/{len(retry_jobs)})...", flush=True)
        rc = run_command(sync_cmd, cwd=work_dir, check=False, pty=True)
        if rc == 0:
            print(f">>> [SYNC] Repository synchronization completed successfully.", flush=True)
            return

        if attempt < len(retry_jobs):
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            next_jobs = retry_jobs[attempt]
            print(
                f"\n>>> [WARN] repo sync failed (attempt {attempt}/{len(retry_jobs)}, possible HTTP 429 rate limit).\n"
                f">>> Adaptive backoff: Cleaning locks, waiting {delay}s, and lowering concurrency to -j{next_jobs}...",
                flush=True,
            )
            time.sleep(delay)
            clean_sources(work_dir)

    raise RuntimeError(f"repo sync failed after {len(retry_jobs)} attempts.")


def clone_local_manifest(work_dir: Path, url: str, branch: str) -> None:
    manifest_dir = work_dir / ".repo" / "local_manifests"
    if manifest_dir.exists():
        shutil.rmtree(manifest_dir, ignore_errors=True)
    run_command(
        f"git clone --progress -b {shlex.quote(branch)} {shlex.quote(url)} "
        ".repo/local_manifests",
        cwd=work_dir,
        label=f">>> Cloning local manifest {url} [{branch}]",
    )


def repo_init(work_dir: Path, url: str, branch: str, *, git_lfs: bool = False) -> None:
    lfs = " --git-lfs" if git_lfs else ""
    run_command(
        f"repo init -q -u {shlex.quote(url)} -b {shlex.quote(branch)}{lfs}",
        cwd=work_dir,
        label=f">>> Initializing repo {url} [{branch}]",
    )


def upload_artifacts(
    work_dir: Path,
    remote_subdir: str,
    device: str,
    build_type: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    artifact_path: Path | None = None,
) -> bool:
    candidates = [
        SCRIPT_DIR / "upload.py",
        Path.home() / ".gcp_farm" / "scripts" / "upload.py",
        Path.home() / "upload.py",
        Path("/tmp/scripts") / "upload.py",
        Path("/tmp/upload.py"),
    ]
    uploader = next((c for c in candidates if c.is_file()), None)
    if not uploader:
        print(">>> [WARN] upload.py is missing; artifacts were not uploaded.", flush=True)
        return False

    target_arg = str(artifact_path) if artifact_path else device
    uploader_cmd = [
        "python3",
        shlex.quote(str(uploader)),
        shlex.quote(remote_subdir),
        shlex.quote(target_arg),
        shlex.quote(build_type),
    ]
    if sf_upload:
        uploader_cmd.append("--sf")
    else:
        uploader_cmd.append("--no-sf")
    if gofile_upload:
        uploader_cmd.append("--gofile")
    else:
        uploader_cmd.append("--no-gofile")

    env = {
        "SF_UPLOAD": "true" if sf_upload else "false",
        "SKIP_GOFILE": "false" if gofile_upload else "true",
    }
    print(f"\n>>> Uploading artifacts to {remote_subdir}...", flush=True)
    rc = run_command(
        " ".join(uploader_cmd),
        cwd=work_dir,
        check=False,
        env=env,
    )
    if rc != 0:
        print(f">>> [ERROR] Upload failed for {device} ({remote_subdir}).", flush=True)
    return rc == 0


# ---------------------------------------------------------------------------
# ROM builds (single device and batch)
# ---------------------------------------------------------------------------

def rom_lunch_targets(ver_cfg: dict, device: str, variant: str) -> list[str]:
    prefix = ver_cfg.get("lunch_prefix", "lineage")
    suffix = ver_cfg.get("lunch_suffix", "")
    if suffix:
        primary = f"{prefix}_{device}-{suffix}-{variant}"
    else:
        primary = f"{prefix}_{device}-{variant}"

    targets = [primary]
    if ver_cfg.get("fallback_lunch_without_suffix"):
        fallback = f"{prefix}_{device}-{variant}"
        if fallback not in targets:
            targets.append(fallback)
    return targets


def has_installed_outputs(work_dir: Path, device: str) -> bool:
    """Return whether this device has installed artifacts that installclean removes."""
    product_out = work_dir / "out" / "target" / "product" / device
    installed_dirs = ("system", "system_ext", "product", "vendor", "odm", "root", "recovery")
    if any((product_out / name).exists() for name in installed_dirs):
        return True
    return any(product_out.glob("*.img")) or any(product_out.glob("*.zip"))


def build_identity_path(work_dir: Path, device: str) -> Path:
    return work_dir / "out" / ".build-identities" / f"{device}.json"


def read_build_identity(work_dir: Path, device: str) -> dict | None:
    identity_file = build_identity_path(work_dir, device)
    try:
        identity = json.loads(identity_file.read_text(encoding="utf-8"))
        return identity if isinstance(identity, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_build_identity(work_dir: Path, device: str, identity: dict) -> None:
    identity_file = build_identity_path(work_dir, device)
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text(
        json.dumps(identity, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def compile_rom(
    work_dir: Path,
    lunch_targets: list[str],
    build_target: str,
    *,
    installclean: bool = False,
) -> None:
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    commands = [
        "set -o pipefail",
        "source build/envsetup.sh",
        "export USE_CCACHE=1",
        'export CCACHE_DIR="$HOME/.ccache"',
        'export CCACHE_EXEC="$(which ccache)"',
        'export CCACHE_MAXSIZE="15G"',
        'readonly CCACHE_MAXSIZE="15G" 2>/dev/null || true',
        'ccache -M 15G >/dev/null 2>&1 || true',
        'ccache -o max_size=15G >/dev/null 2>&1 || true',
        "export SOONG_INCREMENTAL_ANALYSIS=true",
        f"{{ {lunch_chain}; }}",
    ]
    if installclean:
        commands.append("m installclean")
    targets = " ".join(shlex.quote(t) for t in build_target.split())
    commands.append(f"m -j{nproc} {targets}")

    label = f">>> Compiling {build_target} ({lunch_targets[0]})"
    run_command(shell_join(commands), cwd=work_dir, label=label, pty=True)


def build_rom_device(
    work_dir: Path,
    ver_cfg: dict,
    device: str,
    dev_info: dict,
    variant: str,
    *,
    build_target: str | None = None,
    upload_type: str = "rom",
    upload_subdir: str | None = None,
    sf_upload: bool,
    gofile_upload: bool,
    batch: bool = False,
    label_prefix: str = "ROM",
    initialize_repo: bool = True,
    upload_queue: UploadQueue | None = None,
) -> None:
    """Build one ROM/kernel target using the standard Evolution X pipeline."""
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    rom_label = label_prefix
    target = build_target or ver_cfg["build_target"]
    remote_subdir = upload_subdir or f"{device}/{ver_cfg['upload_subdir_suffix']}"

    banner(
        f"Building {rom_label} for {device} ({variant})\n"
        f" Workspace : {work_dir}\n"
        f" Manifest  : {ver_cfg['rom_manifest_url']} "
        f"[{ver_cfg['rom_manifest_branch']}]\n"
        f" Device    : {dev_info['manifest_url']} "
        f"[{dev_info['manifest_branch']}]\n"
        f" Target    : {target}"
    )

    if batch:
        # Prevent module collisions when switching device trees in one tree.
        for pattern in ("device/realme/RMX*", "vendor/realme/RMX*"):
            for path in work_dir.glob(pattern):
                shutil.rmtree(path, ignore_errors=True)

    if initialize_repo:
        repo_init(
            work_dir,
            ver_cfg["rom_manifest_url"],
            ver_cfg["rom_manifest_branch"],
            git_lfs=True,
        )
    clone_local_manifest(
        work_dir, dev_info["manifest_url"], dev_info["manifest_branch"]
    )

    clean_sources(work_dir)
    sync_sources(work_dir)
    patch_target = str(ver_cfg.get("patch_target") or "")
    if not patch_target:
        subdir = ver_cfg.get("upload_subdir_suffix") or ver_cfg.get("upload_subdir", "")
        match = re.search(r"(?:/|^)(16|17)$", subdir)
        patch_target = match.group(1) if match else ""
    invoke_helper(
        "patch.py",
        ["--target", patch_target, "--rom", rom_label, "--dev", device],
        work_dir,
    )

    lunch_targets = rom_lunch_targets(ver_cfg, device, variant)
    build_identity = {
        "rom_manifest_url": ver_cfg["rom_manifest_url"],
        "rom_manifest_branch": ver_cfg["rom_manifest_branch"],
        "device_manifest_url": dev_info["manifest_url"],
        "device_manifest_branch": dev_info["manifest_branch"],
        "lunch_targets": lunch_targets,
        "variant": variant,
        "build_target": target,
    }
    previous_identity = read_build_identity(work_dir, device)
    run_installclean = (
        batch
        and previous_identity is not None
        and previous_identity != build_identity
        and has_installed_outputs(work_dir, device)
    )
    if batch:
        if run_installclean:
            print(
                f">>> Build configuration changed for {device}; running m installclean on stale installed outputs.",
                flush=True,
            )
        elif previous_identity == build_identity:
            print(
                f">>> Build configuration matches the previous {device} build; skipping m installclean.",
                flush=True,
            )
        else:
            print(f">>> No known stale installed outputs for {device}; skipping m installclean.", flush=True)
    compile_rom(
        work_dir, lunch_targets, target, installclean=run_installclean
    )
    save_build_identity(work_dir, device, build_identity)

    if upload_queue is not None:
        upload_queue.submit(
            device,
            work_dir,
            remote_subdir,
            device,
            upload_type,
            sf_upload=sf_upload,
            gofile_upload=gofile_upload,
        )
    elif not upload_artifacts(
        work_dir, remote_subdir, device, upload_type,
        sf_upload=sf_upload, gofile_upload=gofile_upload,
    ):
        raise RuntimeError(f"Upload failed for {device}")


# ---------------------------------------------------------------------------
# Standalone Kernel + AnyKernel3 build
# ---------------------------------------------------------------------------

def _sync_git_repo(
    repo_dir: Path,
    url: str,
    branch: str,
    *,
    label: str,
    depth: int = 1,
    clean_tree: bool = False,
) -> None:
    """Clone or shallow-update a git repository onto ``repo_dir``."""
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    need_clone = not (repo_dir / ".git").is_dir()

    if not need_clone:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=False,
        )
        current_url = (res.stdout or "").strip().rstrip("/")
        if current_url.rstrip(".git") != url.rstrip("/").rstrip(".git"):
            print(f">>> [GIT] Origin changed for {repo_dir.name}; re-cloning...", flush=True)
            shutil.rmtree(repo_dir, ignore_errors=True)
            need_clone = True

    if need_clone:
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        run_command(
            f"git clone --progress --depth={depth} -b {shlex.quote(branch)} "
            f"{shlex.quote(url)} {shlex.quote(str(repo_dir))}",
            label=label,
        )
        return

    cmds = [
        f"git -C {shlex.quote(str(repo_dir))} fetch --depth={depth} origin {shlex.quote(branch)}",
        f"git -C {shlex.quote(str(repo_dir))} checkout -B {shlex.quote(branch)} FETCH_HEAD",
    ]
    if clean_tree:
        cmds.append(f"git -C {shlex.quote(str(repo_dir))} reset --hard FETCH_HEAD")
        cmds.append(f"git -C {shlex.quote(str(repo_dir))} clean -fdx")
    run_command(shell_join(cmds), label=label)


def _ensure_kernel_host_tools() -> None:
    """Install lightweight host tools required for standalone kernel compilation."""
    required_pkgs = ["bc", "bison", "flex", "libssl-dev", "libelf-dev", "ccache", "zip", "device-tree-compiler"]
    res = subprocess.run(
        ["dpkg-query", "-W", "-f=${Package}\n", *required_pkgs],
        capture_output=True, text=True, check=False,
    )
    if res.returncode == 0:
        return
    print(">>> [SETUP] Installing missing kernel host build dependencies...", flush=True)
    run_command(
        f"sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq {' '.join(required_pkgs)}",
        label=">>> Installing kernel build packages",
    )


def _write_anykernel_script(
    stage_dir: Path,
    *,
    flavor_name: str,
    version: str,
    short_sha: str,
) -> None:
    """Write a unified AnyKernel3 installer script for SM7125 (RMX2061/RMX2170/RMX3081)."""
    script = f"""### AnyKernel3 Ramdisk Mod Script
## Realme Atoll Unified Kernel (RMX2061 / RMX2170 / RMX3081)
## Based on osm0sis @ xda-developers

### AnyKernel setup
properties() {{ '
kernel.string={flavor_name} (Android {version}) - {short_sha}
do.devicecheck=1
do.modules=0
do.systemless=1
do.cleanup=1
do.cleanuponabort=0
device.name1=RMX2061
device.name2=RMX2170
device.name3=RMX3081
device.name4=atoll
device.name5=reatoll
device.name6=realme6pro
device.name7=realme7pro
device.name8=realme8pro
device.name9=rmx2061
device.name10=rmx2170
device.name11=rmx3081
supported.versions=12-17
supported.patchlevels=
supported.vendorpatchlevels=
'; }}

### AnyKernel install
BLOCK=/dev/block/bootdevice/by-name/boot;
IS_SLOT_DEVICE=0;
RAMDISK_COMPRESSION=auto;
PATCH_VBMETA_FLAG=auto;

. tools/ak3-core.sh;

split_boot;
flash_boot;
flash_dtbo;
"""
    ak_sh = stage_dir / "anykernel.sh"
    ak_sh.write_text(script, encoding="utf-8")
    ak_sh.chmod(0o755)


def resolve_kernel_flavors(ver_cfg: dict, kern_cfg: dict, raw_flavor: str | None) -> list[tuple[str, dict]]:
    """Resolve a kernel flavor selector (``ksu``, ``sukisu``, ``stock``, ``custom``, ``all``) into ordered entries."""
    flavors_cfg = ver_cfg.get("flavors") or {}
    if not flavors_cfg:
        return [(
            "stock",
            {
                "name": kern_cfg.get("name", "Realme Atoll Kernel"),
                "kernel_branch": ver_cfg["kernel_branch"],
                "zip_prefix": "Atoll-Kernel",
            },
        )]

    alias_map = {
        "kernelsu": "ksu",
        "kernelsu-next": "ksu",
        "ksu-next": "ksu",
        "atoll-ksu": "ksu",
        "sukisu-ultra": "sukisu",
        "atoll-sukisu": "sukisu",
        "nonksu": "stock",
        "non-ksu": "stock",
        "vanilla": "stock",
        "aosp": "stock",
    }
    wanted = (raw_flavor or kern_cfg.get("default_flavor") or "custom").strip().lower()
    if wanted == "all":
        keys = list(flavors_cfg.keys())
    elif wanted in ("custom", "both"):
        keys = [k for k in ("ksu", "sukisu") if k in flavors_cfg] or list(flavors_cfg.keys())
    else:
        keys = []
        for tok in [t.strip() for t in wanted.replace(" ", ",").split(",") if t.strip()]:
            canon = alias_map.get(tok, tok)
            if canon not in flavors_cfg:
                raise KeyError(
                    f"Unknown kernel flavor '{tok}'. Available: {', '.join(flavors_cfg)}, custom, all"
                )
            if canon not in keys:
                keys.append(canon)
    return [(k, flavors_cfg[k]) for k in keys]


def build_standalone_kernel(
    work_dir: Path,
    kern_cfg: dict,
    ver_cfg: dict,
    version: str,
    device: str,
    *,
    flavor_key: str = "stock",
    flavor_cfg: dict | None = None,
    sf_upload: bool,
    gofile_upload: bool,
) -> Path:
    """Compile the SM7125 kernel standalone and package a flashable AnyKernel3 .zip."""
    work_dir.mkdir(parents=True, exist_ok=True)
    toolchains_dir = work_dir / "toolchains"
    clang_dir = toolchains_dir / "clang"
    gcc_dir = toolchains_dir / "gcc"
    libufdt_dir = toolchains_dir / "libufdt"
    ak3_dir = toolchains_dir / "AnyKernel3"
    src_dir = work_dir / "src"
    kout_dir = work_dir / "out" / "kbuild"
    zips_dir = work_dir / "out" / "kernel"
    stage_dir = work_dir / "out" / "ak3_stage"

    kernel_url = kern_cfg["kernel_repo_url"]
    f_cfg = flavor_cfg or {}
    kernel_branch = f_cfg.get("kernel_branch") or ver_cfg["kernel_branch"]
    flavor_name = f_cfg.get("name") or kern_cfg["name"]
    zip_prefix = f_cfg.get("zip_prefix") or "Atoll-Kernel"
    defconfig = kern_cfg.get("defconfig", "atoll_defconfig")
    page_size = int(kern_cfg.get("page_size", 4096))

    banner(
        f"Building {flavor_name} (Android {version}) - Standalone AnyKernel3\n"
        f" Flavor    : {flavor_key}\n"
        f" Target    : {device}\n"
        f" Kernel    : {kernel_url} [{kernel_branch}]\n"
        f" Defconfig : {defconfig}\n"
        f" Workspace : {work_dir}"
    )

    _ensure_kernel_host_tools()

    # Sync toolchains & templates (cached on /mnt/kernel/atoll/toolchains)
    _sync_git_repo(
        clang_dir, kern_cfg["clang_url"], kern_cfg["clang_branch"],
        label=f">>> Syncing Clang toolchain [{kern_cfg['clang_branch']}]",
    )
    _sync_git_repo(
        gcc_dir, kern_cfg["gcc_url"], kern_cfg["gcc_branch"],
        label=f">>> Syncing GCC aarch64 toolchain [{kern_cfg['gcc_branch']}]",
    )
    _sync_git_repo(
        libufdt_dir, kern_cfg["libufdt_url"], kern_cfg["libufdt_branch"],
        label=f">>> Syncing libufdt (mkdtboimg) [{kern_cfg['libufdt_branch']}]",
    )
    _sync_git_repo(
        ak3_dir, kern_cfg["anykernel_url"], kern_cfg["anykernel_branch"],
        label=f">>> Syncing AnyKernel3 template [{kern_cfg['anykernel_branch']}]",
        clean_tree=True,
    )
    _sync_git_repo(
        src_dir, kernel_url, kernel_branch,
        label=f">>> Syncing kernel source [{kernel_branch}]",
        clean_tree=True,
    )

    invoke_helper(
        "patch.py",
        ["--target", "kernel", "--rom", "atoll", "--dev", device],
        src_dir,
    )

    sha_res = subprocess.run(
        ["git", "-C", str(src_dir), "rev-parse", "--short=7", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    short_sha = (sha_res.stdout or "").strip() or "unknown"

    # Fresh kernel out directory to prevent stale A16/A17 configs across runs
    shutil.rmtree(kout_dir, ignore_errors=True)
    kout_dir.mkdir(parents=True, exist_ok=True)
    zips_dir.mkdir(parents=True, exist_ok=True)

    nproc = os.cpu_count() or 16
    cc_cmd = "ccache clang" if shutil.which("ccache") else "clang"
    build_path = f"{clang_dir / 'bin'}:{gcc_dir / 'bin'}:{os.environ.get('PATH', '')}"
    build_env = {
        "PATH": build_path,
        "ARCH": "arm64",
        "SUBARCH": "arm64",
        "CLANG_TRIPLE": "aarch64-linux-gnu-",
        "CROSS_COMPILE": "aarch64-linux-gnu-",
        "USE_CCACHE": "1",
        "CCACHE_DIR": str(Path.home() / ".ccache"),
    }

    make_common = (
        f"O={shlex.quote(str(kout_dir))} ARCH=arm64 LLVM=1 LLVM_IAS=1"
    )
    setup_ccache = (
        'ccache -M 15G >/dev/null 2>&1 || true; '
        'clang --version | head -n 1'
    )
    run_command(
        f"{setup_ccache} && make {make_common} {shlex.quote(defconfig)}",
        cwd=src_dir,
        env=build_env,
        label=f">>> Configuring {defconfig}",
    )

    compile_cmd = (
        f"make -j{nproc} {make_common} "
        f"CC={shlex.quote(cc_cmd)} "
        "LD=ld.lld AR=llvm-ar NM=llvm-nm "
        "OBJCOPY=llvm-objcopy OBJDUMP=llvm-objdump STRIP=llvm-strip "
        "CLANG_TRIPLE=aarch64-linux-gnu- CROSS_COMPILE=aarch64-linux-gnu-"
    )
    run_command(
        compile_cmd,
        cwd=src_dir,
        env=build_env,
        label=f">>> Compiling kernel ({kernel_branch}, -j{nproc})",
        pty=True,
    )

    boot_out = kout_dir / "arch" / "arm64" / "boot"
    image_gz = boot_out / "Image.gz"
    image_gz_dtb = boot_out / "Image.gz-dtb"
    if not image_gz.is_file() and not image_gz_dtb.is_file():
        raise FileNotFoundError(f"Kernel compile produced neither {image_gz} nor {image_gz_dtb}")

    # Stage AnyKernel3 package
    shutil.rmtree(stage_dir, ignore_errors=True)
    shutil.copytree(
        ak3_dir, stage_dir,
        ignore=shutil.ignore_patterns(".git", ".github", "*.zip", "README.md", "zImage*"),
    )

    dts_out = boot_out / "dts"
    dtb_files = sorted(dts_out.rglob("*.dtb")) if dts_out.is_dir() else []
    dtbo_files = sorted(dts_out.rglob("*.dtbo")) if dts_out.is_dir() else []

    if image_gz.is_file() and dtb_files:
        shutil.copy2(image_gz, stage_dir / "Image.gz")
        with (stage_dir / "dtb").open("wb") as dtb_out:
            for dtb in dtb_files:
                dtb_out.write(dtb.read_bytes())
        print(f">>> [PACKAGE] Packed Image.gz + {len(dtb_files)} DTB(s) into AnyKernel3.", flush=True)
    else:
        src_img = image_gz_dtb if image_gz_dtb.is_file() else image_gz
        shutil.copy2(src_img, stage_dir / src_img.name)
        print(f">>> [PACKAGE] Packed {src_img.name} into AnyKernel3.", flush=True)

    mkdtboimg = libufdt_dir / "utils" / "src" / "mkdtboimg.py"
    if dtbo_files and mkdtboimg.is_file():
        dtbo_img = stage_dir / "dtbo.img"
        dtbo_args = " ".join(shlex.quote(str(p)) for p in dtbo_files)
        run_command(
            f"python3 {shlex.quote(str(mkdtboimg))} create {shlex.quote(str(dtbo_img))} "
            f"--page_size={page_size} {dtbo_args}",
            label=f">>> Building dtbo.img from {len(dtbo_files)} DTBO(s)",
        )

    _write_anykernel_script(
        stage_dir,
        flavor_name=flavor_name,
        version=version,
        short_sha=short_sha,
    )

    stamp = time.strftime("%Y%m%d-%H%M")
    dev_tag = device.lower() if device.lower() == "sm7125" else device.upper()
    zip_name = f"{zip_prefix}-A{version}-{dev_tag}-{stamp}-{short_sha}.zip"
    zip_path = zips_dir / zip_name
    zip_path.unlink(missing_ok=True)

    run_command(
        f"zip -r9 {shlex.quote(str(zip_path))} . -x '*.git*'",
        cwd=stage_dir,
        label=f">>> Creating AnyKernel3 zip ({zip_name})",
    )
    if not zip_path.is_file() or zip_path.stat().st_size == 0:
        raise RuntimeError(f"Failed to create AnyKernel3 zip: {zip_path}")

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f">>> [READY] Flashable AnyKernel3 zip: {zip_path} ({size_mb:.2f} MB)", flush=True)

    remote_subdir = f"{device.upper()}/{ver_cfg['upload_subdir']}"
    if not upload_artifacts(
        work_dir,
        remote_subdir,
        device,
        "kernel",
        sf_upload=sf_upload,
        gofile_upload=gofile_upload,
        artifact_path=zip_path,
    ):
        raise RuntimeError(f"Upload failed for {zip_name}")

    return zip_path


def build_rom_batch(
    work_dir: Path,
    rom_cfg: dict,
    ver_cfg: dict,
    devices: list[str],
    variant: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    build_target: str | None = None,
    upload_type: str = "rom",
    upload_subdir_override: str = "",
) -> tuple[list[str], list[str]]:
    """Build several devices in one workspace, mirroring ``*_all.sh``."""
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    banner(
        f"Starting {rom_cfg['name']} Batch Build ({variant})\n"
        f" Devices   : {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f" Manifest  : {ver_cfg['rom_manifest_url']} "
        f"[{ver_cfg['rom_manifest_branch']}]"
    )

    repo_init(
        work_dir,
        ver_cfg["rom_manifest_url"],
        ver_cfg["rom_manifest_branch"],
        git_lfs=True,
    )

    successes: list[str] = []
    failures: list[str] = []
    total = len(devices)
    uploads = UploadQueue()

    for index, device in enumerate(devices, start=1):
        dev_info = ver_cfg["devices"][device]
        subdir_suffix = upload_subdir_override or ver_cfg["upload_subdir_suffix"]
        try:
            build_rom_device(
                work_dir,
                ver_cfg,
                device,
                dev_info,
                variant,
                build_target=build_target,
                upload_type=upload_type,
                upload_subdir=f"{device}/{subdir_suffix}",
                sf_upload=sf_upload,
                gofile_upload=gofile_upload,
                batch=True,
                label_prefix=rom_cfg["name"],
                initialize_repo=False,
                upload_queue=uploads,
            )
            successes.append(device)
            print(f"\n>>> [SUCCESS] {device} build succeeded!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {device}: {exc}", flush=True)
        print(f"\n>>> Device {index}/{total} finished.", flush=True)
        if failures:
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    failures.extend(uploads.finish())
    uploads.close()

    return successes, failures


# ---------------------------------------------------------------------------
# Recovery builds
# ---------------------------------------------------------------------------

def recovery_lunch_targets(
    rec_cfg: dict, flavor: str, device: str, variant: str
) -> list[str]:
    if flavor == "ofrp":
        release = rec_cfg.get("ofrp_release", "bp2a")
        return [
            f"twrp_{device}-{release}-{variant}",
            f"twrp_{device}-trunk_staging-{variant}",
            f"twrp_{device}-{variant}",
        ]
    pattern = rec_cfg.get("lunch_pattern", "twrp_{device}-{variant}")
    return [pattern.format(device=device, variant=variant)]


def ensure_qcom_dependencies(work_dir: Path) -> None:
    common = work_dir / "device" / "qcom" / "common"
    twrp_common = work_dir / "device" / "qcom" / "twrp-common"
    if not common.is_dir():
        common.parent.mkdir(parents=True, exist_ok=True)
        run_command(
            f"git clone --depth=1 {QCOM_COMMON_REPO} -b {QCOM_BRANCH} "
            "device/qcom/common",
            cwd=work_dir,
            label=">>> Cloning device/qcom/common",
        )
    if not twrp_common.is_dir():
        twrp_common.parent.mkdir(parents=True, exist_ok=True)
        run_command(
            f"git clone --depth=1 {QCOM_TWRP_COMMON_REPO} -b {QCOM_BRANCH} "
            "device/qcom/twrp-common",
            cwd=work_dir,
            label=">>> Cloning device/qcom/twrp-common",
        )


def ensure_boardconfig_stub(work_dir: Path, device: str) -> None:
    if device.lower() == "sm7125":
        return
    shared = work_dir / "device" / "realme" / "sm7125" / "BoardConfig.mk"
    target = work_dir / "device" / "realme" / device / "BoardConfig.mk"
    if shared.is_file() and not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "DEVICE_PATH := device/realme/sm7125\n"
            "include device/realme/sm7125/BoardConfig.mk\n",
            encoding="utf-8",
        )
        print(f">>> Created BoardConfig stub for {device}", flush=True)


def detect_twrp_version(work_dir: Path, out_dir: Path) -> str:
    for rel in ("bootable/recovery/variables.h", "bootable/recovery-twrp/variables.h"):
        path = work_dir / rel
        if not path.is_file():
            continue
        try:
            for line in path.read_text(errors="ignore").splitlines():
                if "TW_MAIN_VERSION_STR" in line and "#define" in line:
                    match = re.search(r'"([^"]+)"', line)
                    if match:
                        version = re.search(
                            r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", match.group(1)
                        )
                        if version:
                            return version.group(0)
        except OSError:
            pass

    for prop in (
        out_dir / "recovery" / "root" / "prop.default",
        out_dir / "recovery" / "root" / "default.prop",
    ):
        if not prop.is_file():
            continue
        try:
            for line in prop.read_text(errors="ignore").splitlines():
                if line.startswith("ro.twrp.version="):
                    version = re.search(
                        r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", line.split("=", 1)[1]
                    )
                    if version:
                        return version.group(0)
        except OSError:
            pass

    return "3.7.1"


def recovery_outputs(out_dir: Path, flavor: str) -> list[Path]:
    if not out_dir.is_dir():
        return []
    branded = "OrangeFox*" if flavor == "ofrp" else "TWRP*"
    found = [
        path
        for path in list(out_dir.glob(branded))
        if path.is_file() and path.stat().st_size > 0
    ]
    plain = out_dir / "recovery.img"
    if plain.is_file() and plain.stat().st_size > 0:
        found.append(plain)
    return found


def rename_recovery_artifacts(work_dir: Path, out_dir: Path, flavor: str, device: str) -> None:
    stamp = time.strftime("%Y%m%d")
    branded = "OrangeFox*" if flavor == "ofrp" else "TWRP*"
    existing = list(out_dir.glob(branded))

    if flavor == "ofrp":
        base_name = f"OrangeFox-R12.0-{stamp}-Unofficial-{device}"
    else:
        version = detect_twrp_version(work_dir, out_dir)
        base_name = f"TWRP-{version}_{stamp}-Unofficial-{device}"

    for suffix, plain_name in ((".img", "recovery.img"), (".zip", "recovery.zip")):
        plain = out_dir / plain_name
        if not plain.is_file() or plain.stat().st_size <= 0:
            continue
        if any(p.name.endswith(suffix) for p in existing):
            continue
        new_path = out_dir / f"{base_name}{suffix}"
        print(f">>> Renaming {plain.name} -> {new_path.name}", flush=True)
        try:
            if new_path.exists():
                new_path.unlink()
            plain.rename(new_path)
        except OSError as exc:
            print(f">>> [WARN] Could not rename {plain.name}: {exc}", flush=True)


def compile_recovery(
    work_dir: Path,
    flavor: str,
    device: str,
    variant: str,
    build_target: str,
    lunch_targets: list[str],
) -> None:
    nproc = os.cpu_count() or 16
    lunch_chain = " || ".join(f"lunch {shlex.quote(t)}" for t in lunch_targets)
    vendorsetup_candidates = [
        f"device/realme/{device}/vendorsetup.sh",
        "device/realme/sm7125/vendorsetup.sh",
    ]
    vendorsetup = ""
    for candidate in vendorsetup_candidates:
        if (work_dir / candidate).is_file():
            vendorsetup = f"source {shlex.quote(candidate)}"
            break

    env_lines = [
        "export ALLOW_MISSING_DEPENDENCIES=true",
        'export LC_ALL="C.UTF-8"',
    ]
    if flavor == "ofrp":
        env_lines.append("export FOX_USE_TWRP_RECOVERY_IMAGE_BUILDER=1")

    commands = [
        "set -o pipefail",
        *env_lines,
        "set +e; source build/envsetup.sh; set -e",
        "export USE_CCACHE=0",
        "export CCACHE_DISABLE=1",
        "unset CCACHE_EXEC CCACHE_DIR",
    ]
    if vendorsetup:
        commands.append(f"set +e; {vendorsetup}; set -e")
    commands.append(f"{{ {lunch_chain}; }}")
    targets = " ".join(shlex.quote(t) for t in build_target.split())
    commands.append(f"m -j{nproc} {targets}")

    label = f">>> Compiling {build_target} ({lunch_targets[0]})"
    run_command(shell_join(commands), cwd=work_dir, label=label, pty=True)


def build_recovery_flavor(
    rec_cfg: dict,
    flavor: str,
    devices: list[str],
    *,
    sf_upload: bool,
    gofile_upload: bool,
) -> tuple[list[str], list[str]]:
    work_dir = Path(rec_cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dir)

    rec_name = rec_cfg["name"]
    build_target = rec_cfg.get("build_target", "recoveryimage")
    variant = os.environ.get("BUILD_VARIANT", rec_cfg.get("default_variant", "eng"))

    banner(
        f"Building {rec_name} for {', '.join(devices)}\n"
        f" Workspace : {work_dir}\n"
        f" Base Repo : {rec_cfg['base_manifest_url']} "
        f"[{rec_cfg['base_manifest_branch']}]\n"
        f" Device    : {rec_cfg['device_manifest_url']} "
        f"[{rec_cfg['device_manifest_branch']}]\n"
        f" Variant   : {variant}"
    )

    # Preserve out/ for incremental builds; refresh manifests & generated stubs.
    for rel in (".repo/local_manifests", "device/realme/sm7125"):
        shutil.rmtree(work_dir / rel, ignore_errors=True)
    for path in work_dir.glob("device/realme/RMX*"):
        shutil.rmtree(path, ignore_errors=True)

    repo_init(
        work_dir,
        rec_cfg["base_manifest_url"],
        rec_cfg["base_manifest_branch"],
    )
    clone_local_manifest(
        work_dir,
        rec_cfg["device_manifest_url"],
        rec_cfg["device_manifest_branch"],
    )

    clean_sources(work_dir)
    sync_sources(work_dir)
    ensure_qcom_dependencies(work_dir)
    invoke_helper(
        "patch.py",
        ["--target", "recovery", "--flavor", flavor, "--dev", "all"],
        work_dir,
    )

    successes: list[str] = []
    failures: list[str] = []
    uploads = UploadQueue() if len(devices) > 1 else None
    for device in devices:
        try:
            ensure_boardconfig_stub(work_dir, device)
            out_dir = work_dir / "out" / "target" / "product" / device
            if out_dir.is_dir():
                for pattern in ("recovery.img", "OrangeFox*", "TWRP*"):
                    for stale in out_dir.glob(pattern):
                        if stale.is_file():
                            stale.unlink()

            lunch_targets = recovery_lunch_targets(
                rec_cfg, flavor, device, variant
            )
            compile_recovery(
                work_dir, flavor, device, variant, build_target, lunch_targets
            )

            outputs = recovery_outputs(out_dir, flavor)
            if not outputs:
                raise RuntimeError("no valid recovery image/zip was produced")

            rename_recovery_artifacts(work_dir, out_dir, flavor, device)
            remote_subdir = f"{device.upper()}/{rec_cfg['upload_subdir']}"
            if uploads is not None:
                uploads.submit(
                    device, work_dir, remote_subdir, device, "recovery",
                    sf_upload=sf_upload, gofile_upload=gofile_upload,
                )
            elif not upload_artifacts(
                work_dir, remote_subdir, device, "recovery",
                sf_upload=sf_upload, gofile_upload=gofile_upload,
            ):
                raise RuntimeError("upload failed")

            successes.append(device)
            print(f"\n>>> [SUCCESS] {rec_name} build succeeded for {device}!", flush=True)
        except Exception as exc:
            failures.append(f"{device} ({exc})")
            print(f"\n>>> [FAILED] {rec_name} for {device}: {exc}", flush=True)
            print(">>> Stopping device batch after the first failure; later devices were not started.", flush=True)
            break

    if uploads is not None:
        failures.extend(uploads.finish())
        uploads.close()

    return successes, failures


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unified Android ROM, Recovery & Kernel Build Runner"
    )
    parser.add_argument("--rom", default=None,
                        help="ROM name: evolution (evox), lineage (los), lunaris (lunar)")
    parser.add_argument("--ver", "--version", default=None, help="Android version")
    parser.add_argument("--kernel", default=None, help="Kernel name (atoll)")
    parser.add_argument("--recovery", "--flavor", default=None,
                        help="Recovery flavor: ofrp, twrp, all")
    parser.add_argument("--dev", "--device", default=None,
                        help="Target device code or all")
    parser.add_argument("--variant", "--type", default=None,
                        help="Build variant: userdebug, user, eng")
    parser.add_argument("--kernel-flavor", default=None,
                        help="Standalone kernel flavor: ksu, sukisu, stock, custom (ksu+sukisu), all")
    parser.add_argument("--kernel-only", action="store_true",
                        help="For --rom builds, compile only bootimage dtboimage from the ROM source")
    parser.add_argument("--sf", action="store_true",
                        help="Upload release to SourceForge")
    parser.add_argument("--no-sf", action="store_true",
                        help="Skip SourceForge upload")
    parser.add_argument("--gofile", action="store_true",
                        help="Upload release to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true",
                        help="Skip Gofile.io upload")
    parser.add_argument("--no-shutdown", action="store_true",
                        help="Never power off the VM at the end")
    parser.add_argument("--dry-run", "--validate", action="store_true",
                        help="Validate build configurations without compiling")
    return parser.parse_args(argv)


def upload_preferences(args: argparse.Namespace) -> tuple[bool, bool]:
    if args.sf:
        sf_upload = True
    elif args.no_sf:
        sf_upload = False
    else:
        sf_upload = env_truthy("SF_UPLOAD", False)

    if args.no_gofile:
        gofile_upload = False
    elif args.gofile:
        gofile_upload = True
    else:
        gofile_upload = not env_truthy("SKIP_GOFILE", False)
        if gofile_upload:
            gofile_upload = env_truthy("DEFAULT_GOFILE_UPLOAD", True)

    return sf_upload, gofile_upload


def get_recorded_upload_links() -> list[str]:
    candidate_paths = [
        Path.home() / ".upload_links.log",
        Path("/mnt/rom/.upload_links.log"),
        Path("/mnt/recovery/.upload_links.log"),
        Path("/mnt/kernel/.upload_links.log"),
        Path("/tmp/.upload_links.log"),
    ]
    all_lines: list[str] = []
    seen: set[str] = set()
    for path in candidate_paths:
        if path.is_file():
            try:
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    cleaned = line.strip()
                    if cleaned and cleaned not in seen:
                        seen.add(cleaned)
                        all_lines.append(cleaned)
            except Exception:
                pass
    return all_lines


def get_new_upload_links(initial_links: list[str]) -> list[str]:
    current_links = get_recorded_upload_links()
    if len(current_links) >= len(initial_links) and current_links[:len(initial_links)] == initial_links:
        raw_new = current_links[len(initial_links):]
    else:
        initial_set = set(initial_links)
        raw_new = [l for l in current_links if l not in initial_set]

    seen: set[str] = set()
    deduped: list[str] = []
    for link in raw_new:
        if link not in seen:
            seen.add(link)
            deduped.append(link)
    return deduped


def report_summary(
    successes: list[str],
    failures: list[str],
    upload_links: list[str] | None = None,
) -> int:
    banner("BUILD SUMMARY REPORT")
    if successes:
        print(" Successful Builds:")
        for item in successes:
            print(f"  [OK] {item}")
    if failures:
        print(" Failed Builds:")
        for item in failures:
            print(f"  [FAIL] {item}")

    links_to_display = list(upload_links) if upload_links else []
    if not links_to_display and successes:
        all_links = get_recorded_upload_links()
        if all_links:
            links_to_display = all_links[-len(successes):]

    if links_to_display:
        print("\n Upload Links:")
        for raw_line in links_to_display:
            cleaned = re.sub(r"^\[\d{4}-\d{2}-\d{2}[^\]]+\]\s*", "", raw_line)
            print(f"  • {cleaned}")
    banner("")
    return 1 if failures else 0


def maybe_shutdown(failures: list[str], args: argparse.Namespace) -> None:
    if failures or args.no_shutdown:
        return
    if not env_truthy("AUTO_SHUTDOWN", True):
        return
    print(
        "\nAuto-shutdown enabled: Powering down VM in 10 seconds to stop billing...",
        flush=True,
    )
    time.sleep(10)
    subprocess.run(["sudo", "poweroff"], check=False)


def dry_run_rom(
    rom_cfg: dict,
    ver_cfg: dict,
    devices: list[str],
    variant: str,
    *,
    build_target_override: str | None = None,
) -> None:
    print(f"=== [DRY-RUN] ROM Configuration Valid: {rom_cfg['name']} ===")
    print(f" Target devices: {devices}")
    print(f" Variant       : {variant}")
    print(f" Work Dir      : {ver_cfg['work_dir']}")
    print(f" Source        : {ver_cfg['rom_manifest_url']} "
          f"[{ver_cfg['rom_manifest_branch']}]")
    print(f" Build Target  : {build_target_override or ver_cfg['build_target']}")
    work_dir = Path(ver_cfg["work_dir"])
    for device in devices:
        print(f"  - {device}: {', '.join(rom_lunch_targets(ver_cfg, device, variant))}")


def archive_failure_log(
    disk_mount: str | Path,
    rom_key: str,
    version: str,
    work_dir: Path | None = None,
) -> Path | None:
    """Preserve failure logs to /mnt/rom/logs/ and /tmp/ before disk wipe."""
    ts = time.strftime("%Y%m%d_%H%M%S")
    mount_path = Path(disk_mount)
    logs_dir = mount_path / "logs" if mount_path.is_dir() else Path("/tmp/logs")
    logs_dir.mkdir(parents=True, exist_ok=True)

    dest_log = logs_dir / f"build_failed_{rom_key}_a{version}_{ts}.log"

    candidate_logs = [
        mount_path / "build.log",
        Path("/tmp/build.log"),
    ]
    if work_dir:
        candidate_logs.extend([
            work_dir / "out" / "error.log",
            work_dir / "build.log",
        ])

    copied = False
    for src in candidate_logs:
        if src.is_file() and src.stat().st_size > 0:
            try:
                shutil.copy2(src, dest_log)
                copied = True
                break
            except Exception:
                pass

    if not copied:
        try:
            dest_log.write_text(f"Build failed for {rom_key} Android {version} at {ts}.\n", encoding="utf-8")
            copied = True
        except Exception:
            pass

    if copied:
        print(f"\n>>> [FAILURE LOG ARCHIVED] Preserved build log to: {dest_log}", flush=True)
        try:
            lines = dest_log.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
            err_lines = [l for l in lines if any(k in l.lower() for k in ("failed:", "ninja: build stopped", "error:"))]
            if err_lines:
                print(">>> [DETECTED COMPILATION ERRORS]:", flush=True)
                for el in err_lines[-5:]:
                    print(f"    {el}", flush=True)
        except Exception:
            pass

        try:
            tmp_dest = Path(f"/tmp/build_failed_{rom_key}_a{version}_{ts}.log")
            shutil.copy2(dest_log, tmp_dest)
        except Exception:
            pass
        return dest_log
    return None


def wipe_rom_workspace(disk_mount: str | Path, work_dir: Path | None = None) -> None:
    """Delete ROM workspace folder to reclaim disk space, strictly preserving swapfile, logs, and upload links."""
    print("\n>>> [CLEANUP] Removing ROM workspace folder to free disk space (strictly preserving swapfile)...", flush=True)

    try:
        os.chdir(Path.home())
    except Exception:
        pass

    # 1. Remove the specific work_dir folder
    if work_dir and work_dir.exists():
        print(f"    Removing workspace folder: {work_dir}...", flush=True)
        subprocess.run(["rm", "-rf", str(work_dir)], check=False)

    # 2. Clean out any leftover build/repo directories on disk_mount except protected items
    mount_path = Path(disk_mount)
    protected = {
        "swapfile",
        ".upload_links.log",
        "logs",
        "build.log",
        "build.status",
        "build.log.failed",
        "build.log.prev",
        ".last_mount",
        ".gcp_build_target",
        "lost+found",
    }
    if mount_path.is_dir():
        for item in mount_path.iterdir():
            if item.name in protected:
                continue
            try:
                if item.is_dir() and not item.is_symlink():
                    subprocess.run(["rm", "-rf", str(item)], check=False)
                else:
                    item.unlink(missing_ok=True)
            except Exception as exc:
                print(f"    Warning: could not remove {item.name}: {exc}", flush=True)

    try:
        subprocess.run(["sync"], check=False)
    except Exception:
        pass
    print(">>> [CLEANUP] Workspace folder removed. Disk space reclaimed (swapfile preserved).", flush=True)


def main(argv: list[str] | None = None) -> int:
    load_env()
    args = parse_args(argv if argv is not None else sys.argv[1:])
    sf_upload, gofile_upload = upload_preferences(args)
    initial_links = get_recorded_upload_links()
    successes: list[str] = []
    failures: list[str] = []

    modes = [bool(args.rom), bool(args.recovery), bool(args.kernel)]
    if sum(modes) != 1:
        print("Error: specify exactly one of --rom, --recovery or --kernel.")
        return 2

    try:
        if args.recovery:
            rec_data = load_json_config("recovery.json")
            if args.recovery.lower() == "all":
                flavors = list(rec_data.keys())
            else:
                flavors = [resolve_entry(rec_data, args.recovery, "recovery flavor")]

            if not args.dev:
                print("Error: --dev is required for recovery builds.")
                return 2

            for flavor in flavors:
                cfg = rec_data[flavor]
                if args.dev.lower() == "all":
                    devices = ordered_devices(cfg.get("devices", {}))
                else:
                    devices = [resolve_device(cfg.get("devices", {}), args.dev)]
                variant = (
                    args.variant
                    or os.environ.get("BUILD_VARIANT")
                    or cfg.get("default_variant", "eng")
                )

                if args.dry_run:
                    banner(f"=== [DRY-RUN] Recovery Configuration Valid: {cfg['name']} ===")
                    print(f" Devices : {devices}")
                    print(f" Variant : {variant}")
                    print(f" Work Dir: {cfg['work_dir']}")
                    print(f" Base    : {cfg['base_manifest_url']} "
                          f"[{cfg['base_manifest_branch']}]")
                    for device in devices:
                        print(f"  - {device}: "
                              f"{', '.join(recovery_lunch_targets(cfg, flavor, device, variant))}")
                    continue

                os.environ["BUILD_VARIANT"] = variant
                ok, failed = build_recovery_flavor(
                    cfg, flavor, devices,
                    sf_upload=sf_upload, gofile_upload=gofile_upload,
                )
                successes.extend(f"{cfg['name']} - {d}" for d in ok)
                failures.extend(f"{cfg['name']} - {d}" for d in failed)

        elif args.kernel:
            kern_data = load_json_config("kernel.json")
            kern_key = resolve_entry(kern_data, args.kernel, "kernel")
            kern_cfg = kern_data[kern_key]
            versions = kern_cfg.get("versions", {})
            if not versions:
                raise KeyError(f"{kern_cfg['name']} has no configured versions.")

            version = str(args.ver) if args.ver else next(iter(versions))
            if version not in versions:
                raise KeyError(
                    f"Version '{version}' not configured for {kern_cfg['name']}. "
                    f"Available: {', '.join(versions)}"
                )
            ver_cfg = versions[version]
            devices_cfg = ver_cfg.get("devices", {})
            if not args.dev or args.dev.lower() == "all":
                devices = ["sm7125"] if "sm7125" in devices_cfg else ordered_devices(devices_cfg)
            else:
                devices = [resolve_device(devices_cfg, args.dev)]

            flavors = resolve_kernel_flavors(ver_cfg, kern_cfg, args.kernel_flavor)

            if args.dry_run:
                print(f"=== [DRY-RUN] Kernel Configuration Valid: {kern_cfg['name']} ===")
                print(f" Mode      : {kern_cfg.get('build_mode', 'standalone_anykernel3')}")
                print(f" Version   : Android {version}")
                print(f" Kernel    : {kern_cfg['kernel_repo_url']}")
                print(f" Defconfig : {kern_cfg.get('defconfig', 'atoll_defconfig')}")
                print(f" Devices   : {devices} (AnyKernel3 supports RMX2061/RMX2170/RMX3081)")
                print(f" Work Dir  : {ver_cfg['work_dir']}")
                for f_key, f_cfg in flavors:
                    print(f"  * Flavor [{f_key}]: {f_cfg['name']} | branch={f_cfg['kernel_branch']} | zip={f_cfg.get('zip_prefix', 'Atoll-Kernel')}-A{version}-*.zip")
                for device in devices:
                    print(f"  - Upload {device} -> {device.upper()}/{ver_cfg['upload_subdir']}")
                return report_summary([], [])

            for f_key, f_cfg in flavors:
                for device in devices:
                    try:
                        build_standalone_kernel(
                            Path(ver_cfg["work_dir"]),
                            kern_cfg,
                            ver_cfg,
                            version,
                            device,
                            flavor_key=f_key,
                            flavor_cfg=f_cfg,
                            sf_upload=sf_upload,
                            gofile_upload=gofile_upload,
                        )
                        successes.append(f"{f_cfg['name']} A{version} - {device}")
                    except Exception as exc:
                        failures.append(f"{f_cfg['name']} A{version} - {device} ({exc})")
                        print(f"\n>>> [ERROR] Failed to build {f_cfg['name']} for {device}: {exc}",
                              flush=True)
                        break
                if failures:
                    break

        else:
            rom_data = load_json_config("rom.json")
            if args.rom.lower() == "all" or "," in args.rom:
                version = str(args.ver) if args.ver else "16"
                if args.rom.lower() == "all":
                    candidate_roms = [
                        (r_key, r_cfg)
                        for r_key, r_cfg in rom_data.items()
                        if version in r_cfg.get("versions", {})
                    ]
                else:
                    candidate_roms = []
                    raw_items = [item.strip() for item in args.rom.split(",") if item.strip()]
                    for item in raw_items:
                        r_key = resolve_entry(rom_data, item, "ROM")
                        r_cfg = rom_data[r_key]
                        if version not in r_cfg.get("versions", {}):
                            raise KeyError(f"ROM '{r_cfg['name']}' has no configured version for Android {version}.")
                        candidate_roms.append((r_key, r_cfg))

                if not candidate_roms:
                    raise KeyError(f"No ROMs configured for Android version '{version}'.")

                total_roms = len(candidate_roms)
                for rom_idx, (r_key, r_cfg) in enumerate(candidate_roms, start=1):
                    rom_name = r_cfg.get("name", r_key)
                    ver_cfg = r_cfg["versions"][version]
                    devices_cfg = ver_cfg.get("devices", {})
                    if not args.dev or args.dev.lower() == "all":
                        devices = ordered_devices(devices_cfg)
                    else:
                        devices = [resolve_device(devices_cfg, args.dev)]

                    variant = (
                        args.variant
                        or os.environ.get("BUILD_VARIANT")
                        or r_cfg.get("default_variant", "userdebug")
                    )

                    if args.dry_run:
                        dry_run_rom(r_cfg, ver_cfg, devices, variant)
                        continue

                    banner(
                        f"[{rom_idx}/{total_roms}] BATCH PIPELINE: {rom_name} (Android {version})\n"
                        f" Devices   : {', '.join(devices)}\n"
                        f" Workspace : {ver_cfg['work_dir']}\n"
                        f" Target    : {ver_cfg.get('build_target', 'bacon')}"
                    )

                    work_dir = Path(ver_cfg["work_dir"])
                    rom_successes: list[str] = []
                    rom_failures: list[str] = []

                    try:
                        if len(devices) == 1:
                            device = devices[0]
                            try:
                                build_rom_device(
                                    work_dir,
                                    ver_cfg,
                                    device,
                                    devices_cfg[device],
                                    variant,
                                    sf_upload=sf_upload,
                                    gofile_upload=gofile_upload,
                                    label_prefix=rom_name,
                                )
                                rom_successes.append(f"{rom_name} {version} - {device}")
                            except Exception as exc:
                                rom_failures.append(f"{rom_name} {version} - {device} ({exc})")
                                print(f"\n>>> [ERROR] Failed to build {rom_name} for {device}: {exc}", flush=True)
                        else:
                            ok, failed = build_rom_batch(
                                work_dir, r_cfg, ver_cfg, devices, variant,
                                sf_upload=sf_upload, gofile_upload=gofile_upload,
                            )
                            rom_successes.extend(f"{rom_name} {version} - {d}" for d in ok)
                            rom_failures.extend(f"{rom_name} {version} - {d}" for d in failed)
                    except Exception as exc:
                        rom_failures.append(f"{rom_name} {version} ({exc})")
                        print(f"\n>>> [ERROR] Batch build aborted for {rom_name}: {exc}", flush=True)

                    successes.extend(rom_successes)
                    failures.extend(rom_failures)

                    # Preserve a failed workspace for diagnosis and incremental
                    # recovery, then stop the whole multi-ROM batch.
                    if rom_failures:
                        archive_failure_log(
                            disk_mount=ver_cfg.get("disk_mount", "/mnt/rom"),
                            rom_key=r_key,
                            version=version,
                            work_dir=work_dir,
                        )
                        print(
                            ">>> Multi-ROM batch stopped after failure; preserving the source and output tree.",
                            flush=True,
                        )
                        break

                    # Clean only after a successful ROM before starting the next one.
                    wipe_rom_workspace(
                        disk_mount=ver_cfg.get("disk_mount", "/mnt/rom"),
                        work_dir=work_dir,
                    )

                if args.dry_run:
                    return report_summary([], [])

            else:
                rom_key = resolve_entry(rom_data, args.rom, "ROM")
                rom_cfg = rom_data[rom_key]
                versions = rom_cfg.get("versions", {})
                if not versions:
                    raise KeyError(f"{rom_cfg['name']} has no configured versions.")

                version = str(args.ver) if args.ver else next(iter(versions))
                if version not in versions:
                    raise KeyError(
                        f"Version '{version}' not configured for {rom_cfg['name']}. "
                        f"Available: {', '.join(versions)}"
                    )
                ver_cfg = versions[version]
                devices_cfg = ver_cfg.get("devices", {})
                if not args.dev or args.dev.lower() == "all":
                    devices = ordered_devices(devices_cfg)
                else:
                    devices = [resolve_device(devices_cfg, args.dev)]

                variant = (
                    args.variant
                    or os.environ.get("BUILD_VARIANT")
                    or rom_cfg.get("default_variant", "userdebug")
                )
                rom_konly = bool(args.kernel_only)
                build_target = "bootimage dtboimage" if rom_konly else ver_cfg.get("build_target", "bacon")
                rom_upload_type = "kernel" if rom_konly else "rom"
                subdir_override = f"{ver_cfg['upload_subdir_suffix']}/Kernel" if rom_konly else ""

                if args.dry_run:
                    dry_run_rom(rom_cfg, ver_cfg, devices, variant,
                                build_target_override=build_target)
                    return report_summary([], [])

                if len(devices) == 1:
                    device = devices[0]
                    try:
                        build_rom_device(
                            Path(ver_cfg["work_dir"]),
                            ver_cfg,
                            device,
                            devices_cfg[device],
                            variant,
                            build_target=build_target,
                            upload_type=rom_upload_type,
                            upload_subdir=(f"{device}/{subdir_override}" if subdir_override else None),
                            sf_upload=sf_upload,
                            gofile_upload=gofile_upload,
                            label_prefix=rom_cfg["name"],
                        )
                        successes.append(f"{rom_cfg['name']} {version} - {device}" + (" (Kernel)" if rom_konly else ""))
                    except Exception as exc:
                        failures.append(f"{rom_cfg['name']} {version} - {device} ({exc})")
                        print(f"\n>>> [ERROR] Failed to build {rom_cfg['name']} "
                              f"for {device}: {exc}", flush=True)
                else:
                    ok, failed = build_rom_batch(
                        Path(ver_cfg["work_dir"]), rom_cfg, ver_cfg, devices, variant,
                        sf_upload=sf_upload, gofile_upload=gofile_upload,
                        build_target=build_target,
                        upload_type=rom_upload_type,
                        upload_subdir_override=subdir_override,
                    )
                    successes.extend(f"{rom_cfg['name']} {version} - {d}" for d in ok)
                    failures.extend(f"{rom_cfg['name']} {version} - {d}" for d in failed)

    except (KeyError, FileNotFoundError) as exc:
        print(f"Error: {exc}")
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"\n>>> [ERROR] Command failed with exit code {exc.returncode}: {exc.cmd}")
        failures.append(str(exc.cmd))
    except Exception as exc:
        print(f"\n>>> [ERROR] {exc}")
        failures.append(str(exc))

    new_links = get_new_upload_links(initial_links)
    rc = report_summary(successes, failures, upload_links=new_links)
    if not args.dry_run:
        maybe_shutdown(failures, args)
    return rc


if __name__ == "__main__":
    sys.exit(main())

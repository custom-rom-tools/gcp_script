"""Standalone kernel + AnyKernel3 zip builder."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from shared.config import get_ccache_size, rebase_work_dir, resolve_kernel_flavors
from builders.common import announce_batch_start, announce_stage, banner, build_disk_banner_line, build_target_session, invoke_helper, run_command, shell_join, upload_artifacts
from builders.locks import kernel_parallel_budget

def _sync_git_repo(
    repo_dir: Path,
    url: str,
    branch: str,
    *,
    label: str,
    depth: int = 1,
    clean_tree: bool = False,
) -> None:
    """Clone or shallow-update a git repository onto repo_dir."""
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    need_clone = not (repo_dir / ".git").is_dir()

    if not need_clone:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=False,
        )
        current_url = (res.stdout or "").strip().rstrip("/")
        if current_url.removesuffix(".git") != url.rstrip("/").removesuffix(".git"):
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

    # A previously patched checkout can conflict with the next flavor.
    force = "--force " if clean_tree else ""
    cmds = [
        f"git -C {shlex.quote(str(repo_dir))} fetch --depth={depth} origin {shlex.quote(branch)}",
        f"git -C {shlex.quote(str(repo_dir))} checkout {force}-B {shlex.quote(branch)} FETCH_HEAD",
    ]
    run_command(shell_join(cmds), label=label)
    if clean_tree:
        announce_stage("clean", f"Clean {repo_dir.name}")
        run_command(
            f"git -C {shlex.quote(str(repo_dir))} clean -fdx",
            label=f">>> Cleaning {repo_dir.name}",
        )


def _read_kernel_version(src_dir: Path) -> str:
    """Read the kernel version (VERSION.PATCHLEVEL.SUBLEVEL) from the source Makefile."""
    values: dict[str, str] = {}
    try:
        lines = (src_dir / "Makefile").read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        lines = []
    for line in lines:
        match = re.match(r"^(VERSION|PATCHLEVEL|SUBLEVEL)\s*=\s*(\d+)\s*$", line)
        if match:
            values[match.group(1)] = match.group(2)
        if len(values) == 3:
            break
    if all(key in values for key in ("VERSION", "PATCHLEVEL", "SUBLEVEL")):
        return f"{values['VERSION']}.{values['PATCHLEVEL']}.{values['SUBLEVEL']}"
    return "unknown"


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
    kernel_name: str,
    device_names: list[str],
    supported_versions: str,
    flavor_name: str,
    version: str,
    short_sha: str,
) -> None:
    """Write an AnyKernel3 installer script from the configured device metadata."""
    device_checks = "\n".join(
        f"device.name{index}={name}" for index, name in enumerate(device_names, 1)
    )
    script = f"""### AnyKernel3 Ramdisk Mod Script
## {kernel_name}
## Based on osm0sis @ xda-developers

### AnyKernel setup
properties() {{ '
kernel.string={flavor_name} (Android {version}) - {short_sha}
do.devicecheck=1
do.modules=0
do.systemless=1
do.cleanup=1
do.cleanuponabort=0
{device_checks}
supported.versions={supported_versions}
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
flash_generic dtbo;
"""
    ak_sh = stage_dir / "anykernel.sh"
    ak_sh.write_text(script, encoding="utf-8")
    ak_sh.chmod(0o755)


def _kernel_devices(kern_cfg: dict, ver_cfg: dict) -> dict:
    return ver_cfg.get("devices", kern_cfg.get("devices", {}))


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
    gofile_folder_state: Path | None = None,
    gofile_folder_name: str = "",
) -> Path:
    """Compile the configured kernel standalone and package a flashable AnyKernel3 zip."""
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
    zip_prefix = kern_cfg["zip_prefix"]
    flavor_tag = f_cfg["zip_flavor"]
    defconfig = kern_cfg["defconfig"]
    page_size = int(kern_cfg["page_size"])

    disk_line = build_disk_banner_line().rstrip()
    banner(
        f"Building {flavor_name} (Android {version}) - Standalone AnyKernel3\n"
        f" Flavor    : {flavor_key}\n"
        f" Target    : {device}\n"
        f" Kernel    : {kernel_url} [{kernel_branch}]\n"
        f" Defconfig : {defconfig}\n"
        f" Workspace : {work_dir}"
        + (f"\n{disk_line}" if disk_line else ""),
        show_options=True,
    )

    announce_stage("init", "Prepare Kernel Workspace")
    _ensure_kernel_host_tools()

    announce_stage("sync", f"Sync Kernel & Toolchains ({kernel_branch})")
    _sync_git_repo(clang_dir, kern_cfg["clang_url"], kern_cfg["clang_branch"],
                   label=f">>> Syncing Clang toolchain [{kern_cfg['clang_branch']}]")
    _sync_git_repo(gcc_dir, kern_cfg["gcc_url"], kern_cfg["gcc_branch"],
                   label=f">>> Syncing GCC aarch64 toolchain [{kern_cfg['gcc_branch']}]")
    _sync_git_repo(libufdt_dir, kern_cfg["libufdt_url"], kern_cfg["libufdt_branch"],
                   label=f">>> Syncing libufdt (mkdtboimg) [{kern_cfg['libufdt_branch']}]")
    _sync_git_repo(ak3_dir, kern_cfg["anykernel_url"], kern_cfg["anykernel_branch"],
                   label=f">>> Syncing AnyKernel3 template [{kern_cfg['anykernel_branch']}]", clean_tree=True)
    _sync_git_repo(src_dir, kernel_url, kernel_branch,
                   label=f">>> Syncing kernel source [{kernel_branch}]", clean_tree=True)

    invoke_helper("patch.py", ["--target", "kernel", "--rom", kern_cfg["patch_key"], "--dev", device], src_dir)

    sha_res = subprocess.run(
        ["git", "-C", str(src_dir), "rev-parse", "--short=7", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    short_sha = (sha_res.stdout or "").strip() or "unknown"
    kernel_version = _read_kernel_version(src_dir)

    shutil.rmtree(kout_dir, ignore_errors=True)
    kout_dir.mkdir(parents=True, exist_ok=True)
    zips_dir.mkdir(parents=True, exist_ok=True)

    nproc, prio_prefix = kernel_parallel_budget()
    if prio_prefix:
        print(f">>> [PARALLEL] Soong build active; running kernel compile in gentle lane (-j{nproc}, nice/ionice).", flush=True)
    cc_cmd = "ccache clang" if shutil.which("ccache") else "clang"
    ccache_cap = get_ccache_size()
    build_env = {
        "PATH": f"{clang_dir / 'bin'}:{gcc_dir / 'bin'}:{os.environ.get('PATH', '')}",
        "ARCH": "arm64",
        "SUBARCH": "arm64",
        "CLANG_TRIPLE": "aarch64-linux-gnu-",
        "CROSS_COMPILE": "aarch64-linux-gnu-",
        "USE_CCACHE": "1",
        "CCACHE_DIR": str(Path.home() / ".ccache"),
        "CCACHE_MAXSIZE": ccache_cap,
    }

    make_common = f"O={shlex.quote(str(kout_dir))} ARCH=arm64 LLVM=1 LLVM_IAS=1"
    announce_stage("compile", f"Compile Kernel ({kernel_branch})")
    run_command(
        f"ccache -M {shlex.quote(ccache_cap)} >/dev/null 2>&1 || true; "
        f"ccache -o max_size={shlex.quote(ccache_cap)} >/dev/null 2>&1 || true; "
        f"clang --version | head -n 1 && make {make_common} {shlex.quote(defconfig)}",
        cwd=src_dir,
        env=build_env,
        label=f">>> Configuring {defconfig}",
    )

    compile_cmd = (
        f"{prio_prefix}make -j{nproc} {make_common} CC={shlex.quote(cc_cmd)} "
        "LD=ld.lld AR=llvm-ar NM=llvm-nm OBJCOPY=llvm-objcopy "
        "OBJDUMP=llvm-objdump STRIP=llvm-strip "
        "CLANG_TRIPLE=aarch64-linux-gnu- CROSS_COMPILE=aarch64-linux-gnu-"
    )
    run_command(
        compile_cmd, cwd=src_dir, env=build_env,
        label=f">>> Compiling kernel ({kernel_branch}, -j{nproc})", pty=True,
    )

    boot_out = kout_dir / "arch" / "arm64" / "boot"
    image_gz = boot_out / "Image.gz"
    image_gz_dtb = boot_out / "Image.gz-dtb"
    if not image_gz.is_file() and not image_gz_dtb.is_file():
        raise FileNotFoundError(f"Kernel compile produced neither {image_gz} nor {image_gz_dtb}")

    shutil.rmtree(stage_dir, ignore_errors=True)
    announce_stage("package", f"Package AnyKernel3 ({version})")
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

    anykernel_cfg = kern_cfg["anykernel"]
    device_configs = _kernel_devices(kern_cfg, ver_cfg)
    _write_anykernel_script(
        stage_dir,
        kernel_name=anykernel_cfg["title"],
        device_names=kern_cfg.get("device_names") or list(device_configs),
        supported_versions=ver_cfg.get("supported_versions", anykernel_cfg["supported_versions"]),
        flavor_name=flavor_name,
        version=version,
        short_sha=short_sha,
    )

    device_cfg = device_configs[device]
    dev_tag = device_cfg.get("artifact_tag", device.upper())
    stamp = time.strftime("%Y%m%d")
    zip_name = f"{zip_prefix}-{kernel_version}-{flavor_tag}-A{version}-{dev_tag}-{stamp}.zip"
    zip_path = zips_dir / zip_name
    zip_path.unlink(missing_ok=True)

    run_command(
        f"zip -r9 {shlex.quote(str(zip_path))} . -x '*.git*'",
        cwd=stage_dir,
        label=f">>> Creating AnyKernel3 zip ({zip_name})",
    )
    if not zip_path.is_file() or zip_path.stat().st_size == 0:
        raise RuntimeError(f"Failed to create AnyKernel3 zip: {zip_path}")

    print(f">>> [READY] Flashable AnyKernel3 zip: {zip_path} ({zip_path.stat().st_size / (1024 * 1024):.2f} MB)", flush=True)

    remote_subdir = f"{device.upper()}/{ver_cfg['upload_subdir']}"
    if not upload_artifacts(
        work_dir, remote_subdir, device, "kernel",
        sf_upload=sf_upload, gofile_upload=gofile_upload, artifact_path=zip_path,
        gofile_folder_state=gofile_folder_state, gofile_folder_name=gofile_folder_name,
    ):
        raise RuntimeError(f"Upload failed for {zip_name}")

    return zip_path


def run_cli(args, sf_upload: bool, gofile_upload: bool) -> tuple[list[str], list[str], bool]:
    """Execute or dry-run a standalone kernel build from parsed CLI arguments."""
    from shared.config import load_config, ordered_devices, resolve_device, resolve_entry

    successes: list[str] = []
    failures: list[str] = []
    kern_data = load_config("kernel")
    kern_cfg = kern_data[resolve_entry(kern_data, args.kernel, "kernel")]
    versions = kern_cfg.get("versions", {})
    if not versions:
        raise KeyError(f"{kern_cfg['name']} has no configured versions.")

    version = str(args.ver) if args.ver else next(iter(versions))
    if version not in versions:
        raise KeyError(f"Version '{version}' not configured for {kern_cfg['name']}. Available: {', '.join(versions)}")
    ver_cfg = versions[version]
    devices_cfg = _kernel_devices(kern_cfg, ver_cfg)
    if not args.dev or args.dev.lower() == "all":
        configured_batch = ver_cfg.get("all_devices") or []
        devices = [d for d in configured_batch if d in devices_cfg] or ordered_devices(devices_cfg)
    else:
        devices = [resolve_device(devices_cfg, args.dev)]

    flavors = resolve_kernel_flavors(ver_cfg, kern_cfg, args.kernel_flavor)
    if args.dry_run:
        print(f"=== [DRY-RUN] Kernel Configuration Valid: {kern_cfg['name']} ===")
        print(f" Mode      : {kern_cfg.get('build_mode', 'standalone_anykernel3')}")
        print(f" Version   : Android {version}")
        print(f" Kernel    : {kern_cfg['kernel_repo_url']}")
        print(f" Defconfig : {kern_cfg['defconfig']}")
        print(f" Devices   : {devices}")
        print(f" Work Dir  : {rebase_work_dir(ver_cfg['work_dir'], kern_cfg['disk_mount'])}")
        for f_key, f_cfg in flavors:
            print(f"  * Flavor [{f_key}]: {f_cfg['name']} | branch={f_cfg['kernel_branch']} | zip={kern_cfg['zip_prefix']}-<kernelver>-{f_cfg['zip_flavor']}-A{version}-*.zip")
        for device in devices:
            print(f"  - Upload {device} -> {device.upper()}/{ver_cfg['upload_subdir']}")
        return successes, failures, True

    work_dir = rebase_work_dir(ver_cfg["work_dir"], kern_cfg["disk_mount"])
    batch_items = [f"{f_cfg['name']} (A{version}) • {d}" for _, f_cfg in flavors for d in devices]
    batch_total = len(batch_items)
    if batch_total > 1:
        announce_batch_start(
            batch_items,
            f"--kernel {args.kernel} --ver {version} --dev {','.join(devices)}",
            work_dir=work_dir,
        )

    batch_stamp = time.strftime("%Y%m%d")
    gofile_states: dict[str, tuple[Path, str]] = {}
    if gofile_upload and len(flavors) > 1:
        run_ts = int(time.time())
        for device in devices:
            dev_tag = devices_cfg[device].get("artifact_tag", device.upper())
            state_path = work_dir / "out" / "kernel" / f".gofile_batch_{device.upper()}_A{version}_{run_ts}.json"
            state_path.unlink(missing_ok=True)
            folder_name = f"{kern_cfg['zip_prefix']}-A{version}-{dev_tag}-{batch_stamp}"
            gofile_states[device] = (state_path, folder_name)

    batch_idx = 0
    try:
        for f_key, f_cfg in flavors:
            for device in devices:
                batch_idx += 1
                target_desc = f"--kernel {args.kernel} --ver {version} --dev {device} --kernel-flavor {f_key}"
                label = f"{f_cfg['name']} A{version} - {device}"
                gf_state, gf_folder = gofile_states.get(device, (None, ""))
                try:
                    with build_target_session(
                        target_desc,
                        display_label=label,
                        work_dir=work_dir,
                        batch_index=batch_idx,
                        batch_total=batch_total,
                    ):
                        build_standalone_kernel(
                            work_dir, kern_cfg, ver_cfg, version, device,
                            flavor_key=f_key, flavor_cfg=f_cfg, sf_upload=sf_upload, gofile_upload=gofile_upload,
                            gofile_folder_state=gf_state, gofile_folder_name=gf_folder,
                        )
                    successes.append(label)
                except Exception as exc:
                    failures.append(f"{label} ({exc})")
                    print(f"\n>>> [ERROR] Failed to build {f_cfg['name']} for {device}: {exc}", flush=True)
                    break
            if failures:
                break
    finally:
        for state_path, _ in gofile_states.values():
            state_path.unlink(missing_ok=True)
    return successes, failures, False

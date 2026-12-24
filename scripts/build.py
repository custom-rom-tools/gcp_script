#!/usr/bin/env python3
"""
Unified Build Dispatcher Entrypoint (scripts/build.py)

Delegates to isolated per-target builders under ``scripts/builders/``:
  --rom      -> builders.rom
  --recovery -> builders.recovery
  --kernel   -> builders.kernel
  --linux    -> builders.linux (Linux Mobile OS)
  --port-rom -> builders.port_rom (Port ROM Kitchen)
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_FARM_ROOT = Path.home() / ".gcp_farm"
for _p in (
    str(_SCRIPT_DIR.parent),
    str(_SCRIPT_DIR),
    str(_FARM_ROOT),
    str(_FARM_ROOT / "scripts"),
    "/tmp",
    "/tmp/scripts",
):
    if _p not in sys.path:
        sys.path.append(_p)

from shared.config import get_build_defaults, kernel_artifact_target

from builders.common import (
    banner,
    env_truthy,
    get_new_upload_links,
    get_recorded_upload_links,
    load_env,
    upload_artifacts,
)  # noqa: E402
from shared.notify import (  # noqa: E402
    BuildProgressReporter,
    clear_batch_queue_state,
    clear_upload_failures,
    notify_build_result,
    notify_upload_result,
    notify_vm_status,
    read_upload_failures,
)
from builders.kernel import run_cli as run_kernel_cli  # noqa: E402
from builders.linux import run_cli as run_linux_cli  # noqa: E402
from builders.port_rom import run_cli as run_port_rom_cli  # noqa: E402
from builders.recovery import run_cli as run_recovery_cli  # noqa: E402
from builders.rom import run_cli as run_rom_cli  # noqa: E402
from shared.config import load_config_tokens  # noqa: E402

_BUILD_RUNNERS = (
    ("recovery", run_recovery_cli),
    ("kernel", run_kernel_cli),
    ("linux", run_linux_cli),
    ("port_rom", run_port_rom_cli),
    ("rom", run_rom_cli),
)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified Android, Port ROM, Linux OS, Recovery & Kernel Build Dispatcher")
    parser.add_argument("--rom", default=None, help="ROM name or comma-separated list / all")
    parser.add_argument("--ver", "--version", default=None, help="Android version")
    parser.add_argument("--kernel", default=None, help="Kernel name or key from the configured kernel catalog")
    parser.add_argument("--recovery", "--flavor", default=None, help=f"Recovery flavor: {', '.join(load_config_tokens('recovery', include_display=False))}, all")
    parser.add_argument("--linux", "--os", dest="linux", default=None, help=f"Linux OS target: {', '.join(load_config_tokens('linux', include_display=False))}, all")
    parser.add_argument("--port-rom", dest="port_rom", default=None, help="Port ROM key")
    parser.add_argument("--donor", default="auto", help="Donor preset/URL/path (for --port-rom, default: auto)")
    parser.add_argument("--base", default="auto", help="Configured base ROM key, zip, or image directory (for --port-rom)")
    parser.add_argument("--enforcing", action="store_true", help="Keep SELinux enforcing on port-rom boot.img (default: permissive bring-up)")
    parser.add_argument("--dev", "--device", default=None, help="Target device code or all")
    parser.add_argument("--variant", "--type", default=None, help="Build variant: userdebug, user, eng")
    parser.add_argument("--kernel-flavor", default=None, help="Kernel flavor(s) from configs/kernel.json, custom, or all")
    parser.add_argument("--kernel-only", action="store_true", help="Compile bootimage dtboimage from ROM source")
    parser.add_argument("--sf", action="store_true", help="Upload release to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Skip SourceForge upload")
    parser.add_argument("--gofile", action="store_true", help="Upload release to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true", help="Skip Gofile.io upload")
    parser.add_argument("--no-shutdown", action="store_true", help="Never power off the VM at the end")
    parser.add_argument("--dry-run", "--validate", action="store_true", help="Validate build configs without compiling")
    parser.add_argument("--reupload", default=None, help="Re-upload an existing artifact file without building (path to .zip/.img/etc)")
    parser.add_argument("--reupload-extra", action="append", default=[], help="Additional existing artifact file(s) to upload with --reupload")
    parser.add_argument("--remote-subdir", default="", help="Override the re-upload destination folder (derived from artifact path if omitted)")
    return parser.parse_args(argv)


def upload_preferences(args: argparse.Namespace) -> tuple[bool, bool]:
    sf_upload = True if args.sf else (False if args.no_sf else env_truthy("DEFAULT_SF_UPLOAD", False))
    if args.no_gofile:
        gofile_upload = False
    elif args.gofile:
        gofile_upload = True
    else:
        gofile_upload = env_truthy("DEFAULT_GOFILE_UPLOAD", True)
    return sf_upload, gofile_upload


def report_summary(successes: list[str], failures: list[str], upload_links: list[str] | None = None) -> int:
    banner("BUILD SUMMARY REPORT")
    if successes:
        print(" Successful Builds:")
        for item in successes:
            print(f"  [OK] {item}")
    if failures:
        print(" Failed Builds:")
        for item in failures:
            print(f"  [FAIL] {item}")

    if upload_links:
        print("\n Upload Links:")
        for raw_line in upload_links:
            cleaned_line = re.sub(r"^\[\d{4}-\d{2}-\d{2}[^\]]+\]\s*", "", raw_line)
            print(f"  • {cleaned_line}")
    banner("")
    return 1 if failures else 0


def _mark_idle_shutdown_pending() -> None:
    """Start a fresh 30-minute idle shutdown countdown without forcing poweroff."""
    subprocess.run(
        [
            "bash",
            "-c",
            "sudo rm -f /run/gcp-build-poweroff 2>/dev/null || true; "
            "date +%s | sudo tee /run/gcp-build-shutdown-pending >/dev/null 2>&1 || true",
        ],
        check=False,
    )


def maybe_shutdown(
    failures: list[str],
    args: argparse.Namespace,
    *,
    duration_secs: float | None = None,
    cancelled: bool = False,
    label: str = "Build",
) -> None:
    # When launched inside runner_script, WRAPPER_SHUTDOWN controls poweroff + VM status alert
    # after metadata & upload logs finish and the 10-second cancel window expires.
    if "WRAPPER_SHUTDOWN" in os.environ:
        return
    is_cancelled = cancelled or Path("/run/gcp-build-cancel-requested").exists()
    if is_cancelled or failures:
        _mark_idle_shutdown_pending()
        state = "cancelled" if is_cancelled else "finished with failures"
        print(
            f"\n{label} {state}: Skipping immediate auto-shutdown; keeping VM online for inspection "
            "(30-min idle watchdog active).",
            flush=True,
        )
        notify_vm_status(
            "ONLINE",
            reason=f"{label} {state}; keeping VM online for inspection (30-min idle watchdog active).",
            duration_secs=duration_secs,
        )
        return
    if args.no_shutdown or not env_truthy("DEFAULT_AUTO_SHUTDOWN", True):
        _mark_idle_shutdown_pending()
        why = "--no-shutdown flag passed" if args.no_shutdown else "DEFAULT_AUTO_SHUTDOWN is disabled"
        notify_vm_status(
            "ONLINE",
            reason=f"Auto-shutdown skipped ({why}); 30-min idle watchdog active.",
            duration_secs=duration_secs,
        )
        return
    reason = f"{label} and upload finished cleanly; powering off VM in 10s." if label == "Build" else f"{label} finished cleanly; powering off VM in 10s."
    print("\nAuto-shutdown enabled: Powering down VM in 10 seconds to stop billing...", flush=True)
    notify_vm_status("POWERING_OFF", reason=reason, duration_secs=duration_secs)
    time.sleep(10)
    subprocess.run(["sudo", "poweroff"], check=False)


def _derive_build_type(remote_subdir: str, artifact_path: Path) -> str:
    """Determine build_type from remote_subdir or filename (mirrors upload.py logic)."""
    sub_lower = remote_subdir.lower()
    name_lower = artifact_path.name.lower()
    if "recovery" in sub_lower or any(
        k in sub_lower for k in load_config_tokens("recovery") if len(k) >= 4
    ):
        return "recovery"
    if "kernel" in sub_lower or name_lower in ("boot.img", "dtbo.img") or "kernel" in name_lower:
        return "kernel"
    if any(k in sub_lower for k in ("port_rom", "port-rom", "portrom")):
        return "port_rom"
    if "linux" in sub_lower or any(
        k in sub_lower for k in load_config_tokens("linux") if len(k) >= 4
    ):
        return "linux"
    return "rom"


def _derive_remote_subdir(artifact_path: Path, explicit: str, device: str = "") -> str:
    """Derive remote subdir from artifact path if not explicitly provided."""
    if explicit:
        return explicit.strip("/")

    kernel = kernel_artifact_target(artifact_path.name)
    if kernel:
        tag, subdir = kernel
        return f"{(device or tag).upper()}/{subdir}"

    posix = artifact_path.as_posix()
    kind = "ROM"
    for prefix, label in (
        (f"{get_build_defaults('kernel')['disk_mount'].rstrip('/')}/", "Kernel"),
        (f"{get_build_defaults('recovery')['disk_mount'].rstrip('/')}/", "Recovery"),
        (f"{get_build_defaults('port_rom')['disk_mount'].rstrip('/')}/", "PortROM"),
        (f"{get_build_defaults('linux')['disk_mount'].rstrip('/')}/", "Linux"),
        (f"{get_build_defaults('rom')['disk_mount'].rstrip('/')}/", "ROM"),
    ):
        if posix.startswith(prefix):
            kind = label
            break

    # Standard Android layout: <mount>/<workspace>/out/target/product/<device>/<file>
    marker = "/out/target/product/"
    if marker in posix:
        device = posix.split(marker, 1)[1].split("/", 1)[0].strip()
        if device:
            return f"{device.upper()}/{kind}"

    # Non-standard layout: only use the parent folder when it carries a real name.
    generic = {"out", "kernel", "target", "product", "rom", "recovery", "port_rom", "linux", "tmp", ""}
    parent = artifact_path.parent.name
    if parent.lower() in generic:
        return kind
    return f"{parent.upper()}/{kind}"



def resolve_reupload_files(
    artifact_path: Path,
    build_type: str,
    remote_subdir: str,
    extra_paths: list[Path] | None = None,
) -> list[Path]:
    """Resolve a re-upload bundle: main artifact/ROM zip first, then selected extra files and companions."""
    from uploader.discover import resolve_artifacts, sort_upload_files

    inputs = [str(artifact_path), *(str(p) for p in (extra_paths or []))]
    resolved = resolve_artifacts(inputs, build_type=build_type, remote_subdir=remote_subdir)
    if resolved:
        return sort_upload_files(resolved)
    fallback = [p for p in (artifact_path, *(extra_paths or [])) if p.is_file() and p.stat().st_size > 0]
    return sort_upload_files(fallback)


def reupload_artifact(
    artifact_path: Path,
    remote_subdir: str,
    device: str,
    build_type: str,
    sf_upload: bool,
    gofile_upload: bool,
    *,
    extra_paths: list[Path] | None = None,
    resolved_files: list[Path] | None = None,
) -> bool:
    """Re-upload an existing artifact bundle without rebuilding."""
    upload_files = resolved_files or resolve_reupload_files(
        artifact_path, build_type, remote_subdir, extra_paths=extra_paths
    )
    if not upload_files:
        print(f">>> [ERROR] Artifact not found: {artifact_path}", flush=True)
        return False
    for candidate in upload_files:
        if not candidate.is_file():
            print(f">>> [ERROR] Artifact not found: {candidate}", flush=True)
            return False
        if candidate.stat().st_size == 0:
            print(f">>> [ERROR] Artifact is empty: {candidate}", flush=True)
            return False

    print(f"\n>>> [REUPLOAD] Preparing to re-upload {len(upload_files)} file(s):", flush=True)
    for candidate in upload_files:
        print(f"    - {candidate.name}", flush=True)
    print(f"    Remote subdir: {remote_subdir}", flush=True)
    print(f"    Device       : {device}", flush=True)
    print(f"    Build type   : {build_type}", flush=True)
    print(f"    SourceForge  : {'enabled' if sf_upload else 'disabled'}", flush=True)
    print(f"    Gofile.io    : {'enabled' if gofile_upload else 'disabled'}", flush=True)

    work_dir = artifact_path.parent
    return upload_artifacts(
        work_dir,
        remote_subdir,
        device,
        build_type,
        sf_upload=sf_upload,
        gofile_upload=gofile_upload,
        gofile_fallback_on_sf_fail=False,
        artifact_paths=upload_files,
    )


def _handle_build_cancel(
    args: argparse.Namespace,
    target_desc: str,
    start_ts: float,
    exit_code: int,
    message: str,
    *,
    remote_subdir: str = "",
    upload_files: list[Path] | None = None,
    tracked_tg: dict[str, int] | None = None,
) -> int:
    print(f"\n>>> [CANCELLED] {message}", flush=True)
    subprocess.run(
        [
            "bash",
            "-c",
            "sudo touch /run/gcp-build-cancel-requested 2>/dev/null "
            "|| touch /run/gcp-build-cancel-requested 2>/dev/null || true",
        ],
        check=False,
    )
    elapsed = time.monotonic() - start_ts
    is_reupload = bool(getattr(args, "reupload", None))
    if not args.dry_run:
        if is_reupload:
            notify_upload_result(
                remote_subdir,
                files=upload_files or [],
                duration_secs=elapsed,
                target_desc=target_desc,
                cancelled=True,
                tracked_tg=tracked_tg,
            )
        elif not env_truthy("GCP_FARM_PER_TARGET_NOTIFY", False):
            notify_build_result([], [], cancelled=True, duration_secs=elapsed, target_desc=target_desc)
        maybe_shutdown(
            [],
            args,
            duration_secs=elapsed,
            cancelled=True,
            label="Re-upload" if is_reupload else "Build",
        )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    start_ts = time.monotonic()
    load_env()
    args = parse_args(argv if argv is not None else sys.argv[1:])
    sf_upload, gofile_upload = upload_preferences(args)
    initial_links = get_recorded_upload_links()
    successes: list[str] = []
    failures: list[str] = []

    # Handle re-upload mode: skip building, just upload an existing artifact
    if args.reupload:
        artifact_path = Path(args.reupload).expanduser().resolve()
        extra_paths = [Path(p).expanduser().resolve() for p in (getattr(args, "reupload_extra", None) or [])]
        # Always treat the main flashable/install zip as primary even if additional files
        # were supplied first, so metadata and upload folder naming use the ROM/release zip.
        if artifact_path.suffix.lower() != ".zip":
            zip_index = next(
                (
                    idx for idx, candidate in enumerate(extra_paths)
                    if candidate.suffix.lower() == ".zip"
                    and not any(tok in candidate.name.lower() for tok in (
                        "target_files", "target-files", "symbols", "ota_update", "ota-package", "-ota", "_ota",
                    ))
                ),
                None,
            )
            if zip_index is not None:
                extra_paths.insert(zip_index, artifact_path)
                artifact_path = extra_paths.pop(zip_index + 1)
        kernel = kernel_artifact_target(artifact_path.name)
        device = args.dev or artifact_path.parent.name.upper()
        if kernel and (not args.dev or args.dev.lower() == "all"):
            device = kernel[0]
        remote_subdir = _derive_remote_subdir(artifact_path, args.remote_subdir, device)
        build_type = _derive_build_type(remote_subdir, artifact_path)
        target_desc = f"--reupload {artifact_path}" + (f" --dev {args.dev}" if args.dev else "")
        resolved_upload_files = resolve_reupload_files(
            artifact_path, build_type, remote_subdir, extra_paths=extra_paths
        )

        os.environ["GCP_FARM_NOTIFY_HANDLED"] = "1"
        os.environ["GCP_BUILD_DRY_RUN"] = "1" if args.dry_run else "0"
        if "WRAPPER_SHUTDOWN" in os.environ:
            auto_shut = (not args.no_shutdown) and env_truthy("WRAPPER_SHUTDOWN", False)
        else:
            auto_shut = (not args.no_shutdown) and env_truthy("DEFAULT_AUTO_SHUTDOWN", True)
        os.environ["GCP_BUILD_AUTO_SHUTDOWN"] = "1" if auto_shut else "0"

        if args.dry_run:
            if not resolved_upload_files:
                print(f"\n>>> [ERROR] Artifact not found or empty: {artifact_path}")
                return 1
            print("\n>>> [DRY-RUN] Would re-upload existing artifacts (no upload performed).")
            for candidate in resolved_upload_files:
                print(f"    Artifact : {candidate}")
            print(f"    Subdir   : {remote_subdir}")
            print(f"    Device   : {device}")
            print(f"    Type     : {build_type}")
            return 0

        clear_upload_failures()
        reporter = BuildProgressReporter(
            target_desc,
            start_ts,
            work_dir=str(artifact_path.parent),
        )
        reporter.start()
        tracked_tg: dict[str, int] = {}
        try:
            ok = reupload_artifact(
                artifact_path,
                remote_subdir,
                device,
                build_type,
                sf_upload,
                gofile_upload,
                extra_paths=extra_paths,
                resolved_files=resolved_upload_files,
            )
        except KeyboardInterrupt:
            reporter.stop()
            tracked_tg = reporter.tracked_tg_ids
            return _handle_build_cancel(
                args,
                target_desc,
                start_ts,
                130,
                "Re-upload interrupted by user.",
                remote_subdir=remote_subdir,
                upload_files=resolved_upload_files,
                tracked_tg=tracked_tg,
            )
        except subprocess.CalledProcessError as exc:
            reporter.stop()
            tracked_tg = reporter.tracked_tg_ids
            if exc.returncode in (130, 143):
                return _handle_build_cancel(
                    args,
                    target_desc,
                    start_ts,
                    exc.returncode,
                    f"Re-upload stopped with signal exit {exc.returncode}.",
                    remote_subdir=remote_subdir,
                    upload_files=resolved_upload_files,
                    tracked_tg=tracked_tg,
                )
            elapsed = time.monotonic() - start_ts
            print(f"\n>>> [ERROR] Re-upload failed with exit code {exc.returncode}: {exc.cmd}")
            notify_upload_result(
                remote_subdir,
                files=resolved_upload_files,
                upload_failures=read_upload_failures(),
                duration_secs=elapsed,
                target_desc=target_desc,
                failed=True,
                tracked_tg=tracked_tg,
            )
            maybe_shutdown(["reupload failed"], args, duration_secs=elapsed, label="Re-upload")
            return 1
        except Exception as exc:
            reporter.stop()
            tracked_tg = reporter.tracked_tg_ids
            elapsed = time.monotonic() - start_ts
            print(f"\n>>> [ERROR] {exc}")
            notify_upload_result(
                remote_subdir,
                files=resolved_upload_files,
                upload_failures=read_upload_failures(),
                duration_secs=elapsed,
                target_desc=target_desc,
                failed=True,
                tracked_tg=tracked_tg,
            )
            maybe_shutdown(["reupload failed"], args, duration_secs=elapsed, label="Re-upload")
            return 1

        reporter.stop()
        tracked_tg = reporter.tracked_tg_ids

        if Path("/run/gcp-build-cancel-requested").exists():
            return _handle_build_cancel(
                args,
                target_desc,
                start_ts,
                130,
                "Re-upload was cancelled.",
                remote_subdir=remote_subdir,
                upload_files=resolved_upload_files,
                tracked_tg=tracked_tg,
            )

        new_links = get_new_upload_links(initial_links)
        upload_failures = read_upload_failures()
        elapsed = time.monotonic() - start_ts
        upload_ok = bool(ok and (new_links or (not sf_upload and not gofile_upload)))
        if upload_ok:
            print("\n>>> [REUPLOAD] Re-upload completed successfully.", flush=True)
            notify_upload_result(
                remote_subdir,
                raw_links=new_links,
                upload_failures=upload_failures,
                files=resolved_upload_files,
                duration_secs=elapsed,
                target_desc=target_desc,
                tracked_tg=tracked_tg,
            )
            if not args.dry_run:
                maybe_shutdown([], args, duration_secs=elapsed, label="Re-upload")
            return 0
        else:
            print("\n>>> [REUPLOAD] Re-upload failed.", flush=True)
            notify_upload_result(
                remote_subdir,
                raw_links=new_links,
                upload_failures=upload_failures,
                files=resolved_upload_files,
                duration_secs=elapsed,
                target_desc=target_desc,
                failed=True,
                tracked_tg=tracked_tg,
            )
            if not args.dry_run:
                maybe_shutdown(["reupload failed"], args, duration_secs=elapsed, label="Re-upload")
            return 1

    selected = [(flag, fn) for flag, fn in _BUILD_RUNNERS if getattr(args, flag, None)]
    if len(selected) != 1:
        print("Error: specify exactly one of --rom, --recovery, --kernel, --linux, or --port-rom.")
        return 2

    os.environ["GCP_FARM_NOTIFY_HANDLED"] = "1"
    os.environ["GCP_BUILD_DRY_RUN"] = "1" if args.dry_run else "0"
    os.environ.pop("GCP_FARM_PER_TARGET_NOTIFY", None)
    os.environ.pop("GCP_FARM_BATCH_TOTAL", None)
    os.environ.pop("GCP_FARM_BATCH_ITEMS", None)
    os.environ.pop("GCP_FARM_BATCH_TARGET_DESC", None)
    clear_batch_queue_state()
    flag, runner_fn = selected[0]
    target_desc = f"--{flag.replace('_', '-')} {getattr(args, flag)}"
    if args.ver:
        target_desc += f" --ver {args.ver}"
    if args.dev:
        target_desc += f" --dev {args.dev}"
    if "WRAPPER_SHUTDOWN" in os.environ:
        auto_shut = (not args.no_shutdown) and env_truthy("WRAPPER_SHUTDOWN", False)
    else:
        auto_shut = (not args.no_shutdown) and env_truthy("DEFAULT_AUTO_SHUTDOWN", True)
    os.environ["GCP_BUILD_AUTO_SHUTDOWN"] = "1" if auto_shut else "0"
    os.environ["GCP_BUILD_SF_UPLOAD"] = "1" if sf_upload else "0"
    os.environ["GCP_BUILD_GOFILE_UPLOAD"] = "1" if gofile_upload else "0"
    if getattr(args, "kernel_only", False):
        os.environ["GCP_BUILD_KERNEL_ONLY"] = "1"
    else:
        os.environ.pop("GCP_BUILD_KERNEL_ONLY", None)
    if getattr(args, "enforcing", False):
        os.environ["GCP_BUILD_SELINUX_MODE"] = "enforcing"
    elif getattr(args, "port_rom", None):
        os.environ["GCP_BUILD_SELINUX_MODE"] = "permissive"
    else:
        os.environ.pop("GCP_BUILD_SELINUX_MODE", None)

    try:
        successes, failures, status = runner_fn(args, sf_upload, gofile_upload)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
        if status is True:
            return report_summary([], [])
    except KeyboardInterrupt:
        return _handle_build_cancel(args, target_desc, start_ts, 130, "Build interrupted by user.")
    except (KeyError, FileNotFoundError) as exc:
        print(f"Error: {exc}")
        return 2
    except subprocess.CalledProcessError as exc:
        if exc.returncode in (130, 143):
            return _handle_build_cancel(
                args,
                target_desc,
                start_ts,
                exc.returncode,
                f"Command stopped with signal exit {exc.returncode}.",
            )
        print(f"\n>>> [ERROR] Command failed with exit code {exc.returncode}: {exc.cmd}")
        failures.append(str(exc.cmd))
    except Exception as exc:
        print(f"\n>>> [ERROR] {exc}")
        failures.append(str(exc))

    elapsed = time.monotonic() - start_ts
    new_links = get_new_upload_links(initial_links)
    rc = report_summary(successes, failures, upload_links=new_links)
    if not args.dry_run:
        per_target = env_truthy("GCP_FARM_PER_TARGET_NOTIFY", False)
        if not per_target:
            notify_build_result(
                successes,
                failures,
                upload_links=new_links,
                upload_failures=read_upload_failures(),
                duration_secs=elapsed,
                target_desc=target_desc,
            )
        maybe_shutdown(failures, args, duration_secs=elapsed)
    return rc


if __name__ == "__main__":
    sys.exit(main())

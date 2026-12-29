"""Shared build helpers: shell execution, repo sync, upload dispatch, and workspace cleanup."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from shared.config import env_truthy, find_repo_root, get_build_defaults, load_env_files

REPO_ROOT = find_repo_root()
SCRIPT_DIR = REPO_ROOT / "scripts"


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


def load_env() -> None:
    """Load persistent variables from ~/.build_env or local .env files."""
    load_env_files((Path.home() / ".build_env", REPO_ROOT / ".env", Path.cwd() / ".env"))


def build_disk_banner_line() -> str:
    """Return the `` Disk`` banner line (with newline) for the active GCP disk."""
    disk = os.environ.get("GCP_BUILD_DISK", "").strip()
    return f" Disk      : {disk}\n" if disk else ""


def format_build_options_lines() -> list[str]:
    """Return aligned option summary lines for build startup banners."""
    try:
        from shared.notify import resolve_build_option_rows

        rows = dict(resolve_build_option_rows())
    except Exception:
        return []
    lines: list[str] = []
    upload_parts = [f"{k}={rows[k]}" for k in ("SourceForge", "Gofile.io") if k in rows]
    if upload_parts:
        lines.append(f" Upload    : {' | '.join(upload_parts)}")
    if "Auto-Shutdown" in rows:
        lines.append(f" PowerOff  : {rows['Auto-Shutdown']}")
    if "Clean Disk" in rows:
        lines.append(f" CleanDisk : {rows['Clean Disk']}")
    if "Kernel Only" in rows:
        lines.append(f" KernelOnly: {rows['Kernel Only']}")
    return lines


def banner(title: str, char: str = "=", *, show_options: bool = False) -> None:
    line = char * 60
    body = title
    if show_options:
        opt_lines = format_build_options_lines()
        if opt_lines:
            body = f"{body.rstrip()}\n" + "\n".join(opt_lines)
    print(f"\n{line}\n {body}\n{line}", flush=True)


def step(number: int, total: int, title: str) -> None:
    print(f"\n[{number}/{total}] {title}", flush=True)


def announce_stage(stage_key: str, label: str) -> None:
    """Emit a structured stage marker for build logs and live notifications."""
    print(f"\n>>> [STAGE:{stage_key}] {label}", flush=True)
    phase_map = {
        "init": "INITIALIZING",
        "clean": "CLEANING",
        "sync": "SYNCING",
        "patch": "PATCHING",
        "wait": "WAITING_FOR_BUILD_SLOT",
        "config": "CONFIGURING",
        "compile": "BUILDING",
        "rootfs": "BUILDING_ROOTFS",
        "package": "PACKAGING",
        "upload": "UPLOADING",
    }
    phase = phase_map.get(stage_key.lower())
    if phase:
        try:
            from builders.locks import update_job_phase

            update_job_phase(phase)
        except Exception:
            pass
    try:
        from shared.notify import record_stage_event

        record_stage_event(stage_key, label)
    except Exception:
        pass


def announce_batch_start(
    batch_items: list[str],
    target_desc: str,
    *,
    variant: str = "",
    work_dir: Path | str = "",
) -> None:
    """Record multi-target batch metadata so one tracked queue card updates across all targets."""
    if env_truthy("GCP_BUILD_DRY_RUN", False) or len(batch_items) <= 1:
        return
    try:
        from shared.notify import clear_batch_queue_state

        clear_batch_queue_state()
    except Exception:
        pass
    os.environ["GCP_FARM_PER_TARGET_NOTIFY"] = "1"
    os.environ["GCP_FARM_BATCH_TOTAL"] = str(len(batch_items))
    os.environ["GCP_FARM_BATCH_ITEMS"] = json.dumps(list(batch_items))
    os.environ["GCP_FARM_BATCH_TARGET_DESC"] = target_desc


@contextmanager
def build_target_session(
    target_desc: str,
    *,
    display_label: str = "",
    variant: str = "",
    work_dir: Path | str = "",
    batch_index: int = 1,
    batch_total: int = 1,
    preset_stages: dict[str, str] | None = None,
) -> Iterator[dict]:
    """Scope live progress, stage timers, upload links, and completion notifications to a single target."""
    if env_truthy("GCP_BUILD_DRY_RUN", False):
        yield {}
        return

    from shared.notify import (
        BuildProgressReporter,
        clear_upload_failures,
        notify_build_result,
        notify_build_start,
        read_upload_failures,
        update_batch_queue,
    )

    os.environ["GCP_FARM_BATCH_TOTAL"] = str(max(1, batch_total))
    batch_info = f"[{batch_index}/{batch_total}]" if batch_total > 1 else ""
    auto_shut = env_truthy("GCP_BUILD_AUTO_SHUTDOWN", False)
    sf_up = env_truthy("GCP_BUILD_SF_UPLOAD", env_truthy("DEFAULT_SF_UPLOAD", False))
    gofile_up = env_truthy("GCP_BUILD_GOFILE_UPLOAD", env_truthy("DEFAULT_GOFILE_UPLOAD", True))
    clean_ws = (
        env_truthy("GCP_BUILD_CLEAN_WORKSPACE", False)
        if "GCP_BUILD_CLEAN_WORKSPACE" in os.environ
        else None
    )
    clear_upload_failures()
    initial_links = get_recorded_upload_links()
    start_ts = time.monotonic()
    label = display_label or target_desc

    batch_items: list[str] | None = None
    batch_target_desc = target_desc
    if batch_total > 1 and batch_index == 1:
        raw_items = os.environ.get("GCP_FARM_BATCH_ITEMS", "").strip()
        if raw_items:
            try:
                parsed_items = json.loads(raw_items)
                if isinstance(parsed_items, list) and parsed_items:
                    batch_items = [str(x) for x in parsed_items]
            except Exception:
                pass
        saved_batch_desc = os.environ.get("GCP_FARM_BATCH_TARGET_DESC", "").strip()
        if saved_batch_desc:
            batch_target_desc = saved_batch_desc

    reporter = BuildProgressReporter(
        target_desc,
        start_ts,
        work_dir=str(work_dir),
        batch_info=batch_info,
        preset_stages=preset_stages,
    )
    session_state: dict = {"label": label}
    err: Exception | None = None
    cancelled = False
    os.environ["GCP_FARM_PER_TARGET_NOTIFY"] = "1"
    try:
        # Include startup notifications/reporter inside the guarded scope so an
        # early cancellation still finalizes the Telegram card as CANCELLED.
        if batch_total > 1 and batch_index > 1:
            update_batch_queue(batch_index, "running")
        else:
            notify_build_start(
                batch_target_desc if batch_items else target_desc,
                variant=variant,
                work_dir=str(work_dir),
                auto_shutdown=auto_shut,
                sf_upload=sf_up,
                gofile_upload=gofile_up,
                clean_workspace=clean_ws,
                batch_info="" if batch_items else batch_info,
                batch_items=batch_items,
                disk=os.environ.get("GCP_BUILD_DISK", ""),
            )
        reporter.start()
        yield session_state
    except KeyboardInterrupt:
        cancelled = True
        raise
    except subprocess.CalledProcessError as exc:
        if exc.returncode in (130, 143):
            cancelled = True
        else:
            err = exc
        raise
    except Exception as exc:
        err = exc
        raise
    finally:
        reporter.stop()
        elapsed = time.monotonic() - start_ts
        new_links = get_new_upload_links(initial_links)
        upload_failures = read_upload_failures()
        final_label = str(session_state.get("label") or label)
        tracked_tg = reporter.tracked_tg_ids
        if cancelled:
            if batch_total > 1:
                update_batch_queue(batch_index, "cancelled", duration_secs=elapsed, finalize=True)
            notify_build_result(
                [],
                [],
                upload_failures=upload_failures,
                cancelled=True,
                duration_secs=elapsed,
                stage_durations=reporter.stage_durations,
                preset_stages=preset_stages,
                target_desc=target_desc,
                variant=variant,
                work_dir=str(work_dir),
                batch_info=batch_info,
                tracked_tg=tracked_tg,
            )
        elif err is None:
            notify_build_result(
                [final_label],
                [],
                upload_links=new_links,
                upload_failures=upload_failures,
                duration_secs=elapsed,
                stage_durations=reporter.stage_durations,
                preset_stages=preset_stages,
                target_desc=target_desc,
                variant=variant,
                work_dir=str(work_dir),
                batch_info=batch_info,
                tracked_tg=tracked_tg,
            )
            if batch_total > 1:
                update_batch_queue(
                    batch_index,
                    "succeeded",
                    duration_secs=elapsed,
                    finalize=(batch_index >= batch_total),
                )
        else:
            notify_build_result(
                [],
                [f"{final_label} ({err})"],
                upload_links=new_links,
                upload_failures=upload_failures,
                duration_secs=elapsed,
                stage_durations=reporter.stage_durations,
                preset_stages=preset_stages,
                target_desc=target_desc,
                stage_key=reporter.last_stage_key,
                progress_lines=reporter.last_progress_lines,
                variant=variant,
                work_dir=str(work_dir),
                batch_info=batch_info,
                tracked_tg=tracked_tg,
            )
            if batch_total > 1:
                update_batch_queue(batch_index, "failed", duration_secs=elapsed, finalize=True)


def shell_join(parts: list[str]) -> str:
    return " && ".join(parts)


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

    if pty and not os.isatty(2) and shutil.which("script"):
        result = subprocess.run(["script", "-qefc", command, "/dev/null"], cwd=cwd, env=merged_env)
    else:
        result = subprocess.run(command, shell=True, cwd=cwd, env=merged_env, executable="/bin/bash")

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
    if script_name == "patch.py":
        announce_stage("patch", "Apply Device / ROM Patches")
    command = " ".join(["python3", shlex.quote(str(script)), *(shlex.quote(str(a)) for a in args)])
    return run_command(command, cwd=cwd, check=False)


def clean_sources(work_dir: Path) -> None:
    announce_stage("clean", "Clean Sources")
    if invoke_helper("clean.py", [], work_dir) != 0:
        raise RuntimeError("Source cleanup failed; refusing to run repo sync.")


def sync_sources(work_dir: Path) -> None:
    """Run repo sync with adaptive parallelism and backoff on rate limits."""
    from builders.locks import effective_sync_jobs

    initial_jobs = effective_sync_jobs()
    announce_stage("sync", f"Sync Sources (-j{initial_jobs})")
    retry_jobs = [initial_jobs]
    while retry_jobs[-1] > 1:
        retry_jobs.append(max(1, retry_jobs[-1] // 2))
    retry_delays = [45, 60, 90, 120]

    for attempt, jobs in enumerate(retry_jobs, start=1):
        sync_cmd = f"repo sync -c -j{jobs} --force-sync --no-clone-bundle --no-tags --retry-fetches=3"
        print(f"\n>>> [SYNC] Running repo sync with -j{jobs} (attempt {attempt}/{len(retry_jobs)})...", flush=True)
        if run_command(sync_cmd, cwd=work_dir, check=False, pty=True) == 0:
            print(">>> [SYNC] Repository synchronization completed successfully.", flush=True)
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
        f"git clone --progress -b {shlex.quote(branch)} {shlex.quote(url)} .repo/local_manifests",
        cwd=work_dir,
        label=f">>> Cloning local manifest {url} [{branch}]",
    )


def repo_init(work_dir: Path, url: str, branch: str, *, git_lfs: bool = False) -> None:
    announce_stage("init", f"Initialize Manifest [{branch}]")
    lfs = " --git-lfs" if git_lfs else ""
    run_command(
        f"repo init -q -u {shlex.quote(url)} -b {shlex.quote(branch)}{lfs}",
        cwd=work_dir,
        label=f">>> Initializing repo {url} [{branch}]",
    )
    cloned_repo = work_dir / ".repo" / "repo" / "repo"
    if cloned_repo.is_file():
        subprocess.run(
            f"cmp -s {shlex.quote(str(cloned_repo))} /usr/local/bin/repo || "
            f"sudo install -m 755 {shlex.quote(str(cloned_repo))} /usr/local/bin/repo 2>/dev/null || true",
            shell=True,
            check=False,
        )


def upload_artifacts(
    work_dir: Path,
    remote_subdir: str,
    device: str,
    build_type: str,
    *,
    sf_upload: bool,
    gofile_upload: bool,
    gofile_fallback_on_sf_fail: bool = True,
    artifact_path: Path | None = None,
    artifact_paths: list[Path] | None = None,
    gofile_folder_state: Path | None = None,
    gofile_folder_name: str = "",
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

    explicit = [p for p in (artifact_paths or []) if p.is_file() and p.stat().st_size > 0]
    if explicit:
        try:
            from uploader.discover import sort_upload_files

            explicit = sort_upload_files(explicit)
        except Exception:
            pass
        target_args = [str(p) for p in explicit]
    elif artifact_path:
        target_args = [str(artifact_path)]
    else:
        target_args = [device]

    first_target = target_args[0]
    extra_targets = target_args[1:]
    uploader_cmd = [
        "python3",
        shlex.quote(str(uploader)),
        shlex.quote(remote_subdir),
        shlex.quote(first_target),
        shlex.quote(build_type),
        *(shlex.quote(a) for a in extra_targets),
        "--sf" if sf_upload else "--no-sf",
        "--gofile" if gofile_upload else "--no-gofile",
    ]
    if gofile_fallback_on_sf_fail:
        uploader_cmd.append("--gofile-fallback")
    env = {
        "DEFAULT_SF_UPLOAD": "true" if sf_upload else "false",
        "DEFAULT_GOFILE_UPLOAD": "true" if gofile_upload else "false",
    }
    if gofile_folder_state:
        env["GOFILE_FOLDER_STATE"] = str(gofile_folder_state)
    if gofile_folder_name:
        env["GOFILE_FOLDER_NAME"] = gofile_folder_name
    announce_stage("upload", f"Upload Release ({remote_subdir})")
    try:
        from shared.notify import clear_upload_progress

        clear_upload_progress()
    except Exception:
        pass
    print(f"\n>>> Uploading artifacts to {remote_subdir}...", flush=True)
    rc = run_command(" ".join(uploader_cmd), cwd=work_dir, check=False, env=env)
    if rc != 0:
        print(f">>> [ERROR] Upload failed for {device} ({remote_subdir}).", flush=True)
    return rc == 0



def get_recorded_upload_links() -> list[str]:
    build_log = os.environ.get("GCP_BUILD_UPLOAD_LOG")
    candidate_paths = (Path(build_log),) if build_log else (
        Path.home() / ".upload_links.log",
        *(Path(get_build_defaults(target)["disk_mount"]) / ".upload_links.log"
          for target in ("rom", "recovery", "kernel", "linux", "port_rom")),
        Path("/tmp/.upload_links.log"),
    )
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
    if len(current_links) >= len(initial_links) and current_links[: len(initial_links)] == initial_links:
        raw_new = current_links[len(initial_links) :]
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


def archive_failure_log(
    disk_mount: str | Path,
    rom_key: str,
    version: str,
    work_dir: Path | None = None,
) -> Path | None:
    """Preserve failure logs on the boot disk under ~/build/... before disk wipe."""
    ts = time.strftime("%Y%m%d_%H%M%S")
    mount_path = Path(disk_mount)
    env_dir = os.environ.get("GCP_BUILD_LOG_DIR", "").strip()
    if env_dir:
        logs_dir = Path(env_dir) / "archive"
    else:
        logs_dir = Path.home() / "build" / "rom" / f"{rom_key}_a{version}" / "archive"
    logs_dir.mkdir(parents=True, exist_ok=True)
    dest_log = logs_dir / f"build_failed_{rom_key}_a{version}_{ts}.log"

    candidate_logs: list[Path] = []
    env_log = os.environ.get("GCP_BUILD_LOG", "").strip()
    if env_log:
        candidate_logs.append(Path(env_log))
    candidate_logs.extend([mount_path / "build.log", Path("/tmp/build.log")])
    if work_dir:
        candidate_logs.extend([work_dir / "out" / "error.log", work_dir / "build.log"])

    from shared.log_clean import clean_log_file

    copied = False
    for src in candidate_logs:
        if src.is_file() and src.stat().st_size > 0:
            try:
                clean_log_file(src, dest_log)
                copied = True
                break
            except Exception:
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

    if not copied:
        return None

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
        shutil.copy2(dest_log, Path(f"/tmp/build_failed_{rom_key}_a{version}_{ts}.log"))
    except Exception:
        pass
    return dest_log


def wipe_rom_workspace(disk_mount: str | Path, work_dir: Path | None = None) -> None:
    """Delete ROM workspace folder to reclaim disk space while preserving swapfile and logs."""
    print("\n>>> [CLEANUP] Removing ROM workspace folder to free disk space (strictly preserving swapfile)...", flush=True)
    try:
        os.chdir(Path.home())
    except Exception:
        pass

    if work_dir and work_dir.exists():
        print(f"    Removing workspace folder: {work_dir}...", flush=True)
        subprocess.run(["rm", "-rf", str(work_dir)], check=False)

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

    subprocess.run(["sync"], check=False)
    print(">>> [CLEANUP] Workspace folder removed. Disk space reclaimed (swapfile preserved).", flush=True)

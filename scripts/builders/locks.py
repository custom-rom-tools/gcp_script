"""Concurrency primitives for parallel sync, single Soong build lock, and parallel kernel lane."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

JOBS_DIR = Path("/run/gcp-build-jobs")
SOONG_LOCK_FILE = JOBS_DIR / ".soong.lock"
SOONG_HOLDER_FILE = JOBS_DIR / ".soong.holder"
KEEP_ONLINE_FILE = Path("/run/gcp-build-keep-online")
LEGACY_CANCEL_FILE = Path("/run/gcp-build-cancel-requested")


def _open_soong_lock_fd() -> tuple[int, Path]:
    """Open the Soong lock file, falling back to a per-user temp dir if /run isn't writable."""
    import tempfile

    lock_path = SOONG_LOCK_FILE
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EROFS):
            raise
        fallback_dir = Path(tempfile.gettempdir()) / f"gcp-soong-{os.getuid()}"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        lock_path = fallback_dir / ".soong.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(str(lock_path), 0o666 if lock_path == SOONG_LOCK_FILE else 0o600)
    except OSError:
        pass
    return fd, lock_path


def _holder_path_for(lock_path: Path) -> Path:
    return SOONG_HOLDER_FILE if lock_path == SOONG_LOCK_FILE else lock_path.with_name(".soong.holder")


def job_cancel_file() -> Path:
    """Return this job's cancel marker path (falling back to the legacy global marker)."""
    raw = os.environ.get("GCP_BUILD_CANCEL_FILE", "").strip()
    return Path(raw) if raw else LEGACY_CANCEL_FILE


def is_job_cancelled() -> bool:
    """Return True if cancellation was requested for this job or globally."""
    return job_cancel_file().exists() or LEGACY_CANCEL_FILE.exists()


def request_job_cancel() -> None:
    """Touch this job's cancel marker without affecting unrelated parallel jobs."""
    target = job_cancel_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    except OSError:
        try:
            import subprocess
            subprocess.run(["sudo", "touch", str(target)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def update_job_phase(phase: str) -> None:
    """Atomically update the current job's phase inside its runtime metadata JSON."""
    raw = os.environ.get("GCP_BUILD_JOB_FILE", "").strip()
    if not raw:
        return
    path = Path(raw)
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        data["phase"] = phase
        data["updated_at"] = time.time()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    except ValueError:
        pass


def active_job_count() -> int:
    """Count job marker files currently registered in JOBS_DIR."""
    try:
        return sum(1 for p in JOBS_DIR.glob("*.json") if p.is_file())
    except OSError:
        return 0


def read_soong_holder() -> dict:
    """Return metadata for the job currently holding the Soong build lock, if readable."""
    try:
        data = json.loads(SOONG_HOLDER_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_soong_build_active() -> bool:
    """Probe whether another process currently holds the exclusive Soong build lock."""
    fd = None
    try:
        fd, _ = _open_soong_lock_fd()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return True
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def effective_sync_jobs() -> int:
    """Return repo sync concurrency, dialing back gently when other jobs or Soong are active."""
    nproc = max(1, os.cpu_count() or 1)
    if active_job_count() > 1 or is_soong_build_active():
        return max(4, min(8, nproc // 2 or 4))
    return nproc


def kernel_parallel_budget() -> tuple[int, str]:
    """Return ``(jobs, nice_ionice_prefix)`` for standalone kernel compilation."""
    nproc = max(1, os.cpu_count() or 1)
    if is_soong_build_active():
        # Reserve most cores and I/O priority for the active Soong/ninja build.
        return max(2, nproc // 4), "nice -n 10 ionice -c 3 "
    return nproc, ""


@contextmanager
def soong_build_lock(label: str, work_dir: Path | str, *, poll_secs: float = 2.0) -> Iterator[None]:
    """Serialize heavy Soong/ninja builds while letting repo syncs run freely in parallel."""
    from builders.common import announce_stage

    fd, lock_path = _open_soong_lock_fd()
    holder_path = _holder_path_for(lock_path)

    waited = False
    try:
        while True:
            if is_job_cancelled():
                raise KeyboardInterrupt("Build cancelled while waiting for Soong build slot.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                if not waited:
                    holder = read_soong_holder()
                    holder_label = holder.get("label") or holder.get("job_id") or "another Soong build"
                    update_job_phase("WAITING_FOR_BUILD_SLOT")
                    announce_stage("wait", f"Queued for Soong Build Slot (after {holder_label})")
                    print(
                        f"\n>>> [QUEUE] Sources are synced and ready. Waiting for Soong build slot "
                        f"(currently building: {holder_label})...",
                        flush=True,
                    )
                    waited = True
                time.sleep(poll_secs)

        if waited:
            print(f"\n>>> [QUEUE] Soong build slot acquired for {label}. Starting compilation!", flush=True)

        holder_info = {
            "label": label,
            "work_dir": str(work_dir),
            "job_id": os.environ.get("GCP_BUILD_JOB_ID", ""),
            "pid": os.getpid(),
            "since": time.time(),
        }
        try:
            tmp = holder_path.with_name(f"{holder_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(holder_info), encoding="utf-8")
            os.chmod(str(tmp), 0o666 if holder_path == SOONG_HOLDER_FILE else 0o600)
            os.replace(tmp, holder_path)
        except OSError:
            pass

        update_job_phase("BUILDING")
        yield
    finally:
        try:
            holder = json.loads(holder_path.read_text(encoding="utf-8")) if holder_path.is_file() else {}
            if isinstance(holder, dict) and holder.get("pid") == os.getpid():
                holder_path.unlink(missing_ok=True)
        except OSError:
            pass
        except ValueError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

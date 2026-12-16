"""Upload providers (SourceForge rsync/sftp, Gofile single-folder, Filebin fallback)."""

from __future__ import annotations

import base64
import errno
import json
import os
import pty
import re
import select
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from shared.config import get_build_defaults

SF_HOST = "frs.sourceforge.net"

_RSYNC_PROGRESS_RE = re.compile(r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)")
_RSYNC_XFR_RE = re.compile(r"\(xfr#(\d+),")


def _emit_upload_progress(
    provider: str,
    *,
    done_bytes: int,
    total_bytes: int,
    done_files: int,
    total_files: int,
    status: str = "uploading",
) -> None:
    """Safely publish upload progress to shared notification state."""
    try:
        from shared.notify import record_upload_progress

        record_upload_progress(
            provider,
            done_bytes=done_bytes,
            total_bytes=total_bytes,
            done_files=done_files,
            total_files=total_files,
            status=status,
        )
    except Exception:
        pass


def _file_sizes(files: list[Path]) -> list[int]:
    sizes: list[int] = []
    for f in files:
        try:
            sizes.append(max(0, int(f.stat().st_size)))
        except OSError:
            sizes.append(0)
    return sizes


def _read_proc_fd_offset(pid: int, target_path: Path) -> int:
    """Read current read offset of `target_path` from Linux `/proc/<pid>/fdinfo` while curl streams."""
    fd_dir = Path(f"/proc/{pid}/fd")
    if not fd_dir.is_dir():
        return 0
    try:
        resolved = str(target_path.resolve())
        with os.scandir(fd_dir) as entries:
            for entry in entries:
                try:
                    if os.readlink(entry.path) == resolved:
                        info = Path(f"/proc/{pid}/fdinfo/{entry.name}").read_text(encoding="utf-8", errors="ignore")
                        for line in info.splitlines():
                            if line.startswith("pos:"):
                                return max(0, int(line.split(":", 1)[1].strip()))
                except OSError:
                    continue
    except OSError:
        pass
    return 0


def _run_curl_with_progress(
    cmd: list[str],
    *,
    provider: str,
    file_path: Path,
    file_size: int,
    completed_bytes: int,
    total_bytes: int,
    done_files: int,
    total_files: int,
    timeout: int = 1200,
) -> int:
    """Run curl subprocess while polling uploaded byte offset and enforcing cancellation."""
    proc = subprocess.Popen(cmd)
    deadline = time.monotonic() + timeout
    last_emit = 0.0
    last_bytes = -1
    try:
        while True:
            rc = proc.poll()
            if Path("/run/gcp-build-cancel-requested").exists():
                proc.terminate()
                proc.wait(timeout=5)
                raise KeyboardInterrupt
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=5)
                raise subprocess.TimeoutExpired(cmd, timeout)

            cur_off = min(file_size, _read_proc_fd_offset(proc.pid, file_path))
            total_done = completed_bytes + cur_off
            now = time.monotonic()
            if rc is not None:
                return rc
            if cur_off > last_bytes and (now - last_emit >= 0.5):
                _emit_upload_progress(
                    provider,
                    done_bytes=total_done,
                    total_bytes=total_bytes,
                    done_files=done_files,
                    total_files=total_files,
                    status="uploading",
                )
                last_bytes = cur_off
                last_emit = now
            time.sleep(0.25)
    except KeyboardInterrupt:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise


def _run_rsync_with_progress(cmd: list[str], sizes: list[int], *, quiet_console: bool = False) -> int:
    """Run rsync attached to a PTY so stdout stays live while tracking byte progress."""
    total_bytes = sum(sizes)
    total_files = len(sizes)
    done_files = 0
    completed_bytes = 0
    last_emit = 0.0
    last_console_pct = -10
    buf = ""

    _emit_upload_progress(
        "SourceForge",
        done_bytes=0,
        total_bytes=total_bytes,
        done_files=0,
        total_files=total_files,
        status="uploading",
    )

    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(cmd, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, close_fds=True)
    os.close(slave_fd)

    def _consume_chunk(text: str) -> None:
        nonlocal buf, done_files, completed_bytes, last_emit, last_console_pct
        buf = (buf + text).replace("\r", "\n")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            stripped = line.strip()
            if not stripped:
                continue
            m_prog = _RSYNC_PROGRESS_RE.match(line)
            if m_prog:
                try:
                    raw_bytes = int(m_prog.group(1).replace(",", ""))
                except ValueError:
                    raw_bytes = 0
                cur_limit = sizes[done_files] if done_files < total_files else total_bytes
                cur_bytes = completed_bytes + min(cur_limit, raw_bytes)
                m_xfr = _RSYNC_XFR_RE.search(line)
                if m_xfr:
                    xfr_count = min(total_files, int(m_xfr.group(1)))
                    if xfr_count > done_files:
                        done_files = xfr_count
                        completed_bytes = sum(sizes[:done_files])
                        cur_bytes = completed_bytes
                clamped = min(total_bytes, cur_bytes)
                if quiet_console and total_bytes > 0:
                    pct_int = int((clamped * 100) // total_bytes)
                    if m_xfr or pct_int >= last_console_pct + 10:
                        last_console_pct = pct_int
                        print(
                            f"    [SF] {clamped / (1048576):.2f}/{total_bytes / (1048576):.2f} MB "
                            f"({pct_int}%, {done_files}/{total_files})",
                            flush=True,
                        )
                now = time.monotonic()
                if m_xfr or (now - last_emit >= 0.5):
                    _emit_upload_progress(
                        "SourceForge",
                        done_bytes=clamped,
                        total_bytes=total_bytes,
                        done_files=done_files,
                        total_files=total_files,
                        status="uploading",
                    )
                    last_emit = now

    try:
        while True:
            if Path("/run/gcp-build-cancel-requested").exists():
                proc.terminate()
                proc.wait(timeout=5)
                raise KeyboardInterrupt
            rlist, _, _ = select.select([master_fd], [], [], 0.25)
            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        data = b""
                    else:
                        raise
                if not data:
                    break
                if not quiet_console:
                    try:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                    except Exception:
                        pass
                _consume_chunk(data.decode("utf-8", errors="replace"))
            elif proc.poll() is not None:
                # Drain any remaining PTY buffered bytes
                while True:
                    rlist2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not rlist2:
                        break
                    try:
                        rem = os.read(master_fd, 4096)
                    except OSError:
                        rem = b""
                    if not rem:
                        break
                    if not quiet_console:
                        try:
                            sys.stdout.buffer.write(rem)
                            sys.stdout.buffer.flush()
                        except Exception:
                            pass
                    _consume_chunk(rem.decode("utf-8", errors="replace"))
                break
        rc = proc.wait()
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    if rc == 0:
        _emit_upload_progress(
            "SourceForge",
            done_bytes=total_bytes,
            total_bytes=total_bytes,
            done_files=total_files,
            total_files=total_files,
            status="done",
        )
    else:
        _emit_upload_progress(
            "SourceForge",
            done_bytes=completed_bytes,
            total_bytes=total_bytes,
            done_files=done_files,
            total_files=total_files,
            status="failed",
        )
    return rc


def _sf_credentials() -> tuple[str, str]:
    """Return configured SourceForge (user, project) from environment."""
    return os.environ.get("SF_USER", "").strip(), os.environ.get("SF_PROJECT", "").strip()


def get_sf_key() -> Path | None:
    """Resolve SourceForge SSH private key from SF_KEY env, SF_KEY_PATH, or persistent files."""
    sf_key_b64 = os.environ.get("SF_KEY", "").strip()
    if sf_key_b64:
        key_file = Path("/tmp/sf_key")
        try:
            key_file.write_bytes(base64.b64decode(sf_key_b64))
            key_file.chmod(0o600)
            return key_file
        except Exception as exc:
            print(f">>> [WARN] Could not decode SF_KEY base64: {exc}")

    env_path = os.environ.get("SF_KEY_PATH", "").strip()
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path).expanduser())
    for target in ("rom", "port_rom", "recovery", "kernel", "linux"):
        disk_mnt = get_build_defaults(target)["disk_mount"].rstrip("/")
        candidates.append(Path(disk_mnt) / ".sf_key")
    candidates.extend([Path.home() / "sf_key", Path.home() / ".ssh" / "sf_key", Path("/tmp/sf_key")])

    for c in candidates:
        if c.is_file() and c.stat().st_size > 0:
            key_file = Path("/tmp/sf_key")
            if c.resolve() != key_file.resolve():
                key_file.write_bytes(c.read_bytes())
            key_file.chmod(0o600)
            return key_file

    print(">>> [WARN] SourceForge upload enabled, but sf_key or SF_KEY was not found. Skipping SourceForge.")
    return None


def upload_sf(
    files: list[Path],
    remote_subdir: str,
    key_file: Path | None,
    *,
    quiet_console: bool = False,
) -> str | None:
    """Upload artifacts to SourceForge via rsync over SSH. Returns URL on success."""
    if not key_file:
        print(">>> [INFO] SourceForge SSH key not available. Skipping SourceForge upload.")
        return None
    sf_user, sf_project = _sf_credentials()
    if not sf_user or not sf_project:
        print(">>> [WARN] SourceForge upload skipped: SF_USER and SF_PROJECT must be set in .env / environment.")
        return None

    clean_sub = remote_subdir.strip("/")
    dest = f"/home/frs/project/{sf_project}/{clean_sub}/"
    print(f"\n>>> [SF UPLOAD] Uploading to {dest}...")
    sizes = _file_sizes(files)

    try:
        dirs = clean_sub.split("/")
        curr = f"/home/frs/project/{sf_project}"
        sftp_cmds = "\n".join(f"mkdir {curr}/{'/'.join(dirs[:i + 1])}" for i in range(len(dirs))) + "\n"
        sftp_res = subprocess.run(
            ["sftp", "-i", str(key_file), "-o", "StrictHostKeyChecking=no", f"{sf_user}@{SF_HOST}"],
            input=sftp_cmds,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if sftp_res.returncode in (-2, -15, 130, 143) or Path("/run/gcp-build-cancel-requested").exists():
            raise KeyboardInterrupt

        ssh_cmd = f"ssh -q -i {shlex.quote(str(key_file))} -o StrictHostKeyChecking=no"
        cmd = ["rsync", "-avz", "--partial", "--progress", "-e", ssh_cmd, *[str(f) for f in files], f"{sf_user}@{SF_HOST}:{dest}"]
        rc = _run_rsync_with_progress(cmd, sizes, quiet_console=quiet_console)
        if rc in (-2, -15, 130, 143) or Path("/run/gcp-build-cancel-requested").exists():
            raise KeyboardInterrupt
        if rc == 0:
            url = f"https://sourceforge.net/projects/{sf_project}/files/{clean_sub}/"
            print(f">>> [SF UPLOAD] Success! View at: {url}")
            return url
        print(f">>> [WARN] rsync exited with returncode {rc}")
        return None
    except Exception as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        _emit_upload_progress(
            "SourceForge",
            done_bytes=0,
            total_bytes=sum(sizes),
            done_files=0,
            total_files=len(sizes),
            status="failed",
        )
        print(f">>> [WARN] SourceForge upload failed: {exc}")
        return None


def get_gofile_server() -> str:
    """Fetch best active Gofile server."""
    try:
        res = subprocess.run(["curl", "-s", "https://api.gofile.io/servers"], capture_output=True, text=True, timeout=15)
        data = json.loads(res.stdout)
        if data.get("status") == "ok":
            servers = data.get("data", {}).get("servers", [])
            if servers:
                return servers[0].get("name", "store3")
    except Exception:
        pass
    return "store3"


def upload_fallback(files: list[Path], remote_subdir: str = "") -> list[tuple[str, str, str]]:
    """Upload artifacts to Gofile.io (single shared folder) with Filebin fallback."""
    if not files:
        return []

    print("\n>>> [GOFILE] Generating direct download links via Gofile.io (Single Folder Mode)...")
    gf_server = get_gofile_server()
    results: list[tuple[str, str, str]] = []

    main_art = next((f for f in files if f.suffix.lower() in {".zip", ".img"}), files[0])
    folder_name = main_art.stem

    gofile_folder_id: str | None = None
    gofile_folder_link: str | None = None
    gofile_token: str | None = os.environ.get("GOFILE_TOKEN", "").strip() or None
    gofile_uploaded: list[Path] = []
    failed_files: list[Path] = []
    sizes = _file_sizes(files)
    total_bytes = sum(sizes)
    total_files = len(files)
    completed_bytes = 0
    done_files = 0

    _emit_upload_progress(
        "Gofile",
        done_bytes=0,
        total_bytes=total_bytes,
        done_files=0,
        total_files=total_files,
        status="uploading",
    )

    for f, f_size in zip(files, sizes):
        size_mb = f_size / (1024 * 1024)
        print(f">>> Uploading {f.name} ({size_mb:.2f} MB)...")
        file_uploaded = False

        for attempt in range(1, 3):
            with tempfile.NamedTemporaryFile(prefix="gofile_resp_", suffix=".json", delete=False) as tf:
                tmp_resp = Path(tf.name)
            try:
                cmd = ["curl", "-s", "-F", f"file=@{f}"]
                if gofile_folder_id:
                    cmd.extend(["-F", f"folderId={gofile_folder_id}"])
                if gofile_token:
                    cmd.extend(["-H", f"Authorization: Bearer {gofile_token}"])
                cmd.extend([f"https://{gf_server}.gofile.io/contents/uploadfile", "-o", str(tmp_resp)])

                rc = _run_curl_with_progress(
                    cmd,
                    provider="Gofile",
                    file_path=f,
                    file_size=f_size,
                    completed_bytes=completed_bytes,
                    total_bytes=total_bytes,
                    done_files=done_files,
                    total_files=total_files,
                )
                if rc in (-2, -15, 130, 143) or Path("/run/gcp-build-cancel-requested").exists():
                    raise KeyboardInterrupt
                if rc == 0 and tmp_resp.exists():
                    resp = json.loads(tmp_resp.read_text(encoding="utf-8", errors="replace"))
                    if resp.get("status") == "ok":
                        data = resp.get("data", {})
                        if not gofile_folder_id:
                            gofile_folder_id = data.get("parentFolder")
                            gofile_folder_link = data.get("downloadPage")
                            if not gofile_token:
                                gofile_token = data.get("guestToken")
                            if gofile_folder_id and gofile_token:
                                try:
                                    body = json.dumps({"attribute": "name", "attributeValue": folder_name})
                                    subprocess.run(
                                        [
                                            "curl", "-s", "-X", "PUT",
                                            f"https://api.gofile.io/contents/{gofile_folder_id}/update",
                                            "-H", f"Authorization: Bearer {gofile_token}",
                                            "-H", "Content-Type: application/json",
                                            "-d", body,
                                        ],
                                        capture_output=True,
                                        timeout=15,
                                    )
                                except Exception:
                                    pass
                        file_uploaded = True
                        gofile_uploaded.append(f)
                        completed_bytes += f_size
                        done_files += 1
                        _emit_upload_progress(
                            "Gofile",
                            done_bytes=completed_bytes,
                            total_bytes=total_bytes,
                            done_files=done_files,
                            total_files=total_files,
                            status="done" if done_files == total_files else "uploading",
                        )
                        print(f"    ✔ Uploaded {f.name} into Gofile folder")
                        break
                    print(f">>> [WARN] Gofile API returned status: {resp.get('status')}")
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                if attempt == 2:
                    print(f">>> [WARN] Gofile upload exception for {f.name}: {exc}")
            finally:
                tmp_resp.unlink(missing_ok=True)

        if not file_uploaded:
            failed_files.append(f)

    if failed_files:
        _emit_upload_progress(
            "Gofile",
            done_bytes=completed_bytes,
            total_bytes=total_bytes,
            done_files=done_files,
            total_files=total_files,
            status="failed",
        )

    if gofile_uploaded and gofile_folder_link:
        print("\n" + "=" * 64)
        print("✅ [GOFILE SINGLE LINK] All build files uploaded to:")
        print(f"   {gofile_folder_link}")
        print(f"   Folder: {folder_name} ({len(gofile_uploaded)} files)")
        for uf in gofile_uploaded:
            print(f"     - {uf.name} ({uf.stat().st_size / (1024 * 1024):.2f} MB)")
        print("=" * 64)
        batch_label = f"{folder_name} ({len(gofile_uploaded)} files)" if len(gofile_uploaded) > 1 else folder_name
        results.append(("Gofile", batch_label, gofile_folder_link))

    if failed_files:
        print(f"\n>>> [WARN] {len(failed_files)} file(s) failed Gofile upload. Attempting Filebin fallback...")
        bin_prefix = (os.environ.get("SF_PROJECT", "").strip() or "builds")[:20]
        bin_id = f"{bin_prefix}-{folder_name[:24]}-{int(time.time())}".lower().replace("_", "-").replace(" ", "-")
        fb_uploaded: list[Path] = []
        fb_sizes = _file_sizes(failed_files)
        fb_total = sum(fb_sizes)
        fb_done_b = 0
        fb_done_f = 0
        _emit_upload_progress(
            "Filebin",
            done_bytes=0,
            total_bytes=fb_total,
            done_files=0,
            total_files=len(failed_files),
            status="uploading",
        )
        for f, f_size in zip(failed_files, fb_sizes):
            with tempfile.NamedTemporaryFile(prefix="filebin_resp_", suffix=".json", delete=False) as tf:
                tmp_fb = Path(tf.name)
            try:
                cmd = [
                    "curl", "-s", "-X", "POST", "--data-binary", f"@{f}",
                    "-H", f"filename: {f.name}", f"https://filebin.net/{bin_id}/{f.name}", "-o", str(tmp_fb),
                ]
                rc = _run_curl_with_progress(
                    cmd,
                    provider="Filebin",
                    file_path=f,
                    file_size=f_size,
                    completed_bytes=fb_done_b,
                    total_bytes=fb_total,
                    done_files=fb_done_f,
                    total_files=len(failed_files),
                )
                if rc == 0 and tmp_fb.exists():
                    raw_fb = tmp_fb.read_text(encoding="utf-8", errors="replace")
                    if raw_fb and "file" in json.loads(raw_fb):
                        fb_uploaded.append(f)
                        fb_done_b += f_size
                        fb_done_f += 1
                        _emit_upload_progress(
                            "Filebin",
                            done_bytes=fb_done_b,
                            total_bytes=fb_total,
                            done_files=fb_done_f,
                            total_files=len(failed_files),
                            status="done" if fb_done_f == len(failed_files) else "uploading",
                        )
                        print(f"    ✔ Uploaded {f.name} to Filebin bin {bin_id}")
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                print(f">>> [WARN] Filebin fallback exception for {f.name}: {exc}")
            finally:
                tmp_fb.unlink(missing_ok=True)

        if fb_uploaded:
            bin_link = f"https://filebin.net/{bin_id}"
            fb_label = f"{bin_id} ({len(fb_uploaded)} files)" if len(fb_uploaded) > 1 else bin_id
            results.append(("Filebin", fb_label, bin_link))
        else:
            _emit_upload_progress(
                "Filebin",
                done_bytes=fb_done_b,
                total_bytes=fb_total,
                done_files=fb_done_f,
                total_files=len(failed_files),
                status="failed",
            )

    return results

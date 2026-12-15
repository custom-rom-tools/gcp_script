"""Upload providers (SourceForge rsync/sftp, Gofile single-folder, Filebin fallback)."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

from shared.config import get_build_defaults

SF_HOST = "frs.sourceforge.net"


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
            print(">>> [SF KEY] Using SF_KEY from environment")
            return key_file
        except Exception as exc:
            print(f">>> [WARN] Failed to decode base64 SF_KEY: {exc}")
            return None

    candidates: list[Path] = []
    env_key_path = os.environ.get("SF_KEY_PATH", "").strip()
    if env_key_path:
        candidates.append(Path(env_key_path).expanduser())
    candidates.extend((
        Path.home() / ".ssh" / "sf_key",
        Path(get_build_defaults("rom")["disk_mount"]) / "sf_key",
        Path("/tmp/sf_key"),
    ))
    for key_path in candidates:
        if key_path.is_file() and key_path.stat().st_size > 0:
            try:
                key_path.chmod(0o600)
            except OSError:
                pass
            print(f">>> [SF KEY] Using key: {key_path}")
            return key_path

    print(">>> [WARN] SourceForge upload enabled, but sf_key or SF_KEY was not found. Skipping SourceForge.")
    return None


def upload_sf(files: list[Path], remote_subdir: str, key_file: Path | None) -> str | None:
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
        res = subprocess.run(cmd)
        if res.returncode in (-2, -15, 130, 143) or Path("/run/gcp-build-cancel-requested").exists():
            raise KeyboardInterrupt
        if res.returncode == 0:
            url = f"https://sourceforge.net/projects/{sf_project}/files/{clean_sub}/"
            print(f">>> [SF UPLOAD] Success! View at: {url}")
            return url
        print(f">>> [WARN] rsync exited with returncode {res.returncode}")
        return None
    except Exception as exc:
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

    for f in files:
        size_mb = f.stat().st_size / (1024 * 1024)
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

                res = subprocess.run(cmd, timeout=1200)
                if res.returncode in (-2, -15, 130, 143) or Path("/run/gcp-build-cancel-requested").exists():
                    raise KeyboardInterrupt
                if res.returncode == 0 and tmp_resp.exists():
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
                        print(f"    ✔ Uploaded {f.name} into Gofile folder")
                        break
                    print(f">>> [WARN] Gofile API returned status: {resp.get('status')}")
            except Exception as exc:
                if attempt == 2:
                    print(f">>> [WARN] Gofile upload exception for {f.name}: {exc}")
            finally:
                tmp_resp.unlink(missing_ok=True)

        if not file_uploaded:
            failed_files.append(f)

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
        for f in failed_files:
            with tempfile.NamedTemporaryFile(prefix="filebin_resp_", suffix=".json", delete=False) as tf:
                tmp_fb = Path(tf.name)
            try:
                cmd = [
                    "curl", "-s", "-X", "POST", "--data-binary", f"@{f}",
                    "-H", f"filename: {f.name}", f"https://filebin.net/{bin_id}/{f.name}", "-o", str(tmp_fb),
                ]
                res = subprocess.run(cmd, timeout=1200)
                if res.returncode == 0 and tmp_fb.exists():
                    raw_fb = tmp_fb.read_text(encoding="utf-8", errors="replace")
                    if raw_fb and "file" in json.loads(raw_fb):
                        fb_uploaded.append(f)
                        print(f"    ✔ Uploaded {f.name} to Filebin bin {bin_id}")
            except Exception as exc:
                print(f">>> [WARN] Filebin fallback exception for {f.name}: {exc}")
            finally:
                tmp_fb.unlink(missing_ok=True)

        if fb_uploaded:
            bin_link = f"https://filebin.net/{bin_id}"
            print("\n" + "=" * 64)
            print("✅ [FILEBIN SINGLE LINK] Files uploaded to:")
            print(f"   {bin_link}")
            print("=" * 64)
            batch_label = f"{folder_name} ({len(fb_uploaded)} files)" if len(fb_uploaded) > 1 else folder_name
            results.append(("Filebin", batch_label, bin_link))

    return results

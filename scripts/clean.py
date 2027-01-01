#!/usr/bin/env python3
"""
Clean and align Android source projects before repo sync.
1. Clean stale git/repo lock files and unmanaged clones/symlinks.
2. Check every git repo for local changes and revert them.
3. Detach any repo attached to a branch or checked out at the wrong revision.
- NOTE: NEVER touches out/ (intermediate build objects are preserved).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_GIT_FAST_ENV = ("-c", "core.preloadIndex=false", "--no-optional-locks")
_STATIC_UNTRACKED_PREFIXES = (
    "cts",
    "prebuilts/",
    "toolchain/",
    "ndk/",
    "developers/",
    "external/",
)


def kill_stale_processes() -> None:
    """Terminate lingering git network/fetch processes from aborted syncs."""
    try:
        subprocess.run(
            ["pkill", "-9", "-f", "git-remote-http|git-remote-https|git index-pack"],
            capture_output=True,
        )
    except OSError:
        pass


def _resolve_git_dir(repo_dir: Path) -> Path | None:
    """Resolve the real .git directory for a repo worktree (dir, symlink, or gitfile)."""
    git_entry = repo_dir / ".git"
    try:
        if git_entry.is_symlink():
            target = git_entry.resolve()
        elif git_entry.is_file():
            pointer = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if not pointer.startswith("gitdir:"):
                return None
            raw = Path(pointer.partition(":")[2].strip())
            target = (raw if raw.is_absolute() else (repo_dir / raw)).resolve()
        elif git_entry.is_dir():
            target = git_entry.resolve()
        else:
            return None
        return target if target.is_dir() else None
    except OSError:
        return None


def _read_project_list(repo_root: Path) -> list[str]:
    """Return project paths listed in .repo/project.list."""
    plist = repo_root / ".repo" / "project.list"
    if not plist.is_file():
        return []
    try:
        return [line.strip() for line in plist.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()]
    except OSError:
        return []


def is_repo_managed(repo_dir: Path, repo_root: Path) -> bool:
    """Return True if repo_dir is managed by the Android repo tool (.repo)."""
    git_entry = repo_dir / ".git"
    if not git_entry.exists() and not git_entry.is_symlink():
        return False
    if git_entry.is_symlink():
        try:
            return ".repo" in os.readlink(str(git_entry))
        except OSError:
            return False
    if git_entry.is_file():
        try:
            return ".repo" in git_entry.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
    if git_entry.is_dir():
        cfg = git_entry / "config"
        if cfg.is_file():
            try:
                text = cfg.read_text(encoding="utf-8", errors="ignore")
                if '[remote "m"]' in text or ".repo/projects" in text:
                    return True
            except OSError:
                pass
        rel = repo_dir.relative_to(repo_root)
        if (repo_root / ".repo" / "projects" / f"{rel}.git").is_dir():
            return True
    return False


def find_target_repos(repo_root: Path) -> list[Path]:
    """Find local_manifest project paths and git repos under kernel/device/vendor/hardware."""
    found: set[Path] = set()
    lm_dir = repo_root / ".repo" / "local_manifests"
    if lm_dir.is_dir():
        for xml_file in lm_dir.glob("*.xml"):
            try:
                tree = ET.parse(xml_file)
                for proj in tree.getroot().findall("project"):
                    rel_path = proj.attrib.get("path") or proj.attrib.get("name")
                    if rel_path:
                        target = repo_root / rel_path.strip("/")
                        if target.exists() or target.is_symlink():
                            found.add(target)
            except Exception:
                pass

    def _scan_dir(current: Path, depth: int) -> None:
        if depth > 3:
            return
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if not entry.is_symlink() and not entry.is_dir(follow_symlinks=True):
                        continue
                    sub = Path(entry.path)
                    git_entry = sub / ".git"
                    if sub.is_symlink() or git_entry.exists() or git_entry.is_symlink():
                        found.add(sub)
                        continue
                    _scan_dir(sub, depth + 1)
        except OSError:
            pass

    for category in ("kernel", "device", "vendor", "hardware"):
        cat_dir = repo_root / category
        if cat_dir.is_dir() or cat_dir.is_symlink():
            if (cat_dir / ".git").exists() or (cat_dir / ".git").is_symlink() or cat_dir.is_symlink():
                found.add(cat_dir)
            else:
                _scan_dir(cat_dir, 1)

    return sorted(found)


def clean_locks(repo_root: Path) -> None:
    """Remove stale *.lock files and 0-byte index files from .repo and git metadata."""
    print(">>> [CLEAN] Removing stale locks...", flush=True)
    repo_meta = repo_root / ".repo"
    git_dirs: set[Path] = set()

    for rel in _read_project_list(repo_root):
        gd = _resolve_git_dir(repo_root / rel)
        if gd:
            git_dirs.add(gd)

    if not git_dirs:
        for repo_dir in find_target_repos(repo_root):
            gd = _resolve_git_dir(repo_dir)
            if gd:
                git_dirs.add(gd)
        for prefix in ("frameworks/base", "build/make", "build/soong", "system/core", "bootable/recovery"):
            gd = _resolve_git_dir(repo_root / prefix)
            if gd:
                git_dirs.add(gd)

    for extra in (repo_meta / "manifests", repo_meta / "local_manifests", repo_meta / "repo"):
        gd = _resolve_git_dir(extra)
        if gd:
            git_dirs.add(gd)
    if (repo_meta / "manifests.git").is_dir():
        git_dirs.add((repo_meta / "manifests.git").resolve())

    removed = 0
    for git_dir in git_dirs:
        try:
            with os.scandir(git_dir) as entries:
                for entry in entries:
                    if entry.name.endswith(".lock"):
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
                    elif entry.name == "index" and entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_size == 0:
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
            refs_dir = git_dir / "refs"
            if refs_dir.is_dir():
                for root, _, files in os.walk(refs_dir):
                    for name in files:
                        if name.endswith(".lock"):
                            Path(root, name).unlink(missing_ok=True)
                            removed += 1
        except OSError:
            pass

    if repo_meta.is_dir():
        try:
            with os.scandir(repo_meta) as entries:
                for entry in entries:
                    if entry.name.endswith(".lock"):
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
        except OSError:
            pass
    print(f">>> [CLEAN] Removed {removed} lock/index file(s).", flush=True)


def prepare_target_repos(repo_root: Path) -> None:
    """Remove manual symlinks and unmanaged clones under target directories."""
    target_repos = find_target_repos(repo_root)
    if not target_repos:
        return
    print(f">>> [CLEAN] Inspecting {len(target_repos)} target repo(s)...", flush=True)
    for repo_dir in target_repos:
        rel = repo_dir.relative_to(repo_root)
        if repo_dir.is_symlink():
            print(f">>> [CLEAN] Removing symlink: {rel}", flush=True)
            repo_dir.unlink()
        elif not is_repo_managed(repo_dir, repo_root):
            print(f">>> [CLEAN] Removing unmanaged clone: {rel}", flush=True)
            shutil.rmtree(repo_dir, ignore_errors=True)


def _load_manifest_expectations(repo_root: Path) -> dict[str, tuple[str, str]]:
    """Map project relative path -> (remote, revision) from merged repo manifest XML."""
    try:
        res = subprocess.run(
            ["repo", "manifest", "-o", "-"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        root = ET.fromstring(res.stdout)
    except Exception:
        return {}

    default_el = root.find("default")
    default_remote = default_el.attrib.get("remote", "") if default_el is not None else ""
    default_rev = default_el.attrib.get("revision", "") if default_el is not None else ""
    remote_revs = {
        r.attrib["name"]: r.attrib.get("revision", "")
        for r in root.findall("remote")
        if "name" in r.attrib
    }

    expected: dict[str, tuple[str, str]] = {}
    for proj in root.findall("project"):
        rel = (proj.attrib.get("path") or proj.attrib.get("name") or "").strip("/")
        if not rel:
            continue
        remote = proj.attrib.get("remote") or default_remote
        rev = proj.attrib.get("revision") or remote_revs.get(remote, "") or default_rev
        if rev:
            expected[rel] = (remote, rev)
    return expected


def _is_sha40(value: str) -> bool:
    return len(value) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def _lookup_git_ref(git_dir: Path, ref_candidates: list[str]) -> str:
    """Resolve ref names against loose refs and packed-refs without spawning git."""
    for ref in ref_candidates:
        loose = git_dir / ref
        if loose.is_file():
            val = loose.read_text(encoding="utf-8", errors="ignore").strip()
            if _is_sha40(val):
                return val.lower()
    packed = git_dir / "packed-refs"
    if packed.is_file():
        want = set(ref_candidates)
        found_sha = ""
        try:
            for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line or line.startswith("#"):
                    continue
                if line.startswith("^"):
                    # Use peeled commit SHA when preceding line matched an annotated tag.
                    if found_sha and _is_sha40(line[1:].strip()):
                        return line[1:].strip().lower()
                    continue
                if found_sha:
                    return found_sha
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() in want and _is_sha40(parts[0].strip()):
                    found_sha = parts[0].strip().lower()
            if found_sha:
                return found_sha
        except OSError:
            pass
    return ""


def _resolve_expected_commit(repo_dir: Path, git_dir: Path, remote: str, rev: str) -> str:
    """Resolve expected manifest revision to a 40-char commit SHA."""
    if not rev:
        return ""
    if _is_sha40(rev):
        return rev.lower()

    candidates: list[str] = []
    if rev.startswith("refs/tags/"):
        candidates.append(rev)
    elif rev.startswith("refs/heads/"):
        branch = rev[len("refs/heads/"):]
        if remote:
            candidates.append(f"refs/remotes/{remote}/{branch}")
        candidates.append(f"refs/remotes/m/{branch}")
    elif rev.startswith("refs/"):
        candidates.append(rev)
    else:
        if remote:
            candidates.append(f"refs/remotes/{remote}/{rev}")
        candidates.extend([f"refs/remotes/m/{rev}", f"refs/tags/{rev}"])

    sha = _lookup_git_ref(git_dir, candidates)
    if sha:
        return sha

    # Fallback to git rev-parse only when direct metadata lookup misses.
    for ref in candidates:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0:
            return res.stdout.strip().lower()
    return ""


def _run_git(repo_dir: Path, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *_GIT_FAST_ENV, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _log_git_failure(
    repo_dir: Path,
    action: str,
    result: subprocess.CompletedProcess[str] | None = None,
    error: Exception | None = None,
) -> None:
    detail = str(error) if error else ""
    if result is not None:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
    if len(detail) > 500:
        detail = detail[:497] + "..."
    print(f">>> [CLEAN] ERROR {repo_dir}: {action} failed: {detail}", flush=True)


def _check_and_fix_repo(
    repo_dir: Path,
    repo_root: Path,
    expected_spec: tuple[str, str] | None,
    *,
    status_timeout: int = 300,
) -> tuple[bool, bool, str | None]:
    """Check one repo for local changes and attached/wrong branch; fix in place if needed.
    Returns (changed, ok, rel_path).
    """
    rel = str(repo_dir.relative_to(repo_root))
    git_dir = _resolve_git_dir(repo_dir)
    if not git_dir:
        _log_git_failure(repo_dir, "resolve .git", error=OSError("missing Git directory"))
        return False, False, rel

    try:
        head_raw = (git_dir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        _log_git_failure(repo_dir, "read HEAD", error=exc)
        return False, False, rel

    attached = head_raw.startswith("ref:")
    current_sha = head_raw.lower() if _is_sha40(head_raw) else ""
    if attached:
        ref_name = head_raw[4:].strip()
        current_sha = _lookup_git_ref(git_dir, [ref_name])

    expected_sha = ""
    if expected_spec:
        expected_sha = _resolve_expected_commit(repo_dir, git_dir, expected_spec[0], expected_spec[1])

    wrong_revision = bool(expected_sha and current_sha != expected_sha)

    status_args = ["status", "--porcelain"]
    if rel == "cts" or rel.startswith(_STATIC_UNTRACKED_PREFIXES):
        # Avoid crawling hundreds of thousands of static prebuilt/CTS subdirs; tracked edits still show.
        status_args.append("-uno")

    try:
        st = _run_git(repo_dir, status_args, timeout=status_timeout)
    except OSError as exc:
        _log_git_failure(repo_dir, "git status", error=exc)
        return False, False, rel
    if st.returncode != 0:
        _log_git_failure(repo_dir, "git status", result=st)
        return False, False, rel

    dirty = bool(st.stdout.strip())
    if not dirty and not attached and not wrong_revision:
        return False, True, None

    try:
        if dirty:
            reset = _run_git(repo_dir, ["reset", "--hard", "HEAD"])
            if reset.returncode != 0:
                _log_git_failure(repo_dir, "git reset --hard HEAD", result=reset)
                return True, False, rel
            clean = _run_git(repo_dir, ["clean", "-fd"])
            if clean.returncode != 0:
                _log_git_failure(repo_dir, "git clean -fd", result=clean)
                return True, False, rel

        if attached or wrong_revision:
            target = expected_sha or current_sha
            if not target:
                rev = _run_git(repo_dir, ["rev-parse", "--verify", "HEAD^{commit}"], timeout=15)
                if rev.returncode != 0 or not rev.stdout.strip():
                    _log_git_failure(repo_dir, "resolve HEAD", result=rev)
                    return True, False, rel
                target = rev.stdout.strip().lower()
            checkout = _run_git(repo_dir, ["checkout", "--force", "--detach", target])
            if checkout.returncode != 0:
                _log_git_failure(repo_dir, f"git checkout --force --detach {target}", result=checkout)
                return True, False, rel
    except (subprocess.TimeoutExpired, OSError) as exc:
        _log_git_failure(repo_dir, "git cleanup operation", error=exc)
        return True, False, rel

    return True, True, rel


def reset_all_dirty_repos(repo_root: Path) -> bool:
    """Check all git repos in parallel and revert local changes / detach misaligned branches."""
    project_paths = _read_project_list(repo_root)
    if project_paths:
        repos = [repo_root / p for p in project_paths if (repo_root / p / ".git").exists() or (repo_root / p / ".git").is_symlink()]
    else:
        repos = [r for r in find_target_repos(repo_root) if (r / ".git").exists() or (r / ".git").is_symlink()]
        for prefix in ("frameworks/base", "build/make", "build/soong", "system/core", "bootable/recovery"):
            p = repo_root / prefix
            if (p / ".git").exists() or (p / ".git").is_symlink():
                repos.append(p)
        repos = list(dict.fromkeys(repos))

    if not repos:
        return True

    expectations = _load_manifest_expectations(repo_root)
    # Keep concurrency bounded (<= 8) with preloadIndex disabled so disk I/O stays smooth on large trees.
    workers = min(8, max(2, os.cpu_count() or 4))
    started = time.monotonic()
    print(f">>> [CLEAN] Checking {len(repos)} repos ({workers} workers)...", flush=True)

    normalized: list[str] = []
    failed: list[str] = []
    timed_out: list[Path] = []
    total = len(repos)
    step = max(1, min(100, total // 20))
    is_tty = sys.stdout.isatty()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _check_and_fix_repo,
                repo_dir,
                repo_root,
                expectations.get(str(repo_dir.relative_to(repo_root))),
            ): repo_dir
            for repo_dir in repos
        }
        for done, fut in enumerate(as_completed(futures), start=1):
            try:
                changed, ok, rel = fut.result()
            except subprocess.TimeoutExpired as exc:
                # Only read-only probes propagate timeouts. Never repeat a
                # timed-out reset, clean or checkout.
                repo_dir = futures[fut]
                print(f">>> [CLEAN] {repo_dir}: {exc}. Retrying after parallel checks.", flush=True)
                timed_out.append(repo_dir)
                continue
            except OSError as exc:
                _log_git_failure(futures[fut], "inspect Git metadata", error=exc)
                failed.append(str(futures[fut].relative_to(repo_root)))
                continue
            if not ok and rel:
                failed.append(rel)
            elif changed and rel:
                normalized.append(rel)
            if done % step == 0 or done == total:
                if is_tty:
                    print(f"\r>>> [CLEAN] Checked {done}/{total} repositories...", end="", flush=True)
                else:
                    print(f">>> [CLEAN] Checked {done}/{total} repositories...", flush=True)

    if is_tty:
        print("", flush=True)
    # Cold, large trees on the shared build disk can saturate I/O during
    # the parallel pass. Give each slow probe one attempt on its own.
    for repo_dir in timed_out:
        rel = str(repo_dir.relative_to(repo_root))
        print(f">>> [CLEAN] Retrying {rel} alone...", flush=True)
        try:
            changed, ok, _ = _check_and_fix_repo(
                repo_dir, repo_root, expectations.get(rel), status_timeout=900
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            _log_git_failure(repo_dir, "inspect Git metadata", error=exc)
            failed.append(rel)
            continue
        if not ok:
            failed.append(rel)
        elif changed:
            normalized.append(rel)
    if normalized:
        print(f">>> [CLEAN] Reset {len(normalized)} repo(s):")
        for rel in sorted(normalized):
            print(f"    - {rel}")
    if failed:
        print(f">>> [WARN] Failed {len(failed)} repo(s):")
        for rel in sorted(failed):
            print(f"    - {rel}")
    print(f">>> [CLEAN] Checked in {time.monotonic() - started:.1f}s.", flush=True)
    return not failed


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean repo locks, revert local changes, and detach branches")
    parser.add_argument("path", nargs="?", default=".", help="Root directory of repo source tree")
    parser.add_argument("--clean-trees", action="store_true", help="Clean trees flag")
    parser.add_argument("--target", default="", help="Target type")
    parser.add_argument("--device", "--dev", dest="device", default="", help="Device name")
    args, _ = parser.parse_known_args()

    repo_root = Path(args.path).resolve()
    print(f"=== Cleaning {repo_root} ===", flush=True)
    kill_stale_processes()
    clean_locks(repo_root)
    prepare_target_repos(repo_root)
    if not reset_all_dirty_repos(repo_root):
        return 1
    print("=== Clean done (out/ kept) ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

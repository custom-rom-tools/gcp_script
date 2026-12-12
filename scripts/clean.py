#!/usr/bin/env python3
"""
Clean and align Android source projects before repo sync.
- Kills orphaned git network processes from aborted syncs.
- Cleans stale lock files (*.lock, index.lock, HEAD.lock) and 0-byte .git/index files.
- Removes unmanaged/manual clones under configured workspaces.
- Resets local changes and detaches projects at active manifest revisions.
- NOTE: NEVER touches out/ (intermediate build objects are 100% preserved).
"""

from __future__ import annotations

import argparse
import os
import signal
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def kill_stale_processes() -> None:
    """Terminate lingering git network/fetch processes from aborted syncs."""
    try:
        subprocess.run(
            ["pkill", "-9", "-f", "git-remote-http|git-remote-https|git index-pack"],
            capture_output=True,
        )
    except Exception:
        pass


def clean_locks(repo_root: Path) -> None:
    """Remove stale lock files from Git metadata without traversing source/object trees."""
    print(">>> Cleaning stale git & repo lock files...")
    repo_meta = repo_root / ".repo"
    git_dirs: set[Path] = set()

    def add_git_dir(repo_dir: Path) -> None:
        git_entry = repo_dir / ".git"
        try:
            if git_entry.is_symlink():
                git_dir = git_entry.resolve()
            elif git_entry.is_file():
                pointer = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
                if not pointer.startswith("gitdir:"):
                    return
                git_dir = Path(pointer.partition(":")[2].strip())
                if not git_dir.is_absolute():
                    git_dir = repo_dir / git_dir
                git_dir = git_dir.resolve()
            elif git_entry.is_dir():
                git_dir = git_entry.resolve()
            else:
                return
            if git_dir.is_dir():
                git_dirs.add(git_dir)
        except OSError as exc:
            print(f">>> [WARN] Could not inspect Git metadata at {git_entry}: {exc}", flush=True)

    project_list = repo_meta / "project.list"
    if project_list.is_file():
        try:
            for line in project_list.read_text(encoding="utf-8", errors="ignore").splitlines():
                project = line.strip()
                if project:
                    add_git_dir(repo_root / project)
        except OSError as exc:
            print(f">>> [WARN] Could not read {project_list}: {exc}", flush=True)
    else:
        for repo_dir in find_target_repos(repo_root):
            add_git_dir(repo_dir)
        for project in ("frameworks/base", "build/make", "build/soong", "system/core", "bootable/recovery"):
            add_git_dir(repo_root / project)

    for repo_dir in (repo_meta / "manifests", repo_meta / "local_manifests", repo_meta / "repo"):
        add_git_dir(repo_dir)
    for git_dir in (repo_meta / "manifests.git",):
        if git_dir.is_dir():
            git_dirs.add(git_dir.resolve())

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
        except OSError as exc:
            print(f">>> [WARN] Could not clean Git metadata at {git_dir}: {exc}", flush=True)

    if repo_meta.is_dir():
        try:
            with os.scandir(repo_meta) as entries:
                for entry in entries:
                    if entry.name.endswith(".lock"):
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
        except OSError as exc:
            print(f">>> [WARN] Could not inspect {repo_meta}: {exc}", flush=True)
    print(f">>> Removed {removed} stale Git lock/index file(s).", flush=True)


def is_repo_managed(repo_dir: Path, repo_root: Path) -> bool:
    """Check if a project directory is managed by android repo tool (connected to .repo)."""
    git_entry = repo_dir / ".git"
    if not git_entry.exists() and not git_entry.is_symlink():
        return False

    # Symlink pointing into .repo/projects
    if git_entry.is_symlink():
        try:
            return ".repo" in os.readlink(str(git_entry))
        except OSError:
            return False

    # Gitfile (worktree pointer) containing gitdir: .../.repo/...
    if git_entry.is_file():
        try:
            return ".repo" in git_entry.read_text(errors="ignore")
        except Exception:
            return False

    # Standalone .git directory: check config or matching .repo/projects directory
    if git_entry.is_dir():
        cfg = git_entry / "config"
        if cfg.is_file():
            try:
                content = cfg.read_text(errors="ignore")
                if '[remote "m"]' in content or ".repo/projects" in content:
                    return True
            except Exception:
                pass
        rel = repo_dir.relative_to(repo_root)
        if (repo_root / ".repo" / "projects" / f"{rel}.git").is_dir():
            return True

    return False


def find_target_repos(repo_root: Path) -> list[Path]:
    """Find device, vendor, kernel, hardware repos and local_manifest paths."""
    found: set[Path] = set()

    # 1. Projects declared in .repo/local_manifests
    lm_dir = repo_root / ".repo" / "local_manifests"
    if lm_dir.is_dir():
        for xml_file in lm_dir.glob("*.xml"):
            try:
                tree = ET.parse(xml_file)
                for p in tree.getroot().findall("project"):
                    path = p.attrib.get("path") or p.attrib.get("name")
                    if path:
                        target = repo_root / path.strip("/")
                        if target.exists():
                            found.add(target)
            except Exception:
                pass

    # 2. Inspect kernel, device, vendor, hardware (up to depth 3)
    for category in ["kernel", "device", "vendor", "hardware"]:
        cat_dir = repo_root / category
        if not cat_dir.is_dir():
            continue
        for root, dirs, _ in os.walk(str(cat_dir)):
            rel_parts = Path(root).relative_to(repo_root).parts
            if len(rel_parts) > 3:
                dirs.clear()
                continue
            git_path = Path(root) / ".git"
            if git_path.exists() or git_path.is_symlink():
                found.add(Path(root))
                dirs.clear()

    return sorted(found)


def _git(repo_dir: Path, args: list[str], timeout: int = 300) -> bool:
    """Run one git command in a repository without ever blocking the cleanup forever."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            timeout=timeout,
        )
        return res.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def prepare_target_repos(repo_root: Path) -> None:
    """Remove unmanaged target clones before processing manifest projects."""
    target_repos = find_target_repos(repo_root)
    if not target_repos:
        return

    print(f">>> Inspecting {len(target_repos)} target repositories...", flush=True)
    for repo_dir in target_repos:
        rel = repo_dir.relative_to(repo_root)

        if repo_dir.is_symlink():
            print(f">>> Removing manual symlink: {rel}")
            repo_dir.unlink()
            continue

        if not is_repo_managed(repo_dir, repo_root):
            print(f">>> Removing manual/unmanaged clone: {rel}")
            shutil.rmtree(repo_dir, ignore_errors=True)
            continue


def _inspect_manifest_projects(
    repo_root: Path,
    workers: int,
    project_paths: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Inspect manifest projects in bounded batches so one slow project cannot time out all results."""
    shell_script = (
        'status=$(git status --porcelain=v2 --branch --no-renames 2>/dev/null); status_rc=$?; '
        'head=; branch=; dirty=0; '
        'while IFS= read -r line; do '
        'case "$line" in '
        '"# branch.oid "*) head=${line#\\# branch.oid } ;; '
        '"# branch.head "*) branch=${line#\\# branch.head } ;; '
        "'#'*) ;; *) dirty=1 ;; "
        'esac; done <<EOF_STATUS\n$status\nEOF_STATUS\n'
        'expected=$(git rev-parse --verify "${REPO_LREV}^{commit}" 2>/dev/null || true); '
        'printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n" '
        '"$REPO_PATH" "$expected" "$head" "$branch" "$dirty" "$status_rc"'
    )
    states: dict[str, dict[str, str]] = {}

    def parse_output(output: str) -> None:
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) == 6 and parts[0]:
                states[parts[0]] = {
                    "expected": parts[1],
                    "head": parts[2],
                    "branch": parts[3],
                    "dirty": parts[4],
                    "status_rc": parts[5],
                }

    def inspect_batch(paths: list[str]) -> None:
        command = ["repo", "forall", *paths, "-j", str(workers), "-c", shell_script]
        try:
            process = subprocess.Popen(
                command,
                cwd=repo_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            print(f">>> [ERROR] Could not run repo forall: {exc}", flush=True)
            return

        def terminate_group() -> None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()

        try:
            stdout, stderr = process.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            terminate_group()
            if len(paths) == 1:
                print(
                    f">>> [ERROR] Timed out inspecting repository {paths[0]} after 120 seconds.",
                    flush=True,
                )
                return
            midpoint = len(paths) // 2
            print(
                f">>> [WARN] Repository batch timed out ({len(paths)} projects); retrying in smaller batches.",
                flush=True,
            )
            inspect_batch(paths[:midpoint])
            inspect_batch(paths[midpoint:])
            return
        except BaseException:
            terminate_group()
            raise

        parse_output(stdout or "")
        if process.returncode != 0:
            detail = (stderr or stdout).strip()
            print(f">>> [ERROR] Could not inspect a batch of {len(paths)} manifest projects.", flush=True)
            if detail:
                print(detail[-1000:], flush=True)

    paths = project_paths or []
    if not paths:
        command = ["repo", "forall", "-j", str(workers), "-c", shell_script]
        try:
            result = subprocess.run(
                command, cwd=repo_root, capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f">>> [ERROR] Could not read project revisions from repo manifest: {exc}", flush=True)
            return {}
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            print(">>> [ERROR] Could not inspect projects through the active repo manifest.", flush=True)
            if detail:
                print(detail[-2000:], flush=True)
            return {}
        parse_output(result.stdout or "")
        return states

    batch_size = 100
    batches = [paths[i:i + batch_size] for i in range(0, len(paths), batch_size)]
    for index, batch in enumerate(batches, start=1):
        print(f">>> [CLEAN] Inspecting repository batch {index}/{len(batches)}...", flush=True)
        inspect_batch(batch)
    return states


def _normalize_repo(
    repo_dir: Path,
    repo_root: Path,
    *,
    expected: str,
    dirty: bool,
    attached: bool,
    wrong_revision: bool,
) -> tuple[str | None, str | None]:
    """Reset local changes if present, then detach the project at its manifest revision."""
    rel = str(repo_dir.relative_to(repo_root))
    try:
        if dirty:
            if not _git(repo_dir, ["reset", "--hard", "HEAD"]):
                return None, rel
            # Remove untracked patch leftovers but retain ignored build outputs.
            if not _git(repo_dir, ["clean", "-fd"]):
                return None, rel

        if attached or wrong_revision:
            if not _git(repo_dir, ["checkout", "--force", "--detach", expected]):
                return None, rel
        return rel, None
    except OSError:
        return None, rel


def reset_all_dirty_repos(repo_root: Path) -> bool:
    """Inspect all synced projects once, normalizing only dirty or misaligned repos."""
    repos: list[Path] = []

    plist = repo_root / ".repo" / "project.list"
    if plist.is_file():
        try:
            for line in plist.read_text(encoding="utf-8", errors="ignore").splitlines():
                proj = line.strip()
                if proj:
                    p = repo_root / proj
                    if (p / ".git").exists() or (p / ".git").is_file():
                        repos.append(p)
        except Exception:
            pass

    # Fall back to discovered target/core trees only when repo has no project list.
    if not repos and not plist.is_file():
        repos = [
            repo for repo in find_target_repos(repo_root)
            if (repo / ".git").exists() or (repo / ".git").is_file()
        ]
        for prefix in ["frameworks/base", "build/make", "build/soong", "system/core", "bootable/recovery"]:
            p = repo_root / prefix
            if (p / ".git").exists() or (p / ".git").is_file():
                repos.append(p)
        repos = list(dict.fromkeys(repos))

    if not repos:
        return True

    workers = min(16, max(4, (os.cpu_count() or 4) * 2))
    print(
        f">>> [CLEAN] Checking {len(repos)} repositories in batches "
        f"({workers} workers; comparing against manifest revisions)...",
        flush=True,
    )
    project_paths = [str(repo.relative_to(repo_root)) for repo in repos]
    states = _inspect_manifest_projects(repo_root, workers, project_paths)
    if not states:
        return False

    tasks: list[tuple[Path, str, bool, bool, bool]] = []
    failed_list: list[str] = []
    for repo_dir in repos:
        rel = str(repo_dir.relative_to(repo_root))
        state = states.get(rel)
        if not state or state["status_rc"] != "0" or not state["expected"] or not state["head"]:
            failed_list.append(rel)
            continue
        dirty = state["dirty"] == "1"
        attached = state["branch"] not in ("", "(detached)")
        wrong_revision = state["head"] != state["expected"]
        if dirty or attached or wrong_revision:
            tasks.append((repo_dir, state["expected"], dirty, attached, wrong_revision))

    started = time.monotonic()
    normalized_list: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                _normalize_repo, repo_dir, repo_root,
                expected=expected, dirty=dirty, attached=attached, wrong_revision=wrong_revision,
            )
            for repo_dir, expected, dirty, attached, wrong_revision in tasks
        ]
        for done, fut in enumerate(as_completed(futures), start=1):
            rel, failed = fut.result()
            if rel:
                normalized_list.append(rel)
            if failed:
                failed_list.append(failed)
            if done % 100 == 0 or done == len(tasks):
                print(
                    f"\r>>> [CLEAN] Normalized {done}/{len(tasks)} changed repositories...",
                    end="",
                    flush=True,
                )

    if normalized_list:
        print(f">>> [CLEAN] Normalized {len(normalized_list)} dirty or misaligned repositories:")
        for r in sorted(normalized_list):
            print(f"    - {r}")
    if failed_list:
        print(f">>> [WARNING] Could not verify/reset {len(failed_list)} repositories:")
        for r in sorted(failed_list):
            print(f"    - {r}")
    print(f"\r>>> [CLEAN] Repository check completed in {time.monotonic() - started:.1f}s.          ", flush=True)
    return not failed_list



def main() -> int:
    parser = argparse.ArgumentParser(description="Clean repo locks and reset manual repos")
    parser.add_argument("path", nargs="?", default=".", help="Root directory of repo source tree")
    parser.add_argument("--clean-trees", action="store_true", help="Clean trees flag")
    parser.add_argument("--target", default="", help="Target type")
    parser.add_argument("--device", "--dev", dest="device", default="", help="Device name")
    args, _ = parser.parse_known_args()

    repo_root = Path(args.path).resolve()
    print(f"=== Starting Source Workspace Cleanup in {repo_root} ===")
    kill_stale_processes()
    clean_locks(repo_root)
    prepare_target_repos(repo_root)
    if not reset_all_dirty_repos(repo_root):
        return 1
    print("=== Cleanup Complete (out/ directory preserved) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())

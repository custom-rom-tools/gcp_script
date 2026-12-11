#!/usr/bin/env python3
"""
Clean and align Android source projects before repo sync.
- Kills orphaned git network processes from aborted syncs.
- Cleans stale lock files (*.lock, index.lock, HEAD.lock) and 0-byte .git/index files.
- Removes unmanaged/manual clones under configured workspaces.
- Resets local changes and detaches projects at active manifest revisions.
- NOTE: NEVER touches out/ (intermediate build objects are 100% preserved).
"""

import argparse
import os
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
    """Find and remove stale git/repo lock files and zero-byte corrupted index files."""
    print(">>> Cleaning stale git & repo lock files...")

    # 1. Clean locks inside .repo
    repo_meta = repo_root / ".repo"
    if repo_meta.is_dir():
        subprocess.run(["find", str(repo_meta), "-name", "*.lock", "-delete"], capture_output=True)
        subprocess.run(["find", str(repo_meta), "-path", "*/.git/index", "-size", "0c", "-delete"], capture_output=True)

    # 2. Clean locks across source trees (excludes out/)
    for folder in ["device", "vendor", "kernel", "hardware", "build", "bootable"]:
        target_dir = repo_root / folder
        if target_dir.is_dir():
            subprocess.run(
                ["find", str(target_dir), "(", "-name", "index.lock", "-o", "-name", "HEAD.lock", "-o", "-name", "config.lock", ")", "-delete"],
                capture_output=True,
            )
            subprocess.run(
                ["find", str(target_dir), "-path", "*/.git/index", "-size", "0c", "-delete"],
                capture_output=True,
            )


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


def _inspect_manifest_projects(repo_root: Path, workers: int) -> dict[str, dict[str, str]]:
    """Read each project's manifest target and Git state in one parallel repo-tool pass."""
    shell_script = (
        'status=$(git status --porcelain=v2 --branch 2>/dev/null); status_rc=$?; '
        'head=$(printf "%s\\n" "$status" | sed -n "s/^# branch.oid //p" | head -n 1); '
        'branch=$(printf "%s\\n" "$status" | sed -n "s/^# branch.head //p" | head -n 1); '
        'expected=$(git rev-parse --verify "${REPO_LREV}^{commit}" 2>/dev/null || true); '
        'if [ -n "$status" ]; then '
        'dirty=$(printf "%s\\n" "$status" | awk \'substr($0,1,1)!="#" {found=1} END {print found+0}\'); '
        'else dirty=0; fi; '
        'printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n" '
        '"$REPO_PATH" "$expected" "$head" "$branch" "$dirty" "$status_rc"'
    )
    command = [
        "repo", "forall", "-j", str(workers), "-c", shell_script,
    ]
    try:
        result = subprocess.run(
            command, cwd=repo_root, capture_output=True, text=True, timeout=120,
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

    states: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 6 and parts[0]:
            states[parts[0]] = {
                "expected": parts[1],
                "head": parts[2],
                "branch": parts[3],
                "dirty": parts[4],
                "status_rc": parts[5],
            }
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

    workers = min(32, max(12, (os.cpu_count() or 4) * 2))
    print(
        f">>> [CLEAN] Checking {len(repos)} repositories in one pass "
        f"({workers} workers; comparing against manifest revisions)...",
        flush=True,
    )
    states = _inspect_manifest_projects(repo_root, workers)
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

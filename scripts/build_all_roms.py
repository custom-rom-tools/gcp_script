#!/usr/bin/env python3
"""
Sequential Multi-ROM Batch Builder (scripts/build_all_roms.py)

Builds each configured ROM for all devices 1-by-1:
  - Builds Evolution X for all devices -> if success, wipes disk; if failed, archives log and continues.
  - Builds LineageOS for all devices -> if success, wipes disk; if failed, archives log and continues.
  - Builds remaining configured ROMs for target Android version (16 or 17).
  - Displays batch summary report with all upload links across all ROMs.

Usage:
  python3 scripts/build_all_roms.py --ver 16 [--dev all|DEVICE] [--variant userdebug] [--sf] [--no-sf] [--gofile] [--no-gofile] [--no-shutdown]
  python3 scripts/build_all_roms.py --ver 17 [--dev all|DEVICE] [--variant userdebug]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Add script directory to sys.path
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build import main as build_main


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sequential Multi-ROM Batch Builder (All ROMs for All Devices)"
    )
    parser.add_argument(
        "--rom", "--roms",
        default="all",
        help="Target ROMs: 'all' or comma-separated list e.g. 'evolution,lineage' (default: all)",
    )
    parser.add_argument(
        "--ver", "--version",
        default="16",
        choices=["16", "17"],
        help="Target Android version (16 or 17, default: 16)",
    )
    parser.add_argument(
        "--dev", "--device",
        default="all",
        help="Target device code (RMX2170, RMX2061, RMX3081) or 'all' (default: all)",
    )
    parser.add_argument(
        "--variant", "--type",
        default="userdebug",
        help="Build variant: userdebug, user, eng (default: userdebug)",
    )
    parser.add_argument("--sf", action="store_true", help="Upload release to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Skip SourceForge upload")
    parser.add_argument("--gofile", action="store_true", help="Upload release to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true", help="Skip Gofile.io upload")
    parser.add_argument("--no-shutdown", action="store_true", help="Do not power off VM at the end")
    parser.add_argument("--dry-run", "--validate", action="store_true", help="Validate configs without compiling")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    forwarded = ["--rom", args.rom, "--ver", str(args.ver), "--dev", args.dev, "--variant", args.variant]
    if args.sf:
        forwarded.append("--sf")
    if args.no_sf:
        forwarded.append("--no-sf")
    if args.gofile:
        forwarded.append("--gofile")
    if args.no_gofile:
        forwarded.append("--no-gofile")
    if args.no_shutdown:
        forwarded.append("--no-shutdown")
    if args.dry_run:
        forwarded.append("--dry-run")
    return build_main(forwarded)


if __name__ == "__main__":
    sys.exit(main())

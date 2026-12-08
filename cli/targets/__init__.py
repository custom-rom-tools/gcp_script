"""Per-target build domain registry separating Android, Port ROM, Linux, Kernel, and Recovery."""

from __future__ import annotations

import argparse

from shared.config import env_truthy

from cli.targets import android, kernel, linux, port_rom, recovery

TARGET_MODULES = {
    "rom": android,
    "port_rom": port_rom,
    "linux": linux,
    "kernel": kernel,
    "recovery": recovery,
}

_TARGET_ALIASES = {
    "port-rom": "port_rom",
}

DOWNLOAD_SPECS: dict[str, dict] = {"log": {"label": "Build Log"}}
for _mod in TARGET_MODULES.values():
    DOWNLOAD_SPECS.update(getattr(_mod, "DOWNLOAD_SPECS", {}))

ARTIFACT_NAMES: dict[str, str] = {k: v["label"] for k, v in DOWNLOAD_SPECS.items()}


def add_upload_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sf", action="store_true", default=None, help="Upload to SourceForge")
    parser.add_argument("--no-sf", action="store_true", help="Do not upload to SourceForge")
    parser.add_argument("--gofile", action="store_true", default=None, help="Upload to Gofile.io")
    parser.add_argument("--no-gofile", action="store_true", help="Do not upload to Gofile.io")
    parser.add_argument("--shutdown", action="store_true", default=None, help="Power off VM when done")
    parser.add_argument("--no-shutdown", action="store_true", help="Keep VM alive when done")
    parser.add_argument("--format", action="store_true", help="Wipe and format disk before starting")
    parser.add_argument("--detach", action="store_true", help="Launch build without attaching live tmux")


def dispatch_options(args: argparse.Namespace) -> dict:
    sf_default = env_truthy("DEFAULT_SF_UPLOAD", False)
    gofile_default = env_truthy("DEFAULT_GOFILE_UPLOAD", True)
    shutdown_default = env_truthy("DEFAULT_AUTO_SHUTDOWN", True)
    return {
        "sf_upload": False if args.no_sf else (True if args.sf else sf_default),
        "gofile_upload": False if args.no_gofile else (True if args.gofile else gofile_default),
        "auto_shutdown": False if args.no_shutdown else (True if args.shutdown else shutdown_default),
        "format_disk": bool(args.format),
        "attach_live": not bool(args.detach),
    }


def resolve_runner_spec(target_type: str, vm: dict, **kwargs) -> dict:
    key = _TARGET_ALIASES.get(target_type, target_type)
    mod = TARGET_MODULES.get(key) or android
    return mod.runner_spec(vm, **kwargs)


def get_download_spec(artifact_type: str) -> dict:
    key = _TARGET_ALIASES.get(artifact_type, artifact_type)
    return DOWNLOAD_SPECS.get(artifact_type) or DOWNLOAD_SPECS.get(key) or DOWNLOAD_SPECS["rom"]


def dispatch_cli_target(command: str, vm: dict) -> bool:
    """Handle target-specific headless CLI subcommands cleanly via each target module."""
    for mod in TARGET_MODULES.values():
        if command in getattr(mod, "CLI_COMMANDS", ()):
            forced_cmds = getattr(mod, "FORCED_COMMANDS", ())
            if forced_cmds:
                mod.run_cli(vm, add_upload_args, dispatch_options, command if command in forced_cmds else "")
            else:
                mod.run_cli(vm, add_upload_args, dispatch_options)
            return True
    return False

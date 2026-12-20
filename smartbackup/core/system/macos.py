"""macOS specifics: drives under /Volumes, Finder, diskutil, iCloud placeholders."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

from .common import DriveInfo

NAME = "macos"
FILE_MANAGER = "Finder"
PRIVACY_HINT = (
    "macOS privacy protection blocked access. Open System Settings > Privacy & Security > "
    "Full Disk Access and enable it for Smart Backup Manager (or your terminal when using the CLI)."
)
SF_DATALESS = 0x40000000  # iCloud "optimise storage" file whose contents are not on this Mac

_MOUNT_LINE = re.compile(r"^(?P<device>.+?) on (?P<mount>/.*?) \((?P<opts>[^)]*)\)$")


def computer_name() -> str:
    try:
        out = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return socket.gethostname().split(".")[0]


def app_data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "SmartBackup"


def _mount_table() -> List[Dict[str, object]]:
    try:
        out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    entries = []
    for line in out.splitlines():
        m = _MOUNT_LINE.match(line.strip())
        if not m:
            continue
        opts = [o.strip() for o in m.group("opts").split(",")]
        entries.append({"mount": m.group("mount"), "fs_type": opts[0] if opts else "", "opts": opts[1:]})
    return entries


def list_drives() -> List[DriveInfo]:
    """Volumes under /Volumes a user would pick: not the startup disk, not hidden mounts."""
    drives = []
    root_real = os.path.realpath("/")
    for e in _mount_table():
        mount = str(e["mount"])
        if not mount.startswith("/Volumes/") or "nobrowse" in e["opts"]:
            continue
        if os.path.realpath(mount) == root_real:
            continue
        try:
            usage = shutil.disk_usage(mount)
        except OSError:
            continue
        drives.append(DriveInfo(
            name=os.path.basename(mount), path=mount, fs_type=str(e["fs_type"]),
            total_bytes=usage.total, free_bytes=usage.free,
            writable="read-only" not in e["opts"] and os.access(mount, os.W_OK),
        ))
    return sorted(drives, key=lambda d: d.name.lower())


def filesystem_type(path: str) -> Optional[str]:
    real = os.path.realpath(path)
    best, best_len = None, -1
    for e in _mount_table():
        mount = str(e["mount"])
        if (real == mount or real.startswith(mount.rstrip("/") + "/")) and len(mount) > best_len:
            best, best_len = str(e["fs_type"]), len(mount)
    return best


def reveal(path: str) -> None:
    """Show the item selected in a Finder window."""
    subprocess.run(["/usr/bin/open", "-R", path], check=True, timeout=10)


def eject(path: str) -> None:
    out = subprocess.run(["/usr/sbin/diskutil", "eject", path], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise OSError((out.stderr or out.stdout).strip() or "Eject failed")


def is_cloud_placeholder_name(name: str) -> bool:
    """Older iCloud Drive keeps hidden ".Name.ext.icloud" stubs for files not downloaded."""
    return name.startswith(".") and name.endswith(".icloud") and len(name) > len(".icloud") + 1


def is_cloud_placeholder_stat(st: os.stat_result) -> bool:
    """Newer macOS marks iCloud files not downloaded as dataless; reading one would download it."""
    return bool(getattr(st, "st_flags", 0) & SF_DATALESS)


def change_time_ns(path: str, st: os.stat_result) -> int:
    """The file's change time (st_ctime: moves on any edit or metadata change)."""
    return st.st_ctime_ns

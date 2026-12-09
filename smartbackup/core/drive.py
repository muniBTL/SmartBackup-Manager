"""Drives: free space, availability, case sensitivity. Listing and format come from core.system."""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Dict, Optional

from .config import BackupPaths, read_backup_id
from .system import CROSS_PLATFORM_FORMATS, DriveInfo, filesystem_type, list_drives  # noqa: F401


def disk_space(path: str) -> Dict[str, int]:
    usage = shutil.disk_usage(path)
    return {"total_bytes": usage.total, "free_bytes": usage.free}


def is_available(destination: Optional[str]) -> bool:
    return bool(destination) and os.path.isdir(destination) and os.access(destination, os.W_OK)


def find_backup_drive(backup_id: str) -> Optional[str]:
    """The connected drive holding the backup with this id, wherever it is mounted
    (macOS adds " 1" to a volume's name after an unclean eject; Windows may change its letter)."""
    for d in list_drives():
        if read_backup_id(BackupPaths.for_destination(d.path)) == backup_id:
            return d.path
    return None


def is_cross_platform(fs_type: Optional[str]) -> bool:
    return (fs_type or "").lower() in CROSS_PLATFORM_FORMATS


def format_note(fs_type: Optional[str]) -> Optional[str]:
    """A warning when the drive cannot be used by both a Mac and a Windows PC, else None."""
    if not fs_type or is_cross_platform(fs_type):
        return None
    if fs_type.lower() in ("apfs", "hfs"):
        return (f"This drive is {fs_type.upper()}, which Windows cannot read. "
                "Reformat it as exFAT to use the backup on both Mac and Windows.")
    if fs_type.lower() == "ntfs":
        return "This drive is NTFS, which a Mac can read but not write. Reformat it as exFAT to back up from a Mac."
    return f"This drive is {fs_type}. exFAT is recommended so both Mac and Windows can use it."


def is_case_sensitive(directory: os.PathLike) -> bool:
    """Probe by creating a lowercase file and looking for its uppercase name."""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    probe = d / f".sbm-case-{uuid.uuid4().hex}"
    probe.write_bytes(b"")
    try:
        return not (d / probe.name.upper()).exists()
    finally:
        try:
            probe.unlink()
        except OSError:
            pass

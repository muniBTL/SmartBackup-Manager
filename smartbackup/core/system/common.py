"""Types shared by the Mac and Windows system modules."""
from __future__ import annotations

from dataclasses import asdict, dataclass

# Formats a Mac and a Windows PC can both read and write without extra software.
CROSS_PLATFORM_FORMATS = ("exfat", "msdos", "fat32", "vfat")


@dataclass
class DriveInfo:
    name: str
    path: str
    fs_type: str
    total_bytes: int
    free_bytes: int
    writable: bool

    @property
    def cross_platform(self) -> bool:
        return self.fs_type.lower() in CROSS_PLATFORM_FORMATS

    def to_dict(self) -> dict:
        d = asdict(self)
        d["cross_platform"] = self.cross_platform
        return d

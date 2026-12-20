"""Windows specifics: drive letters, File Explorer, eject, OneDrive placeholders.

Uses only ctypes and built-in tools, so no extra packages are needed. Importable on any system;
the Win32 calls only run on Windows."""
from __future__ import annotations

import os
import platform
import shutil
import string
import subprocess
from pathlib import Path
from typing import List, Optional

from .common import DriveInfo

NAME = "windows"
FILE_MANAGER = "File Explorer"
PRIVACY_HINT = "Windows denied access. Run Smart Backup Manager as the user who owns these files."

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3                       # most USB hard drives report as fixed
FILE_READ_ONLY_VOLUME = 0x00080000
FILE_ATTRIBUTE_OFFLINE = 0x00001000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
_PLACEHOLDER_ATTRS = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
_NO_WINDOW = 0x08000000               # CREATE_NO_WINDOW: no console flash from the GUI app


def computer_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "Windows PC"


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Roaming") / "SmartBackup"


def _volume_info(root: str):
    """(label, filesystem, read_only) for a root like 'E:\\', or None."""
    import ctypes

    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    flags = ctypes.c_ulong(0)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), label, 261, None, None, ctypes.byref(flags), fs, 261)
    if not ok:
        return None
    return label.value, fs.value.lower(), bool(flags.value & FILE_READ_ONLY_VOLUME)


def list_drives() -> List[DriveInfo]:
    """Drive letters a user would pick: removable or fixed, not the Windows drive."""
    import ctypes

    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    system_drive = os.environ.get("SystemDrive", "C:").upper()
    drives = []
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask & (1 << i) or f"{letter}:" == system_drive:
            continue
        root = f"{letter}:\\"
        if k32.GetDriveTypeW(ctypes.c_wchar_p(root)) not in (DRIVE_REMOVABLE, DRIVE_FIXED):
            continue
        info = _volume_info(root)
        if info is None:
            continue
        label, fs, read_only = info
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        drives.append(DriveInfo(name=f"{label or 'Local Disk'} ({letter}:)", path=root, fs_type=fs,
                                total_bytes=usage.total, free_bytes=usage.free, writable=not read_only))
    return drives


def filesystem_type(path: str) -> Optional[str]:
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive:
        return None
    info = _volume_info(drive + "\\")
    return info[1] if info else None


def reveal(path: str) -> None:
    """Open File Explorer with the item selected. Explorer's exit code is unreliable, so not checked."""
    subprocess.run(["explorer", f"/select,{os.path.normpath(path)}"], timeout=10, creationflags=_NO_WINDOW)


def eject(path: str) -> None:
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive:
        raise OSError(f"Not a drive: {path}")
    script = f"(New-Object -ComObject Shell.Application).Namespace(17).ParseName('{drive}').InvokeVerb('Eject')"
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                   capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    if os.path.exists(drive + "\\"):
        raise OSError(f"{drive} is still connected; close any files open on it and try again")


def is_cloud_placeholder_name(name: str) -> bool:
    return False


def is_cloud_placeholder_stat(st: os.stat_result) -> bool:
    """OneDrive Files On-Demand: online-only files would be downloaded if read."""
    return bool(getattr(st, "st_file_attributes", 0) & _PLACEHOLDER_ATTRS)


# -- change time ---------------------------------------------------------------
# os.stat's st_ctime is the *creation* time on Windows, which does not move when a file is edited.
# NTFS keeps a real change time (FILE_BASIC_INFO.ChangeTime); read it with GetFileInformationByHandleEx.
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_ALL = 0x1 | 0x2 | 0x4                 # read, write, delete: never blocks other programs
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000          # needed to open folders; harmless for files
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000        # do not follow links
_FILE_BASIC_INFO_CLASS = 0
_EPOCH_AS_FILETIME = 116444736000000000           # 1970-01-01 in 100 ns units since 1601
_k32 = None


def _kernel32():
    global _k32
    if _k32 is None:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        k.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.GetFileInformationByHandleEx.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        _k32 = k
    return _k32


def _long_path(path: str) -> str:
    """The extended-length form of path, so paths longer than 260 characters work too."""
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def change_time_ns(path: str, st: os.stat_result) -> int:
    """The file's NTFS change time, stored *negated* so the manifest can tell it apart from the creation
    times that earlier versions recorded (see differ.py). 0 when unknown (FAT/exFAT, or it cannot be read):
    the change-time check is then skipped for the file."""
    import ctypes

    class FILE_BASIC_INFO(ctypes.Structure):
        _fields_ = [("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                    ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                    ("FileAttributes", ctypes.c_ulong)]

    try:
        k = _kernel32()
        h = k.CreateFileW(_long_path(path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                          _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
        if h is None or h == ctypes.c_void_p(-1).value:
            return 0
        try:
            info = FILE_BASIC_INFO()
            if not k.GetFileInformationByHandleEx(h, _FILE_BASIC_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)):
                return 0
        finally:
            k.CloseHandle(h)
    except (OSError, AttributeError, ValueError):
        return 0
    if info.ChangeTime <= 0:
        return 0
    return -((info.ChangeTime - _EPOCH_AS_FILETIME) * 100)

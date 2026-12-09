"""Exceptions shared by the engine, and readable descriptions of OS errors."""
from __future__ import annotations

import errno


class BackupError(Exception):
    """Base class for engine errors that carry a user-facing message."""


class Cancelled(BackupError):
    """The user cancelled the job."""


class SourceChanged(BackupError):
    """The source file changed while it was being copied."""


class DriveUnavailable(BackupError):
    """The destination drive is not connected or went away mid-run."""


class InsufficientSpace(BackupError):
    """The destination does not have room for the files to copy."""


class SourceUnavailable(BackupError):
    """A source folder does not exist or cannot be read."""


class JobBusy(BackupError):
    """Another job is already running."""


def describe_os_error(exc: OSError) -> str:
    """A one-line, user-readable description of an OSError."""
    from . import system  # late import: system is optional for code that only needs the exceptions

    if getattr(exc, "winerror", None) in (32, 33):  # sharing / lock violation
        return "The file is in use by another program"
    if exc.errno == errno.EPERM:
        return f"Operation not permitted. {system.PRIVACY_HINT}"
    if exc.errno == errno.EACCES:
        return "Permission denied"
    if exc.errno == errno.ENOSPC:
        return "The destination drive is full"
    if exc.errno == errno.ENAMETOOLONG:
        return "File name is too long for the destination drive"
    if exc.errno == errno.EILSEQ or exc.errno == errno.EINVAL:
        return "The destination drive rejected this file name"
    return exc.strerror or str(exc)


def is_privacy_error(exc: OSError) -> bool:
    return exc.errno == errno.EPERM

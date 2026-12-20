"""Safe copy: stream to a temp file while hashing, fsync, re-check the source, then rename.

Large backup copies are resumable: every RESUME_CHECKPOINT bytes the temp file is fsync'd and a small
"part" file next to it records how much of it is good. If the copy is cut off (cancel, unplug,
crash), the next run trims the temp file to that point and carries on from there."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import system
from .config import CHUNK_SIZE, TMP_SUFFIX
from .errors import Cancelled, SourceChanged


RESUME_MIN_SIZE = 32 * 1024 * 1024     # smaller files are simply copied again
RESUME_CHECKPOINT = 64 * 1024 * 1024   # bytes between fsync'd checkpoints of a large copy
PART_SUFFIX = "-part" + TMP_SUFFIX     # ends in TMP_SUFFIX, so every temp-file cleanup sees it


@dataclass
class CopyResult:
    sha256: str
    size: int          # source size, as stat'ed before the copy
    mtime_ns: int      # source mtime, as stat'ed before the copy
    versioned_to: Optional[Path] = None
    ctime_ns: int = 0  # source change time, as stat'ed before the copy
    resumed_from: int = 0  # bytes reused from an interrupted earlier copy


def tmp_path_for(dst: Path) -> Path:
    """Hidden temp name in the destination folder. Hashed so long names stay under 255 bytes."""
    digest = hashlib.sha1(os.fsencode(dst.name)).hexdigest()[:16]
    return dst.with_name(f".{digest}{TMP_SUFFIX}")


def part_path_for(tmp: Path) -> Path:
    """Checkpoint record of a resumable temp file: ".<digest>-part.sbm-tmp"."""
    return tmp.with_name(tmp.name[: -len(TMP_SUFFIX)] + PART_SUFFIX)


def is_part_file(name: str) -> bool:
    return name.endswith(PART_SUFFIX)


def _write_part(part: Path, before: os.stat_result, good: int) -> None:
    with open(part, "w", encoding="utf-8") as f:
        json.dump({"size": before.st_size, "mtime_ns": before.st_mtime_ns, "good": good}, f)
        f.flush()
        os.fsync(f.fileno())


def _resume_point(tmp: Path, part: Path, before: os.stat_result) -> int:
    """Bytes of tmp that hold a checkpointed prefix of this exact source version, else 0."""
    try:
        info = json.loads(part.read_text(encoding="utf-8"))
        good = int(info["good"])
        if (info["size"] != before.st_size or info["mtime_ns"] != before.st_mtime_ns
                or not 0 < good <= before.st_size or tmp.stat().st_size < good):
            return 0
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    return good


def _discard(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink()
        except OSError:
            pass


def unique_version_path(path: Path) -> Path:
    if not path.exists():
        return path
    n = 1
    while True:
        candidate = path.with_name(f"{path.name}.{n}")
        if not candidate.exists():
            return candidate
        n += 1


def sha256_file(path: os.PathLike, cancel: Optional[threading.Event] = None,
                on_progress: Optional[Callable[[int], None]] = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            if on_progress is not None:
                on_progress(len(chunk))
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def safe_copy(
    src: os.PathLike,
    dst: os.PathLike,
    version_path: Optional[os.PathLike] = None,
    cancel: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int], None]] = None,
    resumable: bool = False,
    existing_sha: Optional[str] = None,
    check_existing: bool = False,
) -> CopyResult:
    """Copy src to dst so that dst is either the old file or the complete new one, never partial.

    If dst already exists and version_path is given, the old dst is moved there first, unless it
    already holds exactly the new contents: its hash equals existing_sha, or (check_existing and no
    existing_sha) it has the same size and is read and found identical. Then it is simply replaced.
    resumable: large files keep checkpointed temp files when interrupted, and pick them up again.
    Raises SourceChanged if src was modified during the copy, Cancelled if cancel is set.
    The temp file is removed on any failure, except a resumable checkpointed one."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    before = os.stat(src)
    tmp = tmp_path_for(dst)
    part = part_path_for(tmp)
    resumable = resumable and before.st_size >= RESUME_MIN_SIZE
    h = hashlib.sha256()
    copied = 0
    checkpointed = 0
    versioned: Optional[Path] = None
    try:
        start = _resume_point(tmp, part, before) if resumable else 0
        checkpointed = start  # an interruption from here on keeps the partial copy
        if start:
            # Re-hash the good prefix already on the drive (reading is much faster than copying again).
            with open(tmp, "r+b") as f:
                f.truncate(start)
            with open(tmp, "rb") as f:
                while copied < start:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = f.read(min(CHUNK_SIZE, start - copied))
                    if not chunk:
                        raise OSError(f"Partial copy shrank while resuming: {tmp}")
                    h.update(chunk)
                    copied += len(chunk)
                    if on_progress is not None:
                        on_progress(len(chunk))
        else:
            _discard(part)
        with open(src, "rb") as fin, open(tmp, "r+b" if start else "wb") as fout:
            fin.seek(start)
            fout.seek(start)
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                chunk = fin.read(CHUNK_SIZE)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > before.st_size:
                    raise SourceChanged(str(src))  # still growing: stop instead of chasing it
                h.update(chunk)
                fout.write(chunk)
                if on_progress is not None:
                    on_progress(len(chunk))
                if resumable and copied - checkpointed >= RESUME_CHECKPOINT:
                    fout.flush()
                    os.fsync(fout.fileno())
                    _write_part(part, before, copied)
                    checkpointed = copied
            fout.flush()
            os.fsync(fout.fileno())
        after = os.stat(src)
        if (after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns
                or copied != after.st_size):
            raise SourceChanged(str(src))
        digest = h.hexdigest()
        if version_path is not None and (dst.exists() or dst.is_symlink()):
            if not _same_contents(dst, digest, copied, existing_sha, check_existing, cancel):
                vp = unique_version_path(Path(version_path))
                vp.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dst, vp)  # same volume: atomic
                versioned = vp
        os.replace(tmp, dst)
    except BaseException as e:
        keep = resumable and checkpointed > 0 and not isinstance(e, SourceChanged)
        if not keep:
            _discard(tmp, part)
        raise
    _discard(part)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass  # exFAT and some drives reject flags or permissions; contents are what matter
    _fsync_dir(dst.parent)
    return CopyResult(digest, before.st_size, before.st_mtime_ns, versioned,
                      system.change_time_ns(str(src), before), start)


def _same_contents(dst: Path, digest: str, size: int, existing_sha: Optional[str], check_existing: bool,
                   cancel: Optional[threading.Event]) -> bool:
    """Does the copy already at dst hold exactly these contents (so it need not become an old version)?"""
    if existing_sha is not None:
        return existing_sha == digest
    if not check_existing or dst.is_symlink():
        return False
    try:
        return dst.stat().st_size == size and sha256_file(dst, cancel) == digest
    except OSError:
        return False

"""Walk source folders and record each file's size and modified time."""
from __future__ import annotations

import fnmatch
import os
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import system
from .errors import Cancelled, SourceUnavailable, describe_os_error


@dataclass(frozen=True)
class FileRecord:
    rel_path: str   # always "/"-separated, relative to the source folder
    size: int
    mtime_ns: int
    ctime_ns: int = 0  # change time: also moves when a file is edited and its mtime is put back
                       # (system.change_time_ns: negated on Windows, 0 when unknown)


@dataclass
class ScanResult:
    files: Dict[str, FileRecord] = field(default_factory=dict)
    symlinks: List[str] = field(default_factory=list)
    cloud_placeholders: List[str] = field(default_factory=list)  # iCloud / OneDrive, not downloaded
    errors: List[Tuple[str, str]] = field(default_factory=list)  # (rel_path, message)
    unreadable_dirs: List[str] = field(default_factory=list)
    excluded_count: int = 0

    @property
    def total_bytes(self) -> int:
        return sum(r.size for r in self.files.values())


class ExclusionMatcher:
    """Patterns without "/" match a file or folder name anywhere ("*.tmp", "node_modules").
    Patterns with "/" match a relative path, or its tail ("Library/Caches")."""

    def __init__(self, patterns: Iterable[str]):
        self.name_patterns: List[str] = []
        self.path_patterns: List[str] = []
        for p in patterns:
            p = p.strip()
            if not p:
                continue
            if "/" in p.strip("/"):
                self.path_patterns.append(p.strip("/"))
            else:
                self.name_patterns.append(p.strip("/"))

    def excluded(self, name: str, rel_path: str) -> bool:
        for p in self.name_patterns:
            if fnmatch.fnmatchcase(name, p):
                return True
        for p in self.path_patterns:
            if fnmatch.fnmatchcase(rel_path, p) or fnmatch.fnmatchcase(rel_path, "*/" + p):
                return True
        return False


def scan(
    source: str,
    exclusions: Iterable[str] = (),
    skip_paths: Iterable[str] = (),
    cancel: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> ScanResult:
    """Scan one source folder. Symlinks are recorded and skipped; they are never followed.
    Files whose contents are only in iCloud or OneDrive are skipped, not downloaded.

    skip_paths: absolute folders never entered (for example the backup destination
    when it sits inside a source)."""
    root = os.path.abspath(source)
    if not os.path.isdir(root):
        raise SourceUnavailable(f"Source folder not found: {root}")
    matcher = ExclusionMatcher(exclusions)
    skip = {os.path.realpath(p) for p in skip_paths}
    result = ScanResult()
    stack = [""]
    count = 0

    while stack:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        rel_dir = stack.pop()
        abs_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            it = os.scandir(abs_dir)
        except OSError as e:
            if not rel_dir:
                raise SourceUnavailable(f"Cannot read {root}: {describe_os_error(e)}") from e
            result.errors.append((rel_dir, describe_os_error(e)))
            result.unreadable_dirs.append(rel_dir)
            continue
        with it:
            for entry in it:
                name = entry.name
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if matcher.excluded(name, rel):
                    result.excluded_count += 1
                    continue
                try:
                    if entry.is_symlink():
                        result.symlinks.append(rel)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if skip and os.path.realpath(entry.path) in skip:
                            result.excluded_count += 1
                            continue
                        stack.append(rel)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue  # sockets, pipes, devices
                    if system.is_cloud_placeholder_name(name):
                        result.cloud_placeholders.append(rel)
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if system.is_cloud_placeholder_stat(st):
                        result.cloud_placeholders.append(rel)
                        continue
                except OSError as e:
                    result.errors.append((rel, describe_os_error(e)))
                    continue
                result.files[rel] = FileRecord(rel, st.st_size, st.st_mtime_ns, system.change_time_ns(entry.path, st))
                count += 1
                if on_progress is not None and count % 1000 == 0:
                    on_progress(count)
    if on_progress is not None:
        on_progress(count)
    return result

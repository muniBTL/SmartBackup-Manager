"""Classify scanned files against the manifest: new, modified, retry, check, unchanged, missing."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional

from .scanner import FileRecord

NEW = "new"
MODIFIED = "modified"
RETRY = "retry"
CHECK = "check"  # same size and modified time, but the change time moved: compare contents


@dataclass
class CopyItem:
    record: FileRecord
    reason: str          # new, modified, retry, check
    had_backup: bool     # a previous copy may exist in the backup (counts as "modified")
    prev_sha: Optional[str] = None  # hash of the copy already in the backup, if recorded


@dataclass
class DiffResult:
    to_copy: List[CopyItem] = field(default_factory=list)
    to_check: List[CopyItem] = field(default_factory=list)  # read and compare before deciding to copy
    ctime_fill: List[FileRecord] = field(default_factory=list)  # unchanged, change time not yet recorded
    unchanged: int = 0
    reappeared: List[str] = field(default_factory=list)  # missing_at_source rows back unchanged
    missing: List[str] = field(default_factory=list)     # in manifest, gone from the source

    @property
    def bytes_to_copy(self) -> int:
        return sum(i.record.size for i in self.to_copy)

    def count(self, reason: str) -> int:
        return sum(1 for i in self.to_copy if i.reason == reason)

    def counts(self) -> Dict[str, int]:
        return {
            "new": self.count(NEW),
            "modified": self.count(MODIFIED),
            "retry": self.count(RETRY),
            "unchanged": self.unchanged + len(self.reappeared),
            "to_check": len(self.to_check),
            "missing": len(self.missing),
            "bytes_to_copy": self.bytes_to_copy,
        }


def _under(rel_path: str, prefixes: Iterable[str]) -> bool:
    return any(rel_path == p or rel_path.startswith(p + "/") for p in prefixes)


def diff(
    scanned: Mapping[str, FileRecord],
    manifest_rows: Mapping[str, Mapping],
    unreadable: Iterable[str] = (),
) -> DiffResult:
    """Compare a scan with the manifest rows of the same source.

    Only size, mtime_ns and ctime_ns from the source are compared, so no file is read here.
    A file whose change time alone moved goes to to_check: its contents are compared with the
    recorded hash during the run (opening a file in Finder can move it too, so it is not copied blind).
    unreadable: paths the scan could not read; their manifest rows are left alone rather
    than reported as missing."""
    unreadable = list(unreadable)
    result = DiffResult()
    for rel, rec in scanned.items():
        row = manifest_rows.get(rel)
        if row is None:
            result.to_copy.append(CopyItem(rec, NEW, had_backup=False))
            continue
        state, prev_sha = row["state"], row["sha256"]
        if state in ("pending", "failed"):
            result.to_copy.append(CopyItem(rec, RETRY, had_backup=prev_sha is not None, prev_sha=prev_sha))
        elif row["size"] != rec.size or row["mtime_ns"] != rec.mtime_ns:
            result.to_copy.append(CopyItem(rec, MODIFIED, had_backup=True, prev_sha=prev_sha))
        elif state == "missing_at_source":
            result.reappeared.append(rel)
            result.ctime_fill.append(rec)
        elif rec.ctime_ns and (row["ctime_ns"] is None or (row["ctime_ns"] < 0) != (rec.ctime_ns < 0)):
            # First run since change times were recorded, or since their kind changed: Windows change
            # times are stored negated, so creation times recorded by earlier versions (positive) are
            # refreshed here rather than making every file look changed.
            result.unchanged += 1
            result.ctime_fill.append(rec)
        elif rec.ctime_ns and row["ctime_ns"] != rec.ctime_ns and prev_sha:
            result.to_check.append(CopyItem(rec, CHECK, had_backup=True, prev_sha=prev_sha))
        else:
            result.unchanged += 1
    for rel, row in manifest_rows.items():
        if rel in scanned or row["state"] == "missing_at_source":
            continue
        if unreadable and _under(rel, unreadable):
            continue
        result.missing.append(rel)
    result.to_copy.sort(key=lambda i: i.record.rel_path)
    result.to_check.sort(key=lambda i: i.record.rel_path)
    result.missing.sort()
    return result

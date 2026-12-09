"""Check the backup against the manifest: quick (size and time) or full (re-hash every file)."""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from .config import VERIFY_MODES, BackupPaths, format_bytes
from .copier import sha256_file
from .errors import Cancelled, DriveUnavailable
from .manifest import Manifest
from .runner import RunLog

MTIME_TOLERANCE_NS = 2_000_000_000  # FAT-family drives store times coarsely
MAX_LISTED = 1000


def verify(
    destination: str,
    mode: str = "quick",
    cancel: Optional[threading.Event] = None,
    on_event: Optional[Callable[[dict], None]] = None,
) -> dict:
    if mode not in VERIFY_MODES:
        raise ValueError(f"mode must be one of {VERIFY_MODES}")
    paths = BackupPaths.for_destination(destination)
    if not paths.exists():
        raise DriveUnavailable(f"No backup found at {paths.root}")
    cancel = cancel or threading.Event()
    log = RunLog(paths.logs / f"verify-{datetime.now():%Y-%m-%d_%H%M%S}.log")
    log.info(f"Verify ({mode}) started for {paths.root}")
    report = {"type": "verify", "mode": mode, "status": "completed", "checked": 0, "ok": 0,
              "mismatched": [], "missing": [], "bytes_checked": 0, "message": None}
    last = 0.0

    def emit(event: dict, force: bool = False) -> None:
        nonlocal last
        if on_event is None:
            return
        now = time.monotonic()
        if force or now - last >= 0.1:
            last = now
            try:
                on_event({"job": "verify", **event})
            except Exception:
                pass

    with Manifest(paths.manifest) as m:
        rows = list(m.iter_files(states=("backed_up",)))
    total = len(rows)
    bytes_total = sum(r["size"] for r in rows)
    try:
        for i, row in enumerate(rows):
            if cancel.is_set():
                raise Cancelled()
            label = f"{row['alias']}/{row['rel_path']}"
            dst = paths.data_file(row["alias"], row["rel_path"])
            emit({"type": "verify", "file": label, "files_done": i, "files_total": total,
                  "bytes_done": report["bytes_checked"], "bytes_total": bytes_total})
            problem, missing = None, False
            try:
                st = os.stat(dst)
                if st.st_size != row["size"]:
                    problem = f"size {st.st_size} != expected {row['size']}"
                elif mode == "quick" and abs(st.st_mtime_ns - row["mtime_ns"]) > MTIME_TOLERANCE_NS:
                    problem = "modified time differs from the source's"
                elif mode == "full" and row["sha256"] and sha256_file(dst, cancel) != row["sha256"]:
                    problem = "contents do not match the recorded hash"
            except FileNotFoundError:
                if not os.path.isdir(paths.meta):
                    raise DriveUnavailable("The destination drive was disconnected during verify")
                missing = True
                report["missing"].append(label)
                log.error(f"{label}: missing from the backup")
            except OSError as e:
                problem = f"cannot read: {e.strerror or e}"
            report["checked"] += 1
            report["bytes_checked"] += row["size"]
            if problem:
                report["mismatched"].append({"file": label, "problem": problem})
                log.error(f"{label}: {problem}")
            elif not missing:
                report["ok"] += 1
    except Cancelled:
        report["status"], report["message"] = "cancelled", "Verify cancelled"
    except DriveUnavailable as e:
        report["status"], report["message"] = "failed", str(e)
    report["mismatched_count"] = len(report["mismatched"])
    report["missing_count"] = len(report["missing"])
    report["mismatched"] = report["mismatched"][:MAX_LISTED]
    report["missing"] = report["missing"][:MAX_LISTED]
    log.info(f"Verify {report['status']}: {report['checked']} checked, {report['ok']} ok, "
             f"{report['mismatched_count']} mismatched, {report['missing_count']} missing, "
             f"{format_bytes(report['bytes_checked'])}")
    log.close()
    emit({**report, "type": "done"}, force=True)
    return report

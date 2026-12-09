"""backup-status.json: a plain, human-readable record of where the last backup stands, kept on the drive.

    <drive>/SmartBackup/backup-status.json

It holds one section per computer that backs up to this drive. A running backup rewrites its section
when it starts, every few seconds while it works (a heartbeat), and when it ends. So if the drive is
unplugged or the app dies mid-backup, the file still says "running" with the progress reached; when the
drive is plugged in again the app sees that the heartbeat stopped, marks the section "interrupted",
and offers to resume. Resuming uses the manifest (.sbm/manifest.db): files already copied are skipped.

The file is a summary for people and for the plug-in check; the manifest stays the source of truth.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Dict, Optional

from .config import BackupPaths, write_json_atomic

FORMAT = 1
HEARTBEAT_SECONDS = 5.0   # how often a running backup refreshes its section
STALE_SECONDS = 60        # "running" with no heartbeat for this long means it was cut off
UNFINISHED_STATES = ("running", "interrupted", "cancelled", "failed")

ABOUT = ("Written by Smart Backup Manager. One section per computer. state is running, completed, "
         "cancelled, failed or interrupted (running, but the drive was unplugged or the app closed). "
         "When this drive is plugged in again, the app resumes: files already here are not copied again.")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_all(paths: BackupPaths) -> Dict:
    try:
        data = json.loads(paths.status.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read(paths: BackupPaths, computer: str) -> Optional[Dict]:
    section = (read_all(paths).get("computers") or {}).get(computer)
    return section if isinstance(section, dict) else None


def write(paths: BackupPaths, computer: str, section: Dict, backup_id: Optional[str] = None) -> None:
    """Replace this computer's section, keeping the other computers' sections."""
    data = read_all(paths)
    computers = data.get("computers") if isinstance(data.get("computers"), dict) else {}
    section = {**section, "computer": computer, "updated_at": _now()}
    computers[computer] = section
    if not paths.meta.is_dir():  # drive unplugged: never recreate the folder on the computer's disk
        raise FileNotFoundError(f"Backup folder not found: {paths.root}")
    write_json_atomic(paths.status, {
        "format": FORMAT,
        "about": ABOUT,
        "backup_id": backup_id or data.get("backup_id"),
        "updated_at": section["updated_at"],
        "computers": computers,
    }, create_dirs=False)


def is_stale(section: Dict, now: Optional[float] = None) -> bool:
    """A "running" section whose heartbeat stopped: the backup was cut off."""
    if section.get("state") != "running":
        return False
    try:
        updated = datetime.fromisoformat(section["updated_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return True
    return (now or time.time()) - updated > STALE_SECONDS


def mark_interrupted(paths: BackupPaths, computer: str, section: Dict, remaining: Optional[Dict] = None) -> Dict:
    """Rewrite a stale "running" section as "interrupted" (called when the drive is seen again)."""
    section = {**section, "state": "interrupted", "phase": None,
               "message": "The backup stopped before finishing (drive unplugged or app closed). "
                          "It resumes where it stopped.",
               "interrupted_detected_at": _now()}
    if remaining is not None:
        section["remaining"] = remaining
    try:
        write(paths, computer, section)
    except OSError:
        pass
    return read(paths, computer) or section


class StatusWriter:
    """Keeps one computer's section up to date during a backup run. Never raises: a status file that
    cannot be written (drive gone, read-only) must not stop or fail the backup itself."""

    def __init__(self, paths: BackupPaths, computer: str, backup_id: Optional[str]):
        self.paths, self.computer, self.backup_id = paths, computer, backup_id
        self.section: Dict = {}
        self._last = 0.0

    def begin(self, run_id: int, kind: str, sources) -> None:
        prev = read(self.paths, self.computer) or {}
        self.section = {
            "state": "running", "phase": "starting", "run_id": run_id, "kind": kind,
            "started_at": _now(), "finished_at": None, "message": None,
            "sources": list(sources),
            "progress": {"files_total": 0, "files_done": 0, "bytes_total": 0, "bytes_done": 0,
                         "current_file": None},
            "remaining": prev.get("remaining") or {"files": 0, "bytes": 0, "failed": 0},
            "last_completed_at": prev.get("last_completed_at"),
            "last_completed_run_id": prev.get("last_completed_run_id"),
            "resumed_from_run_id": prev.get("run_id") if prev.get("state") in UNFINISHED_STATES else None,
        }
        self.flush()

    def update(self, force: bool = False, **fields) -> None:
        """Merge fields (phase, progress=..., remaining=...) and write at most every HEARTBEAT_SECONDS."""
        if not self.section:
            return
        for k, v in fields.items():
            if isinstance(v, dict) and isinstance(self.section.get(k), dict):
                self.section[k] = {**self.section[k], **v}
            else:
                self.section[k] = v
        if force or time.monotonic() - self._last >= HEARTBEAT_SECONDS:
            self.flush()

    def finish(self, state: str, message: Optional[str], counts: Dict, remaining: Optional[Dict]) -> None:
        if not self.section:
            return
        done = {"state": state, "phase": None, "finished_at": _now(), "message": message,
                "counts": {k: counts.get(k, 0) for k in ("new_count", "modified_count", "skipped_count",
                                                          "error_count", "bytes_copied")}}
        if remaining is not None:
            done["remaining"] = remaining
        if state == "completed":
            done["last_completed_at"] = done["finished_at"]
            done["last_completed_run_id"] = self.section.get("run_id")
        self.section.update(done)
        self.section["progress"]["current_file"] = None
        self.flush()

    def flush(self) -> None:
        self._last = time.monotonic()
        try:
            write(self.paths, self.computer, self.section, self.backup_id)
        except OSError:
            pass

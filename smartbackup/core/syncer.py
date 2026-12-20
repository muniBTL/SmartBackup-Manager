"""Copy or merge after a comparison: bring the files one folder lacks (or has in a different state)
over from the other folder. The user chooses the direction and what to copy.

Directions
  to_destination   Source (master) -> Destination: fix the copy
  to_source        Destination -> Source: bring the destination's files back into the master

Scopes
  missing      files and folders the target does not have at all
  incomplete   files on both sides that differ (newer, smaller, damaged...): the target's version is replaced
  all          merge: both of the above

Never deleted: files that exist only in the target are always kept. A file that is replaced is first
moved into <target>/.compare-replaced/<date time>/<same path>, so nothing is ever lost; a log of
the run is written there too. Each copy is made safely (temp file, fsync, atomic rename; see copier.py).
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from .comparer import FILE, LINK, SAFETY_DIR, Comparison
from .copier import safe_copy
from .errors import BackupError, Cancelled, SourceChanged, describe_os_error

DIRECTIONS = ("to_destination", "to_source")
SCOPES = ("missing", "incomplete", "all")
SPACE_HEADROOM = 64 * 1024 * 1024
MAX_LISTED = 500


def plan(c: Comparison, direction: str, scope: str) -> dict:
    """What a copy would do, from the last comparison's results. Nothing is written."""
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")
    if not c.summary or c.summary.get("status") != "completed":
        raise BackupError("Run a complete comparison first. The last one did not finish.")
    to_dest = direction == "to_destination"
    frm, to = (c.source, c.destination) if to_dest else (c.destination, c.source)
    only_from = "missing" if to_dest else "extra"          # status of items that exist only on the from-side
    from_side, to_side = ("source", "destination") if to_dest else ("destination", "source")
    want_missing, want_incomplete = scope in ("missing", "all"), scope in ("incomplete", "all")

    actions: List[dict] = []
    skipped: List[dict] = []
    if want_missing:
        presence = "source" if to_dest else "destination"
        for f in c.folders:  # folders the target lacks, empty ones included
            if f["presence"] == presence:
                actions.append({"path": f["path"], "action": "mkdir", "size": 0, "reason": "Folder missing"})
    for it in c.items:
        st = it["status"]
        size = (it["src_size"] if to_dest else it["dst_size"]) or 0
        if st == only_from and want_missing:
            if it["kind"] in (FILE, LINK):
                actions.append({"path": it["path"], "action": "copy", "size": size, "kind": it["kind"],
                                "reason": f"Not in the {to_side}"})
            else:
                skipped.append({"path": it["path"], "reason": "Special file: not copied"})
        elif st == "different" and want_incomplete:
            old = (it["dst_size"] if to_dest else it["src_size"]) or 0
            warning = None
            if it.get("newer") == to_side:
                warning = f"The {to_side} version is newer than the one copied over it"
            elif it["kind"] == FILE and size < old:
                warning = f"The {from_side} version is smaller than the one it replaces"
            actions.append({"path": it["path"], "action": "replace", "size": size, "kind": it["kind"],
                            "replaced_size": old, "reason": it["reason"], "warning": warning})
        elif st in ("type_mismatch", "error"):
            skipped.append({"path": it["path"], "reason": it["reason"]})
        elif st == "skipped" and (want_missing or want_incomplete):
            skipped.append({"path": it["path"], "reason": it["reason"]})

    files = [a for a in actions if a["action"] != "mkdir"]
    need = sum(a["size"] for a in files)
    try:
        free = shutil.disk_usage(to).free
    except OSError:
        free = None
    warnings = [a for a in actions if a.get("warning")]
    return {
        "direction": direction, "scope": scope, "from": frm, "to": to,
        "from_side": from_side, "to_side": to_side,
        "copy_count": sum(1 for a in files if a["action"] == "copy"),
        "replace_count": sum(1 for a in files if a["action"] == "replace"),
        "folder_count": len(actions) - len(files),
        "bytes": need, "free_bytes": free,
        "enough_space": free is None or need + SPACE_HEADROOM <= free,
        "warning_count": len(warnings), "warnings": warnings[:MAX_LISTED],
        "skipped_count": len(skipped), "skipped": skipped[:MAX_LISTED],
        "actions": actions,
    }


class Sync:
    """Carry out a plan. Call run(); the result says what was copied, replaced, skipped and failed."""

    def __init__(self, c: Comparison, direction: str, scope: str,
                 cancel: Optional[threading.Event] = None,
                 on_event: Optional[Callable[[dict], None]] = None):
        self.plan = plan(c, direction, scope)
        self.cancel = cancel or threading.Event()
        self.on_event = on_event
        self.stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.safety = Path(self.plan["to"]) / SAFETY_DIR / self.stamp
        self._last = 0.0

    def _emit(self, event: dict, force: bool = False) -> None:
        if self.on_event is None:
            return
        now = time.monotonic()
        if force or now - self._last >= 0.15:
            self._last = now
            try:
                self.on_event({"job": "compare", **event})
            except Exception:
                pass

    def run(self) -> dict:
        p = self.plan
        started = time.monotonic()
        frm, to = Path(p["from"]), Path(p["to"])
        files = [a for a in p["actions"] if a["action"] != "mkdir"]
        total_files, total_bytes = len(files), p["bytes"]
        res = {"type": "sync", "status": "completed", "message": None,
               "direction": p["direction"], "scope": p["scope"], "from": p["from"], "to": p["to"],
               "copied": 0, "replaced": 0, "folders_created": 0, "bytes_copied": 0,
               "failed": [], "skipped": list(p["skipped"]), "safety_folder": None, "log": None}
        log: List[str] = [f"Copy {p['from_side']} -> {p['to_side']} ({p['scope']}) started {self.stamp}",
                          f"From: {p['from']}", f"To:   {p['to']}", ""]
        done_bytes = 0

        def progress(n: int) -> None:
            nonlocal done_bytes
            done_bytes += n

        try:
            if not p["enough_space"]:
                raise BackupError(f"Not enough free space in {p['to']}: {p['bytes']:,} bytes needed, "
                                  f"{p['free_bytes']:,} free")
            for a in p["actions"]:
                if a["action"] != "mkdir":
                    continue
                if self.cancel.is_set():
                    raise Cancelled()
                target = to / a["path"]
                try:
                    if not target.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        res["folders_created"] += 1
                        log.append(f"FOLDER   {a['path']}")
                except OSError as e:
                    self._fail(res, log, a["path"], describe_os_error(e))
            for i, a in enumerate(files):
                if self.cancel.is_set():
                    raise Cancelled()
                self._emit({"type": "sync", "phase": "copy", "file": a["path"], "files_done": i,
                            "files_total": total_files, "bytes_done": done_bytes, "bytes_total": total_bytes})
                src, dst = frm / a["path"], to / a["path"]
                try:
                    if a["action"] == "copy" and (dst.exists() or dst.is_symlink()):
                        res["skipped"].append({"path": a["path"], "reason": f"Appeared in the {p['to_side']} "
                                                                           "since the comparison; left as it is"})
                        log.append(f"SKIPPED  {a['path']}: appeared since the comparison")
                        continue
                    if a.get("kind") == LINK:
                        self._copy_link(src, dst, a["action"] == "replace", a["path"])
                    else:
                        safe_copy(src, dst, version_path=self.safety / a["path"] if a["action"] == "replace" else None,
                                  cancel=self.cancel, on_progress=progress)
                except Cancelled:
                    raise
                except SourceChanged:
                    self._fail(res, log, a["path"], f"Changed in the {p['from_side']} while being copied")
                    continue
                except FileNotFoundError:
                    self._fail(res, log, a["path"], f"No longer in the {p['from_side']}")
                    continue
                except OSError as e:
                    self._fail(res, log, a["path"], describe_os_error(e))
                    continue
                res["bytes_copied"] += a["size"]
                if a["action"] == "replace":
                    res["replaced"] += 1
                    log.append(f"REPLACED {a['path']}  (old version kept in {SAFETY_DIR}/{self.stamp})")
                else:
                    res["copied"] += 1
                    log.append(f"COPIED   {a['path']}")
        except Cancelled:
            res["status"], res["message"] = "cancelled", "Stopped. Files copied so far are kept."
        except BackupError as e:
            res["status"], res["message"] = "failed", str(e)
        res["seconds"] = round(time.monotonic() - started, 2)
        log += ["", f"Result: {res['status']}. {res['copied']} copied, {res['replaced']} replaced, "
                    f"{res['folders_created']} folders created, {len(res['failed'])} failed, "
                    f"{len(res['skipped'])} skipped."]
        for s in res["skipped"]:
            log.append(f"SKIPPED  {s['path']}: {s['reason']}")
        if res["copied"] or res["replaced"] or res["folders_created"] or res["failed"]:
            try:
                self.safety.mkdir(parents=True, exist_ok=True)
                (self.safety / "copy-log.txt").write_text("\n".join(log) + "\n", encoding="utf-8")
                res["log"] = str(self.safety / "copy-log.txt")
            except OSError:
                pass
        if self.safety.is_dir():
            res["safety_folder"] = str(self.safety)
        res["failed_count"], res["skipped_count"] = len(res["failed"]), len(res["skipped"])
        res["failed"], res["skipped"] = res["failed"][:MAX_LISTED], res["skipped"][:MAX_LISTED]
        self._emit({"type": "sync", "phase": "copy", "files_done": total_files, "files_total": total_files,
                    "bytes_done": total_bytes, "bytes_total": total_bytes}, force=True)
        self._emit({**res, "type": "sync_done"}, force=True)
        return res

    def _copy_link(self, src: Path, dst: Path, replace: bool, rel: str) -> None:
        target = os.readlink(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if replace and (dst.exists() or dst.is_symlink()):
            keep = self.safety / rel
            keep.parent.mkdir(parents=True, exist_ok=True)
            os.replace(dst, keep)
        os.symlink(target, dst)

    @staticmethod
    def _fail(res: dict, log: List[str], path: str, reason: str) -> None:
        res["failed"].append({"path": path, "reason": reason})
        log.append(f"FAILED   {path}: {reason}")

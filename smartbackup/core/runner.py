"""One backup run: scan, diff, mark pending, copy, record. Handles cancel, resume, unplug, full drive."""
from __future__ import annotations

import errno
import json
import os
import threading
import time
import traceback
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import system
from .config import (DEFAULT_EXCLUSIONS, SPACE_HEADROOM, TMP_SUFFIX, BackupPaths,
                     default_computer_name, ensure_backup_id, format_bytes, write_json_atomic)
from .copier import CopyResult, is_part_file, part_path_for, safe_copy, sha256_file
from .differ import MODIFIED, RETRY, CopyItem, DiffResult, diff
from .drive import disk_space, format_note, is_case_sensitive
from .errors import (Cancelled, DriveUnavailable, InsufficientSpace, SourceChanged,
                     SourceUnavailable, describe_os_error, is_privacy_error)
from .manifest import Manifest, now_iso
from .names import encode_path, sanitize_computer_name
from .scanner import FileRecord, ScanResult, scan
from .status import StatusWriter

EventCallback = Callable[[dict], None]
COMMIT_EVERY_FILES = 100
COMMIT_EVERY_SECONDS = 2.0
EMIT_INTERVAL = 0.1
MTIME_TOLERANCE_NS = 2_000_000_000  # FAT-family drives store times coarsely


class RunLog:
    """Plain-text log on the drive. Paths, sizes and errors only, never file contents."""

    def __init__(self, path: Optional[Path]):
        self.path = path
        self._f = None
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._f = open(path, "a", encoding="utf-8", buffering=1)
            except OSError:
                self._f = None

    def _write(self, level: str, msg: str) -> None:
        if self._f is None:
            return
        try:
            self._f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {level:<5} {msg}\n")
        except (OSError, ValueError):
            self._f = None

    def info(self, msg: str) -> None:
        self._write("INFO", msg)

    def warn(self, msg: str) -> None:
        self._write("WARN", msg)

    def error(self, msg: str) -> None:
        self._write("ERROR", msg)

    def close(self) -> None:
        if self._f is not None:
            try:
                self._f.close()
            except OSError:
                pass
            self._f = None


@dataclass
class SourcePlan:
    path: str
    source_id: Optional[int] = None
    alias: Optional[str] = None
    scan: Optional[ScanResult] = None
    diff: Optional[DiffResult] = None
    collisions: List[FileRecord] = field(default_factory=list)
    error: Optional[str] = None

    def summary(self, details: bool = False, limit: int = 500) -> dict:
        d = {"path": self.path, "alias": self.alias, "error": self.error}
        if self.diff is not None:
            d.update(self.diff.counts())
            if details:  # the files behind the counts, for "View files" in the preview
                d["files"] = {
                    reason: [{"path": i.record.rel_path, "size": i.record.size}
                             for i in self.diff.to_copy if i.reason == reason][:limit]
                    for reason in ("new", "modified", "retry")
                }
                d["files"]["missing"] = [{"path": p} for p in self.diff.missing[:limit]]
        if self.scan is not None:
            d.update(scan_errors=len(self.scan.errors), cloud_not_downloaded=len(self.scan.cloud_placeholders),
                     symlinks_skipped=len(self.scan.symlinks), excluded=self.scan.excluded_count,
                     name_collisions=len(self.collisions))
        return d


def _collision_key(rel_path: str) -> str:
    return unicodedata.normalize("NFD", encode_path(rel_path)).casefold()


def find_collisions(files: Dict[str, FileRecord]) -> List[FileRecord]:
    """Paths that a case-insensitive drive would store as the same file. The first one wins."""
    seen: Dict[str, str] = {}
    out = []
    for rel in sorted(files):
        key = _collision_key(rel)
        if key in seen:
            out.append(files[rel])
        else:
            seen[key] = rel
    return out


def clean_temp_files(data_dir: Path, keep_partials: bool = False) -> int:
    """Delete leftover temp files. keep_partials keeps checkpointed partial copies of large files
    (a temp file and its part file together), so the next run can resume them."""
    removed = 0
    for dirpath, _dirs, files in os.walk(data_dir):
        names = set(files)
        for name in files:
            if not name.endswith(TMP_SUFFIX):
                continue
            if keep_partials:
                if is_part_file(name):
                    tmp_name = name[: -len("-part" + TMP_SUFFIX)] + TMP_SUFFIX
                    if tmp_name in names:
                        continue
                elif part_path_for(Path(name)).name in names:
                    continue
            try:
                os.unlink(os.path.join(dirpath, name))
                removed += 1
            except OSError:
                pass
    return removed


def recover(paths: BackupPaths, manifest: Manifest) -> Tuple[List[int], int]:
    """After a crash or unplug: fail runs left 'running' and delete leftover temp files
    (partial copies of large files are kept for resuming)."""
    stale = manifest.fail_stale_runs()
    removed = clean_temp_files(paths.data, keep_partials=True) if stale else 0
    return stale, removed


class BackupJob:
    """Back up `sources` into <destination>/SmartBackup.

    Use preview() for a dry run, or start() then execute() (or run() for both).
    Progress goes to on_event as small dicts; set `cancel` to stop between chunks."""

    def __init__(
        self,
        destination: str,
        sources: Sequence[str],
        exclusions: Optional[Sequence[str]] = None,
        on_event: Optional[EventCallback] = None,
        cancel: Optional[threading.Event] = None,
        computer: Optional[str] = None,
    ):
        self.computer = sanitize_computer_name(computer) if computer else default_computer_name()
        self.destination = os.path.abspath(os.path.expanduser(str(destination)))
        self.paths = BackupPaths.for_destination(self.destination)
        seen, self.sources = set(), []
        for s in sources:
            p = os.path.abspath(os.path.expanduser(s)).rstrip("/") or "/"
            if p not in seen:
                seen.add(p)
                self.sources.append(p)
        self.exclusions = list(DEFAULT_EXCLUSIONS if exclusions is None else exclusions)
        self.cancel = cancel or threading.Event()
        self._on_event = on_event
        self._last_emit = 0.0
        self.run_id: Optional[int] = None
        self.kind: Optional[str] = None
        self._manifest: Optional[Manifest] = None
        self._log = RunLog(None)
        self._recovered: Tuple[List[int], int] = ([], 0)
        self._prev_unfinished = False
        self.backup_id: Optional[str] = None
        self._status: Optional[StatusWriter] = None

    # -- helpers ---------------------------------------------------------
    def _emit(self, type_: str, force: bool = True, **fields) -> None:
        self._heartbeat(type_, fields)
        if self._on_event is None:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < EMIT_INTERVAL:
            return
        self._last_emit = now
        event = {"type": type_, "job": "backup", "run_id": self.run_id}
        event.update(fields)
        try:
            self._on_event(event)
        except Exception:
            pass  # a broken listener must never stop a backup

    def _heartbeat(self, type_: str, fields: dict) -> None:
        """Keep backup-status.json on the drive current (written at most every few seconds)."""
        if self._status is None:
            return
        if type_ == "scan":
            self._status.update(phase="scanning", progress={"current_file": fields.get("source")})
        elif type_ == "check":
            self._status.update(phase="checking")
        elif type_ == "copy" and "files_total" in fields:
            ft, fd = fields["files_total"], fields.get("files_done", 0)
            bt, bd = fields.get("bytes_total", 0), fields.get("bytes_done", 0)
            self._status.update(phase="copying",
                                progress={"files_total": ft, "files_done": fd, "bytes_total": bt,
                                          "bytes_done": bd, "current_file": fields.get("file")},
                                remaining={"files": max(0, ft - fd), "bytes": max(0, bt - bd)})

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    def _drive_ok(self) -> bool:
        return os.path.isdir(self.paths.meta)

    def _check_destination(self) -> None:
        if not os.path.isdir(self.destination):
            raise DriveUnavailable(f"Destination not connected: {self.destination}")
        if not os.access(self.destination, os.W_OK):
            raise DriveUnavailable(f"Destination is read-only: {self.destination}")
        if not self.sources:
            raise SourceUnavailable("No source folders selected")

    def _source_problem(self, path: str) -> Optional[str]:
        root = os.path.realpath(self.paths.root)
        real = os.path.realpath(path)
        if real == root or real.startswith(root + os.sep):
            return f"Source is inside the backup folder: {path}"
        return None

    def _check_space(self, bytes_needed: int) -> Dict[str, int]:
        space = disk_space(self.destination)
        if bytes_needed + SPACE_HEADROOM > space["free_bytes"]:
            raise InsufficientSpace(
                f"Not enough free space: {format_bytes(bytes_needed)} to copy, "
                f"{format_bytes(space['free_bytes'])} free on the drive"
            )
        return space

    # -- planning ----------------------------------------------------------
    def _plan(self, manifest: Optional[Manifest], register: bool, case_sensitive: bool) -> List[SourcePlan]:
        plans = []
        for path in self.sources:
            self._check_cancel()
            plan = SourcePlan(path=path)
            plans.append(plan)
            problem = self._source_problem(path)
            if problem:
                plan.error = problem
                continue
            row = None
            if manifest is not None:
                row = (manifest.ensure_source(path, self.computer) if (register and os.path.isdir(path))
                       else manifest.find_source(path, self.computer))
            if row is not None:
                plan.source_id, plan.alias = row["id"], row["alias"]
            self._emit("scan", source=path, files_scanned=0)
            try:
                plan.scan = scan(
                    path, self.exclusions, skip_paths=[str(self.paths.root)], cancel=self.cancel,
                    on_progress=lambda n, p=path: self._emit("scan", force=False, source=p, files_scanned=n),
                )
            except SourceUnavailable as e:
                plan.error = str(e)
                continue
            rows = manifest.files_for_source(plan.source_id) if (manifest is not None and plan.source_id) else {}
            unreadable = plan.scan.unreadable_dirs + [p for p, _ in plan.scan.errors]
            plan.diff = diff(plan.scan.files, rows, unreadable)
            if not case_sensitive:
                plan.collisions = find_collisions(plan.scan.files)
                if plan.collisions:
                    bad = {r.rel_path for r in plan.collisions}
                    plan.diff.to_copy = [i for i in plan.diff.to_copy if i.record.rel_path not in bad]
        return plans

    def preview(self, details: bool = False) -> dict:
        """Dry run: scan and diff without copying or recording anything.
        details=True adds up to 500 file paths per category and source."""
        self._check_destination()
        manifest = Manifest(self.paths.manifest) if self.paths.exists() else None
        try:
            case_sensitive = is_case_sensitive(self.paths.data if self.paths.exists() else self.destination)
            plans = self._plan(manifest, register=False, case_sensitive=case_sensitive)
        finally:
            if manifest is not None:
                manifest.close()
        space = disk_space(self.destination)
        sources = [p.summary(details) for p in plans]
        totals = {k: sum(s.get(k, 0) for s in sources)
                  for k in ("new", "modified", "retry", "unchanged", "to_check", "missing", "bytes_to_copy",
                            "scan_errors", "cloud_not_downloaded", "symlinks_skipped", "name_collisions")}
        totals["files_to_copy"] = totals["new"] + totals["modified"] + totals["retry"]
        fs_type = system.filesystem_type(self.destination)
        return {
            "destination": self.destination,
            "computer": self.computer,
            "fs_type": fs_type,
            "format_note": format_note(fs_type),
            "sources": sources,
            "totals": totals,
            "free_bytes": space["free_bytes"],
            "enough_space": totals["bytes_to_copy"] + SPACE_HEADROOM <= space["free_bytes"],
            "case_sensitive_destination": case_sensitive,
        }

    # -- running ---------------------------------------------------------
    def start(self) -> int:
        """Open the backup, recover from any crash, and create the run row. Fast; returns run id."""
        self._check_destination()
        self.paths.ensure()
        self.backup_id = ensure_backup_id(self.paths)
        self._manifest = Manifest(self.paths.manifest)
        prev = self._manifest.last_run()
        self._prev_unfinished = prev is not None and prev["status"] != "completed"
        self._recovered = recover(self.paths, self._manifest)
        self.kind = "incremental" if self._manifest.has_completed_run(self.computer) else "full"
        self.run_id = self._manifest.create_run(self.kind, self.computer)
        self._version_label = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self._log = RunLog(self.paths.run_log(self.run_id))
        self._status = StatusWriter(self.paths, self.computer, self.backup_id)
        self._status.begin(self.run_id, self.kind, self.sources)
        return self.run_id

    def run(self) -> dict:
        self.start()
        return self.execute()

    def execute(self) -> dict:
        if self.run_id is None or self._manifest is None:
            raise RuntimeError("call start() before execute()")
        m, log = self._manifest, self._log
        counts = {"new_count": 0, "modified_count": 0, "skipped_count": 0, "error_count": 0, "bytes_copied": 0}
        extra = {"missing": 0, "deferred": 0, "versioned": 0, "privacy_errors": 0, "files_total": 0, "bytes_total": 0,
                 "checked": 0, "recovered": 0, "resumed_bytes": 0}
        status, message = "failed", None
        started = time.monotonic()
        try:
            log.info(f"Run {self.run_id} ({self.kind}) started")
            log.info(f"Computer: {self.computer}")
            fs_type = system.filesystem_type(self.destination)
            log.info(f"Destination: {self.paths.root} ({fs_type or 'unknown format'})")
            note = format_note(fs_type)
            if note:
                log.warn(note)
            stale, removed = self._recovered
            if stale:
                log.warn(f"Previous run(s) {stale} did not finish; marked failed, removed {removed} temp file(s)")
            log.info("Exclusions: " + ", ".join(self.exclusions))
            case_sensitive = is_case_sensitive(self.paths.data)
            plans = self._plan(m, register=True, case_sensitive=case_sensitive)
            self._record_plan(plans, counts, extra)
            self._check_changed(plans, counts, extra)
            work = [(p, item) for p in plans if p.diff is not None for item in p.diff.to_copy]
            extra["files_total"] = len(work)
            extra["bytes_total"] = sum(i.record.size for _, i in work)
            log.info(f"To copy: {len(work)} file(s), {format_bytes(extra['bytes_total'])}; "
                     f"unchanged: {counts['skipped_count']}; missing at source: {extra['missing']}")
            if self._status is not None:
                self._status.update(force=True, phase="copying",
                                    progress={"files_total": len(work), "files_done": 0,
                                              "bytes_total": extra["bytes_total"], "bytes_done": 0},
                                    remaining={"files": len(work), "bytes": extra["bytes_total"]})
            self._check_space(extra["bytes_total"])
            self._copy_all(work, counts, extra)
            status = "completed"
            if self._prev_unfinished:  # partial copies an earlier run left and this one did not need
                clean_temp_files(self.paths.data)
        except Cancelled:
            status, message = "cancelled", "Cancelled by user; remaining files will be copied next time"
        except (DriveUnavailable, InsufficientSpace, SourceUnavailable) as e:
            message = str(e)
        except Exception as e:  # keep the manifest consistent whatever happens
            if not self._drive_ok():
                message = "The destination drive was disconnected during the backup"
            else:
                message = f"Unexpected error: {e}"
                log.error(traceback.format_exc())
        finally:
            if message:
                (log.warn if status == "cancelled" else log.error)(message)
            remaining = None
            try:
                m.commit()
                m.finish_run(self.run_id, status, counts)
                remaining = m.pending_summary(self.computer)
            except Exception:
                pass  # drive gone: the run stays 'running' and is marked failed next time
            if self._status is not None:  # drive gone: the file keeps saying "running", seen as interrupted
                self._status.finish(status, message, counts, remaining)
            log.info(f"Run {self.run_id} finished: {status}; new {counts['new_count']}, modified "
                     f"{counts['modified_count']}, unchanged {counts['skipped_count']}, errors "
                     f"{counts['error_count']}, copied {format_bytes(counts['bytes_copied'])}")
            log.close()
            try:
                m.close()
            except Exception:
                pass
            self._manifest = None
        summary = {
            "run_id": self.run_id, "computer": self.computer, "kind": self.kind, "status": status, "message": message,
            "duration_s": round(time.monotonic() - started, 2), **counts, **extra,
            "log": str(self.paths.run_log(self.run_id)),
            "status_file": str(self.paths.status),
        }
        self._emit("done", **summary)
        return summary

    def _record_plan(self, plans: List[SourcePlan], counts: dict, extra: dict) -> None:
        m, log = self._manifest, self._log
        sources_meta = []
        for p in plans:
            if p.error:
                counts["error_count"] += 1
                log.error(p.error)
                self._emit("error", source=p.path, message=p.error)
                continue
            sources_meta.append({"path": p.path, "alias": p.alias})
            for rel, msg in p.scan.errors:
                counts["error_count"] += 1
                log.error(f"{p.alias}/{rel}: {msg}")
                if system.PRIVACY_HINT in msg:
                    extra["privacy_errors"] += 1
            for rel in p.scan.cloud_placeholders:
                log.warn(f"{p.alias}/{rel}: online-only file (iCloud/OneDrive) not downloaded, skipped")
            for rel in p.scan.symlinks:
                log.info(f"{p.alias}/{rel}: symlink skipped")
            m.set_state(p.source_id, p.diff.missing, "missing_at_source")
            m.set_state(p.source_id, p.diff.reappeared, "backed_up")
            m.set_pending(p.source_id, (i.record for i in p.diff.to_copy), self.run_id)
            m.set_ctimes(p.source_id, p.diff.ctime_fill)
            if p.collisions:
                m.set_pending(p.source_id, p.collisions, self.run_id)
                for r in p.collisions:
                    msg = ("name differs only by upper/lower case from another file, and the drive "
                           "cannot tell them apart; rename one of them")
                    m.mark_failed(p.source_id, r.rel_path, self.run_id, msg)
                    counts["error_count"] += 1
                    log.error(f"{p.alias}/{r.rel_path}: {msg}")
            counts["skipped_count"] += p.diff.unchanged + len(p.diff.reappeared)
            extra["missing"] += len(p.diff.missing)
        m.commit()
        try:
            config = {}
            try:
                config = json.loads(self.paths.config.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            computers = config.get("computers") if isinstance(config.get("computers"), dict) else {}
            computers[self.computer] = {"updated_at": now_iso(), "system": system.NAME,
                                        "sources": sources_meta, "exclusions": self.exclusions}
            write_json_atomic(self.paths.config, {"layout": 2, "computers": computers}, create_dirs=False)
        except OSError:
            pass

    def _check_changed(self, plans: List[SourcePlan], counts: dict, extra: dict) -> None:
        """Files with the same size and modified time whose change time moved: read them and
        compare with the recorded hash. Identical ones only get their change time recorded;
        the others are copied as modified."""
        m, log = self._manifest, self._log
        items = [(p, i) for p in plans if p.diff is not None for i in p.diff.to_check]
        if not items:
            return
        log.info(f"Checking contents of {len(items)} file(s) whose details changed but not their date")
        total = sum(i.record.size for _, i in items)
        done = {"bytes": 0}

        def on_chunk(n: int) -> None:
            done["bytes"] += n
            self._emit("check", force=False, bytes_done=done["bytes"], bytes_total=total)

        for plan, item in items:
            self._check_cancel()
            src = os.path.join(plan.path, item.record.rel_path)
            try:
                same = sha256_file(src, self.cancel, on_chunk) == item.prev_sha
            except OSError:
                same = False  # let the copy step report it
            extra["checked"] += 1
            if same:
                m.set_ctimes(plan.source_id, [item.record])
                counts["skipped_count"] += 1
            else:
                plan.diff.to_copy.append(CopyItem(item.record, MODIFIED, had_backup=True, prev_sha=item.prev_sha))
                m.set_pending(plan.source_id, [item.record], self.run_id)
                log.info(f"{plan.alias}/{item.record.rel_path}: contents changed without a new date")
        for plan in plans:
            if plan.diff is not None:
                plan.diff.to_copy.sort(key=lambda i: i.record.rel_path)
        m.commit()

    def _already_copied(self, item: CopyItem, dst: Path) -> Optional[str]:
        """A retried file whose copy did reach the drive before an earlier run was cut off
        (only the manifest update was lost): its hash, so it need not be copied again."""
        if item.reason != RETRY:
            return None
        try:
            st = os.stat(dst)
        except OSError:
            return None
        rec = item.record
        if st.st_size != rec.size or abs(st.st_mtime_ns - rec.mtime_ns) > MTIME_TOLERANCE_NS:
            return None
        try:
            return sha256_file(dst, self.cancel)
        except OSError:
            return None

    def _copy_all(self, work: List[Tuple[SourcePlan, CopyItem]], counts: dict, extra: dict) -> None:
        m, log = self._manifest, self._log
        files_total, bytes_total = extra["files_total"], extra["bytes_total"]
        files_done, bytes_base = 0, 0
        uncommitted, last_commit = 0, time.monotonic()

        for plan, item in work:
            self._check_cancel()
            rec = item.record
            label = f"{plan.alias}/{rec.rel_path}"
            src = os.path.join(plan.path, rec.rel_path)
            dst = self.paths.data_file(plan.alias, rec.rel_path)
            ver = self.paths.version_file(self._version_label, plan.alias, rec.rel_path)
            progress = {"bytes": 0}

            def on_chunk(n: int, label=label, progress=progress, files_done=files_done, bytes_base=bytes_base) -> None:
                progress["bytes"] += n
                self._emit("copy", force=False, file=label, files_done=files_done, files_total=files_total,
                           bytes_done=bytes_base + progress["bytes"], bytes_total=bytes_total)

            self._emit("copy", force=False, file=label, files_done=files_done, files_total=files_total,
                       bytes_done=bytes_base, bytes_total=bytes_total)
            recovered = self._already_copied(item, dst)
            if recovered is not None:
                m.mark_backed_up(plan.source_id, rec.rel_path, rec.size, rec.mtime_ns, recovered, self.run_id,
                                 rec.ctime_ns)
                counts["modified_count" if item.had_backup else "new_count"] += 1
                extra["recovered"] += 1
                log.info(f"{label}: already on the drive from the interrupted run; recorded without copying")
                files_done += 1
                bytes_base += rec.size
                uncommitted += 1
                continue
            try:
                result = self._copy_one(src, dst, ver, on_chunk, label, item)
            except SourceChanged:
                extra["deferred"] += 1
                log.warn(f"{label}: kept changing while being copied; it will be copied next time")
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise InsufficientSpace("The destination drive is full") from e
                if not self._drive_ok():
                    raise DriveUnavailable("The destination drive was disconnected during the backup") from e
                if isinstance(e, FileNotFoundError) and not os.path.lexists(src):
                    extra["deferred"] += 1
                    log.warn(f"{label}: deleted from the source before it could be copied")
                else:
                    msg = describe_os_error(e)
                    m.mark_failed(plan.source_id, rec.rel_path, self.run_id, msg)
                    counts["error_count"] += 1
                    if is_privacy_error(e):
                        extra["privacy_errors"] += 1
                    log.error(f"{label}: {msg}")
                    self._emit("error", file=label, message=msg)
            else:
                m.mark_backed_up(plan.source_id, rec.rel_path, result.size, result.mtime_ns,
                                 result.sha256, self.run_id, result.ctime_ns)
                counts["modified_count" if item.had_backup else "new_count"] += 1
                counts["bytes_copied"] += result.size
                if result.versioned_to is not None:
                    extra["versioned"] += 1
                if result.resumed_from:
                    extra["resumed_bytes"] += result.resumed_from
                    log.info(f"{label}: resumed after {format_bytes(result.resumed_from)} copied by an earlier run")
                log.info(f"{'Updated' if item.had_backup else 'Copied'} {label} ({format_bytes(result.size)})")
            files_done += 1
            bytes_base += rec.size
            uncommitted += 1
            if uncommitted >= COMMIT_EVERY_FILES or time.monotonic() - last_commit >= COMMIT_EVERY_SECONDS:
                m.commit()
                uncommitted, last_commit = 0, time.monotonic()
        m.commit()
        self._emit("copy", file=None, files_done=files_done, files_total=files_total,
                   bytes_done=bytes_base, bytes_total=bytes_total)

    def _copy_one(self, src: str, dst: Path, ver: Path, on_chunk, label: str, item: CopyItem) -> CopyResult:
        # A modified file's backup copy is the one recorded; a retried or new one may be a copy
        # whose record was lost, so it is compared by reading it before becoming an "old version".
        known = item.prev_sha if item.reason == MODIFIED else None
        kw = dict(version_path=ver, cancel=self.cancel, on_progress=on_chunk, resumable=True,
                  existing_sha=known, check_existing=known is None)
        try:
            return safe_copy(src, dst, **kw)
        except SourceChanged:
            self._log.info(f"{label}: changed during copy, retrying once")
            return safe_copy(src, dst, **kw)

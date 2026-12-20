"""FastAPI app: the HTTP API the UI talks to. Bound to 127.0.0.1 and guarded by a token."""
from __future__ import annotations

import hmac
import os
import platform
import threading
import time
import webbrowser
from dataclasses import asdict
from pathlib import Path
from typing import Callable, List, Optional

from fastapi import FastAPI, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import APP_NAME, DEVELOPER, __version__
from ..core.config import (VERIFY_MODES, BackupPaths, Settings, SettingsStore, ensure_backup_id,
                           read_backup_id)
from ..core import system
from ..core.drive import (disk_space, filesystem_type, find_backup_drive, format_note, is_available,
                          list_drives)
from ..core.names import sanitize_computer_name
from ..core.errors import (BackupError, DriveUnavailable, InsufficientSpace, JobBusy,
                           SourceUnavailable)
from ..core.manifest import Manifest, now_iso, row_to_dict
from ..core.restorer import RestoreItem, browse, clean_rel_path, restore
from ..core.runner import BackupJob
from ..core import status as status_file
from ..core.verifier import verify
from ..core.comparer import COMPARE_MODES, STATUSES, Comparison, validate_pair
from ..core.syncer import Sync, plan as sync_plan
from .events import EventBus, sse_stream
from .jobs import Job, JobManager

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
TOKEN_HEADER = "x-sbm-token"


class SourceIn(BaseModel):
    path: str


class SettingsIn(BaseModel):
    destination: Optional[str] = None
    computer_name: Optional[str] = None
    exclusions: Optional[List[str]] = None
    verify_mode: Optional[str] = None


class VerifyIn(BaseModel):
    mode: Optional[str] = None


class RestoreItemIn(BaseModel):
    source_id: int
    path: str = ""
    version: Optional[str] = None


class RevealIn(BaseModel):
    source_id: int
    path: str = ""
    version: Optional[str] = None


class QuitIn(BaseModel):
    stop_job: bool = False  # stop a running backup, verify or restore first (safely, as Stop does)


class RestoreIn(BaseModel):
    items: List[RestoreItemIn]
    target: Optional[str] = None
    overwrite: bool = False


class CompareIn(BaseModel):
    source: str
    destination: str
    mode: str = "full"
    ignore_system: bool = True


class PickFolderIn(BaseModel):
    start: str = ""


class SyncIn(BaseModel):
    direction: str  # to_destination or to_source
    scope: str      # missing, incomplete or all


class CompareExportIn(BaseModel):
    folder: Optional[str] = None  # default: the Downloads folder


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status)


QUIT_JOB_WAIT_SECONDS = 30  # how long Exit waits for a stopped job to wind down


def create_app(store: Optional[SettingsStore] = None, token: Optional[str] = None,
               ui_dir: Optional[Path] = UI_DIR, on_quit: Optional[Callable[[], None]] = None) -> FastAPI:
    """on_quit: closes the app (window and server); main.py provides it. None: Exit is unavailable."""
    store = store or SettingsStore()
    bus = EventBus()
    jobs = JobManager(bus)
    app = FastAPI(title=APP_NAME, version=__version__)
    app.state.store, app.state.bus, app.state.jobs, app.state.token = store, bus, jobs, token
    app.state.on_quit = on_quit
    app.state.pick_folder = None  # main.py sets it once the native window exists
    pick_lock = threading.Lock()

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        if token and request.url.path.startswith("/api/"):
            supplied = request.headers.get(TOKEN_HEADER) or request.query_params.get("token") or ""
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                return _error(401, "Missing or invalid token")
        return await call_next(request)

    # -- error mapping ---------------------------------------------------
    for exc_type, status in ((JobBusy, 409), (DriveUnavailable, 409), (InsufficientSpace, 409),
                             (SourceUnavailable, 400), (BackupError, 400), (KeyError, 404),
                             (FileNotFoundError, 404), (ValueError, 400)):
        def handler(request: Request, exc: Exception, status=status):
            msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
            return _error(status, msg)
        app.add_exception_handler(exc_type, handler)

    versions_cache: dict = {"key": None, "bytes": 0}

    def versions_bytes(paths: BackupPaths) -> int:
        """Size of all old versions; recomputed only after a job has finished since last time."""
        key = (str(paths.root), jobs.last.finished_at if jobs.last else None)
        if versions_cache["key"] != key:
            total = 0
            for dirpath, _d, names in os.walk(paths.versions):
                for n in names:
                    try:
                        total += os.lstat(os.path.join(dirpath, n)).st_size
                    except OSError:
                        pass
            versions_cache.update(key=key, bytes=total)
        return versions_cache["bytes"]

    # -- helpers -----------------------------------------------------------
    def resolve_drive() -> tuple:
        """(path of the backup drive if connected else None, problem message or None).

        The drive is recognised by the id inside its backup, not only by its path: if macOS mounts
        it under another name ("KMUNI 1") or Windows gives it another letter, the setting follows it;
        a different drive that happens to have the same name is not used."""
        s = store.get()
        if not s.destination:
            return None, None
        problem = None
        if is_available(s.destination):
            paths = BackupPaths.for_destination(s.destination)
            found = read_backup_id(paths)
            if found is None and not s.backup_id and paths.exists():
                try:  # a backup made before ids existed: give it one now
                    found = ensure_backup_id(paths)
                except OSError:
                    pass
            if not s.backup_id and found:
                store.update(lambda st: setattr(st, "backup_id", found))
            if not s.backup_id or found == s.backup_id:
                return s.destination, None
            problem = (f"The drive at {s.destination} is not your backup drive (its backup is missing or "
                       "different). Connect your backup drive, or choose this one in Settings to start a new "
                       "backup on it.")
        if s.backup_id:
            moved = find_backup_drive(s.backup_id)
            if moved and moved != s.destination:
                store.update(lambda st: setattr(st, "destination", moved))
                return moved, None
        return None, problem

    def settings_ready() -> Settings:
        s = store.get()
        if not s.destination:
            raise BackupError("Choose a destination drive first")
        dest, problem = resolve_drive()
        if dest is None:
            raise DriveUnavailable(problem or f"Destination drive not connected: {s.destination}")
        if not s.sources:
            raise BackupError("Add at least one source folder first")
        return store.get()

    def backup_paths() -> Optional[BackupPaths]:
        dest, _problem = resolve_drive()
        return BackupPaths.for_destination(dest) if dest else None

    # -- state and setup -------------------------------------------------
    @app.get("/api/state")
    def get_state():
        dest, problem = resolve_drive()
        s = store.get()
        computer = store.computer_name()
        drive = {"configured": bool(s.destination), "path": s.destination,
                 "connected": dest is not None, "problem": problem}
        backup = {"exists": False, "last_run": None, "files": 0, "bytes": 0, "unfinished": None}
        aliases, stats = {}, {}
        if drive["connected"]:
            drive.update(disk_space(s.destination))
            drive["fs_type"] = filesystem_type(s.destination)
            drive["format_note"] = format_note(drive["fs_type"])
            paths = BackupPaths.for_destination(s.destination)
            if paths.exists():
                with Manifest(paths.manifest) as m:
                    totals = m.totals()
                    last_run = present_run(m.last_run(computer))
                    pending = m.pending_summary(computer)
                    section = check_status_file(paths, computer, pending)
                    backup = {"exists": True, "root": str(paths.root), "computers": m.list_computers(),
                              "last_run": last_run, **totals,
                              "bytes_by_computer": m.bytes_by_computer(),
                              "versions_bytes": versions_bytes(paths),
                              "status_file": section,
                              "unfinished": unfinished_info(last_run, pending, section)}
                    mine = m.list_sources(computer)
                    aliases = {r["path"]: r["alias"] for r in mine}
                    by_id = m.source_stats(computer)
                    stats = {r["path"]: {**by_id.get(r["id"], {}), "backup_source_id": r["id"]} for r in mine}
        sources = [{**src, "exists": os.path.isdir(src["path"]), "alias": aliases.get(src["path"]),
                    "stats": stats.get(src["path"])}
                   for src in s.sources]
        return {"computer": computer, "system": system.NAME, "file_manager": system.FILE_MANAGER,
                "drive": drive, "backup": backup, "sources": sources, "exclusions": s.exclusions,
                "verify_mode": s.verify_mode, "last_verify": s.last_verify, "jobs": jobs.status()}

    def present_run(row) -> Optional[dict]:
        """A run still marked running while no backup runs was cut off (crash or unplug)."""
        run = row_to_dict(row)
        busy = jobs.current is not None and jobs.current.kind == "backup"
        if run and run["status"] == "running" and not busy:
            run["status"] = "interrupted"
        return run

    def backup_busy() -> bool:
        return jobs.current is not None and jobs.current.kind == "backup"

    def check_status_file(paths: BackupPaths, computer: str, pending: dict) -> Optional[dict]:
        """The plug-in check: read this computer's section of backup-status.json on the drive.
        A "running" section whose heartbeat stopped means the drive was unplugged (or the app closed)
        mid-backup: it is rewritten as "interrupted" so the file on the drive tells the truth too."""
        section = status_file.read(paths, computer)
        if section and not backup_busy() and status_file.is_stale(section):
            section = status_file.mark_interrupted(paths, computer, section, remaining=pending)
        return section

    def unfinished_info(last_run: Optional[dict], pending: dict, section: Optional[dict]) -> Optional[dict]:
        """What an interrupted backup left to do, for the dashboard's "resume" banner.
        The state comes from backup-status.json on the drive (or, for older backups without one,
        the last run); the counts always come from the manifest, which records every file."""
        if backup_busy():
            return None
        if section:
            state = section.get("state")
            if state == "running":  # heartbeat still fresh: another process may be backing up
                return None
            if state == "completed" and not pending["files"]:
                return None
            if state not in status_file.UNFINISHED_STATES and not pending["files"]:
                return None
            return {"files": pending["files"], "bytes": pending["bytes"], "failed": pending["failed"],
                    "reason": "stopped" if state == "cancelled" else "interrupted",
                    "run_id": section.get("run_id"), "phase": section.get("phase"),
                    "progress": section.get("progress"), "message": section.get("message"),
                    "at": section.get("finished_at") or section.get("updated_at"), "from": "status_file"}
        if not pending["files"] or not last_run or last_run["status"] in ("completed", "running"):
            return None
        return {"files": pending["files"], "bytes": pending["bytes"], "failed": pending["failed"],
                "reason": "stopped" if last_run["status"] == "cancelled" else "interrupted",
                "run_id": last_run["id"], "at": last_run["finished_at"] or last_run["started_at"],
                "from": "manifest"}

    @app.post("/api/pick-folder")
    def pick_folder(body: Optional[PickFolderIn] = None):
        """Open the native folder dialog (Finder / File Explorer) of the app window and wait for the choice.
        Done here rather than through pywebview's JavaScript bridge, which the page's Content-Security-Policy
        (no 'unsafe-eval') does not allow. available: false in a plain browser: the page then asks for a path."""
        picker = app.state.pick_folder
        if picker is None:
            return {"available": False, "path": None}
        if not pick_lock.acquire(blocking=False):
            raise BackupError("A folder dialog is already open")
        try:
            start = body.start if body else ""
            start = start if start and os.path.isdir(os.path.expanduser(start)) else ""
            path = picker(os.path.expanduser(start) if start else "")
        finally:
            pick_lock.release()
        return {"available": True, "path": path or None}

    @app.get("/api/drives")
    def get_drives():
        return [d.to_dict() for d in list_drives()]

    @app.get("/api/suggested-folders")
    def suggested_folders():
        """Common folders to back up, for the setup wizard (those that exist on this computer)."""
        home = Path.home()
        names = ["Documents", "Desktop", "Pictures", "Movies", "Videos", "Music", "Downloads"]
        return [{"name": n, "path": str(home / n)} for n in names if (home / n).is_dir()]

    @app.get("/api/settings")
    def get_settings():
        return asdict(store.get())

    @app.put("/api/settings")
    def put_settings(body: SettingsIn):
        changes = body.model_dump(exclude_unset=True)
        if changes.get("destination"):
            dest = os.path.abspath(os.path.expanduser(changes["destination"]))
            if not os.path.isdir(dest):
                raise ValueError(f"Not a folder: {dest}")
            changes["destination"] = dest
        if "verify_mode" in changes and changes["verify_mode"] not in VERIFY_MODES:
            raise ValueError(f"verify_mode must be one of {VERIFY_MODES}")
        if "computer_name" in changes:
            if not (changes["computer_name"] or "").strip():
                raise ValueError("Computer name cannot be empty")
            changes["computer_name"] = sanitize_computer_name(changes["computer_name"])
        if "exclusions" in changes:
            changes["exclusions"] = [e.strip() for e in changes["exclusions"] or [] if e.strip()]

        if changes.get("destination"):
            # Remember which backup this drive holds (None until its first backup creates one).
            changes["backup_id"] = read_backup_id(BackupPaths.for_destination(changes["destination"]))

        def apply(s: Settings) -> None:
            for k, v in changes.items():
                setattr(s, k, v)
        return asdict(store.update(apply))

    @app.post("/api/sources", status_code=201)
    def add_source(body: SourceIn):
        path = os.path.abspath(os.path.expanduser(body.path)).rstrip("/") or "/"
        if not os.path.isdir(path):
            raise SourceUnavailable(f"Not a folder: {path}")
        s = store.get()
        if s.destination:
            root = os.path.realpath(BackupPaths.for_destination(s.destination).root)
            real = os.path.realpath(path)
            if real == root or real.startswith(root + os.sep):
                raise BackupError("A source cannot be inside the backup folder")
        if any(src["path"] == path for src in s.sources):
            raise BackupError(f"Already added: {path}")
        entry = {}

        def apply(st: Settings) -> None:
            entry.update(id=st.next_source_id, path=path)
            st.sources.append(dict(entry))
            st.next_source_id += 1
        store.update(apply)
        return entry

    @app.delete("/api/sources/{source_id}")
    def remove_source(source_id: int):
        if not any(src["id"] == source_id for src in store.get().sources):
            raise KeyError(f"Unknown source id {source_id}")
        store.update(lambda st: setattr(st, "sources", [x for x in st.sources if x["id"] != source_id]))
        return {"removed": source_id, "note": "Files already in the backup are kept"}

    # -- backup runs -------------------------------------------------------
    @app.post("/api/preview")
    def post_preview(details: bool = False):
        s = settings_ready()
        with jobs.exclusive("preview") as job:
            return BackupJob(s.destination, s.source_paths(), s.exclusions,
                             on_event=lambda ev: bus.publish({**ev, "job": "preview"}),
                             cancel=job.cancel, computer=store.computer_name()).preview(details)

    @app.post("/api/runs", status_code=202)
    def start_run():
        s = settings_ready()

        def prepare(job: Job) -> None:
            if not s.computer_name:  # pin this computer's folder name on first backup
                store.update(lambda st: None)
            bj = BackupJob(s.destination, s.source_paths(), s.exclusions, on_event=bus.publish,
                           cancel=job.cancel, computer=store.computer_name())
            job.run_id = bj.start()
            job.payload = bj
            if bj.backup_id and store.get().backup_id != bj.backup_id:  # first backup on this drive
                store.update(lambda st: setattr(st, "backup_id", bj.backup_id))

        job = jobs.start("backup", lambda job: job.payload.execute(), prepare)
        return {"run_id": job.run_id, "job": job.to_dict()}

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: int):
        job = jobs.cancel_current(run_id)
        if job is None:
            raise KeyError(f"Run {run_id} is not running")
        return {"cancelling": run_id}

    @app.post("/api/jobs/current/cancel")
    def cancel_current_job():
        job = jobs.cancel_current()
        if job is None:
            raise KeyError("No job is running")
        return {"cancelling": job.kind, "job_id": job.id}

    @app.get("/api/jobs/current")
    def current_job():
        return jobs.status()

    @app.get("/api/runs")
    def list_runs(limit: int = Query(100, ge=1, le=1000), all_computers: bool = False):
        paths = backup_paths()
        if paths is None or not paths.exists():
            return []
        with Manifest(paths.manifest) as m:
            return [present_run(r) for r in m.list_runs(limit, None if all_computers else store.computer_name())]

    @app.get("/api/failures")
    def list_failures():
        """Files the last runs could not copy, with the reason. They are retried on the next run."""
        paths = backup_paths()
        if paths is None or not paths.exists():
            return []
        with Manifest(paths.manifest) as m:
            return [dict(r) for r in m.failures(store.computer_name())]

    @app.get("/api/runs/{run_id}/log", response_class=PlainTextResponse)
    def run_log(run_id: int):
        paths = backup_paths()
        if paths is None:
            raise DriveUnavailable("Destination drive not connected")
        try:
            return PlainTextResponse(paths.run_log(run_id).read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            raise KeyError(f"No log for run {run_id}")

    @app.get("/api/events")
    async def events(request: Request):
        return StreamingResponse(sse_stream(bus, request.is_disconnected), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # -- verify and restore ------------------------------------------------
    @app.post("/api/verify", status_code=202)
    def start_verify(body: Optional[VerifyIn] = None):
        s = store.get()
        paths = backup_paths()
        if paths is None or not paths.exists():
            raise DriveUnavailable("No backup on a connected drive to verify")
        mode = (body.mode if body and body.mode else s.verify_mode)
        if mode not in VERIFY_MODES:
            raise ValueError(f"mode must be one of {VERIFY_MODES}")

        def work(job: Job) -> dict:
            report = verify(str(paths.root.parent), mode, job.cancel, bus.publish)
            if report["status"] == "completed":  # remembered for the dashboard's "Last verified"
                summary = {k: report[k] for k in ("mode", "checked", "ok", "mismatched_count", "missing_count")}
                store.update(lambda st: setattr(st, "last_verify", {**summary, "at": now_iso()}))
            return report

        job = jobs.start("verify", work)
        return {"job": job.to_dict(), "mode": mode}

    @app.get("/api/browse")
    def get_browse(source_id: Optional[int] = None, path: str = ""):
        paths = backup_paths()
        if paths is None:
            raise DriveUnavailable("Destination drive not connected")
        return browse(store.get().destination, source_id, path)

    @app.post("/api/restore", status_code=202)
    def start_restore(body: RestoreIn):
        paths = backup_paths()
        if paths is None or not paths.exists():
            raise DriveUnavailable("No backup on a connected drive to restore from")
        if not body.items:
            raise ValueError("Choose at least one file or folder to restore")
        dest = store.get().destination
        items = [RestoreItem(i.source_id, i.path, i.version) for i in body.items]
        job = jobs.start("restore", lambda job: restore(dest, items, body.target, body.overwrite,
                                                        job.cancel, bus.publish))
        return {"job": job.to_dict()}

    def backup_item(source_id: int, path: str, version: Optional[str]) -> Path:
        paths = backup_paths()
        if paths is None or not paths.exists():
            raise DriveUnavailable("Destination drive not connected")
        with Manifest(paths.manifest) as m:
            src = m.get_source(source_id)
        if src is None:
            raise KeyError(f"Unknown source id {source_id}")
        rel = clean_rel_path(path)
        target = (paths.version_file(clean_rel_path(version), src["alias"], rel) if version
                  else paths.data_file(src["alias"], rel))
        if not target.exists():
            raise FileNotFoundError(f"Not found in the backup: {src['alias']}/{rel}")
        return target

    @app.get("/api/file")
    def get_file(source_id: int, path: str, version: Optional[str] = None, download: bool = False):
        """Stream a backed-up file (or an old version) for the in-app preview. Supports Range for video."""
        target = backup_item(source_id, path, version)
        if not target.is_file():
            raise ValueError("Not a file")
        name = os.path.basename(clean_rel_path(path))
        return FileResponse(str(target), filename=name,
                            content_disposition_type="attachment" if download else "inline")

    @app.post("/api/reveal")
    def reveal_item(body: RevealIn):
        """Show a backed-up file or folder in Finder / File Explorer."""
        target = backup_item(body.source_id, body.path, body.version)
        system.reveal(str(target))
        return {"revealed": str(target), "in": system.FILE_MANAGER}

    @app.post("/api/drives/eject")
    def eject_drive():
        dest, _problem = resolve_drive()
        if dest is None:
            raise DriveUnavailable("No destination drive connected")
        with jobs.exclusive("eject"):
            try:
                system.eject(dest)
            except OSError as e:
                raise BackupError(f"Could not eject: {e}")
        return {"ejected": dest}

    # -- compare two folders ---------------------------------------------------
    # Its own lane: a comparison only reads, so it never blocks (or is blocked by) a backup,
    # verify or restore, and it does not appear in the backup job card.
    compares = JobManager(bus)
    app.state.compares = compares
    compare_state: dict = {"last": None, "sync": None}  # last Comparison (for paging, export, copy); last copy result

    def compare_result() -> Comparison:
        c = compare_state["last"]
        if c is None or not c.summary:
            raise KeyError("No comparison yet. Choose two folders and press Compare now.")
        return c

    @app.post("/api/compare", status_code=202)
    def start_compare(body: CompareIn):
        if body.mode not in COMPARE_MODES:
            raise ValueError(f"mode must be one of {COMPARE_MODES}")
        validate_pair(body.source, body.destination)  # clear errors before anything starts

        def prepare(job: Job) -> None:
            job.payload = Comparison(body.source, body.destination, body.mode, body.ignore_system,
                                     cancel=job.cancel, on_event=bus.publish)

        def work(job: Job) -> dict:
            c = job.payload
            try:
                summary = c.run()
            except Exception as e:  # never leave the page waiting: report it as a failed comparison
                summary = {"status": "failed", "message": str(e)}
                bus.publish({"type": "compare_done", "job": "compare", **summary})
            compare_state["last"] = c
            return summary

        job = compares.start("compare", work, prepare)
        return {"job": job.to_dict()}

    @app.get("/api/compare")
    def compare_status():
        """The running comparison (if any) and the summary of the last finished one."""
        cur = compares.current
        last = compare_state["last"]
        return {"running": cur is not None,
                "job": cur.to_dict() if cur else None,
                "summary": last.summary if last is not None and last.summary else None,
                "sync": compare_state["sync"]}

    @app.post("/api/compare/sync/preview")
    def preview_sync(body: SyncIn):
        """What Copy / Merge would do, from the last comparison. Writes nothing."""
        p = sync_plan(compare_result(), body.direction, body.scope)
        p["action_count"] = len(p.pop("actions"))
        return p

    @app.post("/api/compare/sync", status_code=202)
    def start_sync(body: SyncIn):
        """Copy missing and/or differing files one way. Files only in the target are kept; replaced
        files are moved to <target>/.compare-replaced/<date time>/ first."""
        c = compare_result()

        def prepare(job: Job) -> None:
            job.payload = Sync(c, body.direction, body.scope, cancel=job.cancel, on_event=bus.publish)
            if not job.payload.plan["actions"]:
                raise BackupError("Nothing to copy for this choice")

        def work(job: Job) -> dict:
            try:
                result = job.payload.run()
            except Exception as e:  # never leave the page waiting
                result = {"type": "sync", "status": "failed", "message": str(e)}
                bus.publish({**result, "type": "sync_done", "job": "compare"})
            compare_state["sync"] = {**result, "finished_at": now_iso()}
            return result

        job = compares.start("sync", work, prepare)
        return {"job": job.to_dict()}

    @app.post("/api/compare/cancel")
    def cancel_compare():
        job = compares.cancel_current()
        if job is None:
            raise KeyError("No comparison or copy is running")
        return {"cancelling": job.kind}

    def _filter(rows: list, status: str, q: str, folder: Optional[str], key: str = "path") -> list:
        wanted = {s for s in (status or "").split(",") if s}
        bad = wanted - set(STATUSES) - {"problems"}
        if bad:
            raise ValueError(f"Unknown status: {', '.join(sorted(bad))}")
        if "problems" in wanted:
            wanted |= {"different", "missing", "extra", "type_mismatch", "error"}
        needle = (q or "").strip().lower()
        prefix = (folder or "").strip("/")
        out = []
        for r in rows:
            if wanted and r["status"] not in wanted:
                continue
            if prefix and not (r[key] == prefix or r[key].startswith(prefix + "/")):
                continue
            if needle and needle not in r[key].lower():
                continue
            out.append(r)
        return out

    @app.get("/api/compare/folders")
    def compare_folders(status: str = "", q: str = "", folder: Optional[str] = None,
                        offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=5000)):
        rows = _filter(compare_result().folders, status, q, folder)
        return {"total": len(rows), "offset": offset, "rows": rows[offset:offset + limit]}

    @app.get("/api/compare/files")
    def compare_files(status: str = "", q: str = "", folder: Optional[str] = None,
                      offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=5000)):
        rows = _filter(compare_result().items, status, q, folder)
        return {"total": len(rows), "offset": offset, "rows": rows[offset:offset + limit]}

    @app.post("/api/compare/export")
    def export_compare(body: Optional[CompareExportIn] = None):
        """Save the full report (CSV of every item + readable summary) and show it in the file manager."""
        c = compare_result()
        folder = body.folder if body and body.folder else None
        if not folder:
            downloads = Path.home() / "Downloads"
            folder = str(downloads if downloads.is_dir() else Path.home())
        folder = os.path.abspath(os.path.expanduser(folder))
        try:
            files = c.export(folder)
        except OSError as e:
            raise BackupError(f"Could not save the report in {folder}: {e.strerror or e}")
        try:
            system.reveal(files["summary"])
        except Exception:
            pass  # saving worked; showing it is a convenience
        return {**files, "folder": folder, "in": system.FILE_MANAGER}

    # -- about, help and exit ------------------------------------------------
    @app.get("/api/about")
    def about():
        return {"name": APP_NAME, "version": __version__, "developer": DEVELOPER, "owner": DEVELOPER,
                "system": system.NAME, "os": platform.platform(terse=True), "python": platform.python_version()}

    @app.post("/api/help/open")
    def open_help(request: Request):
        """Open the user manual in the default web browser (to read side by side or print)."""
        url = str(request.base_url) + "help/user-manual.html"
        if not webbrowser.open(url):
            raise BackupError(f"Could not open a browser. The manual is at {url}")
        return {"opened": url}

    @app.post("/api/app/quit", status_code=202)
    def quit_app(body: Optional[QuitIn] = None):
        """Close Smart Backup Manager. A running job is refused unless stop_job, which stops it the
        safe way (as the Stop button does) and waits for it to record where it stopped."""
        quit_hook = app.state.on_quit
        if quit_hook is None:
            raise BackupError("Exit is not available here. Close the window or press Ctrl-C.")
        current = jobs.current
        if current is not None and not (body and body.stop_job):
            raise JobBusy(f"A {current.kind} is running. Stop it first, or exit with stop_job.")
        if current is not None:
            jobs.cancel_current()

        def close() -> None:
            deadline = time.monotonic() + QUIT_JOB_WAIT_SECONDS
            while jobs.current is not None and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(0.3)  # let this response reach the window first
            quit_hook()

        threading.Thread(target=close, name="sbm-quit", daemon=True).start()
        return {"quitting": True, "stopping": current.kind if current is not None else None}

    # -- UI ----------------------------------------------------------------
    if ui_dir is not None and (Path(ui_dir) / "index.html").exists():
        app.mount("/", StaticFiles(directory=str(ui_dir), html=True), name="ui")

    return app

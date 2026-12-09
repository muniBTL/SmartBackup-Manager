"""Command line entry point: drive the engine without the UI.

  python -m smartbackup.cli preview  --dest /Volumes/MyDrive ~/Documents ~/Pictures
  python -m smartbackup.cli backup   --dest /Volumes/MyDrive ~/Documents ~/Pictures
  python -m smartbackup.cli verify   --dest /Volumes/MyDrive [--full]
  python -m smartbackup.cli history  --dest /Volumes/MyDrive
  python -m smartbackup.cli status   --dest /Volumes/MyDrive
  python -m smartbackup.cli log      --dest /Volumes/MyDrive 3
  python -m smartbackup.cli browse   --dest /Volumes/MyDrive [--source-id 1 --path sub/folder]
  python -m smartbackup.cli restore  --dest /Volumes/MyDrive --source-id 1 --path sub/file.txt --to ~/Restored
  python -m smartbackup.cli drives
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from typing import List, Optional

from .core import system
from .core.config import DEFAULT_EXCLUSIONS, BackupPaths, format_bytes
from .core.drive import list_drives
from .core.errors import BackupError
from .core.manifest import Manifest
from .core.restorer import RestoreItem, browse, restore
from .core.runner import BackupJob
from .core.verifier import verify
from .core import status as status_file


class Progress:
    """One updating status line on stderr."""

    def __init__(self, quiet: bool = False):
        self.quiet = quiet or not sys.stderr.isatty()
        self._last = 0.0

    def __call__(self, ev: dict) -> None:
        if self.quiet or ev.get("type") == "done":
            return
        now = time.monotonic()
        if now - self._last < 0.2:
            return
        self._last = now
        if ev.get("type") == "scan":
            line = f"Scanning {ev.get('source')}: {ev.get('files_scanned', 0)} files"
        elif "files_total" in ev:
            pct = 100 * ev.get("bytes_done", 0) / ev["bytes_total"] if ev.get("bytes_total") else 100
            line = (f"{pct:5.1f}%  {ev.get('files_done', 0)}/{ev['files_total']} files  "
                    f"{format_bytes(ev.get('bytes_done', 0))}/{format_bytes(ev.get('bytes_total', 0))}  "
                    f"{(ev.get('file') or '')[-60:]}")
        else:
            return
        sys.stderr.write("\r\033[K" + line)
        sys.stderr.flush()

    def end(self) -> None:
        if not self.quiet:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()


def _cancel_on_ctrl_c() -> threading.Event:
    cancel = threading.Event()

    def handler(signum, frame):
        if cancel.is_set():
            raise KeyboardInterrupt
        sys.stderr.write("\nCancelling after the current file... (Ctrl-C again to force)\n")
        cancel.set()

    signal.signal(signal.SIGINT, handler)
    return cancel


def _exclusions(args) -> List[str]:
    ex = [] if args.no_default_exclusions else list(DEFAULT_EXCLUSIONS)
    return ex + list(args.exclude or [])


def _print(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))


def cmd_preview(args) -> int:
    job = BackupJob(args.dest, args.sources, _exclusions(args), on_event=Progress(args.json), computer=args.computer)
    res = job.preview()
    if args.json:
        _print(res, True)
        return 0
    t = res["totals"]
    for s in res["sources"]:
        if s.get("error"):
            print(f"  {s['path']}: ERROR {s['error']}")
        else:
            print(f"  {s['path']}: {s['new']} new, {s['modified']} modified, {s['retry']} retry, "
                  f"{s['unchanged']} unchanged, {s['missing']} missing ({format_bytes(s['bytes_to_copy'])})"
                  + (f", {s['to_check']} to check" if s.get("to_check") else ""))
    print(f"To copy: {t['files_to_copy']} files, {format_bytes(t['bytes_to_copy'])}. "
          f"Free on drive: {format_bytes(res['free_bytes'])}"
          + ("" if res["enough_space"] else "  ** NOT ENOUGH SPACE **"))
    if res["format_note"]:
        print(f"Note: {res['format_note']}")
    if t["cloud_not_downloaded"]:
        print(f"Note: {t['cloud_not_downloaded']} online-only iCloud/OneDrive files are not downloaded and will be skipped.")
    if t["scan_errors"]:
        print(f"Note: {t['scan_errors']} items could not be read.")
    return 0 if res["enough_space"] else 2


def cmd_backup(args) -> int:
    progress = Progress(args.json)
    job = BackupJob(args.dest, args.sources, _exclusions(args), on_event=progress, cancel=_cancel_on_ctrl_c(),
                    computer=args.computer)
    res = job.run()
    progress.end()
    if args.json:
        _print(res, True)
    else:
        print(f"Run {res['run_id']} ({res['kind']}, {res['computer']}): {res['status'].upper()}"
              + (f" - {res['message']}" if res["message"] else ""))
        print(f"  new {res['new_count']}, modified {res['modified_count']}, unchanged {res['skipped_count']}, "
              f"missing at source {res['missing']}, errors {res['error_count']}, "
              f"copied {format_bytes(res['bytes_copied'])} in {res['duration_s']}s")
        if res["deferred"]:
            print(f"  {res['deferred']} file(s) changed during copy and will be copied next time")
        if res["privacy_errors"]:
            print(f"  Some files were blocked: {system.PRIVACY_HINT}")
        print(f"  Log: {res['log']}")
    if res["status"] == "completed":
        return 3 if res["error_count"] else 0  # 3: finished, but some files could not be copied
    return 130 if res["status"] == "cancelled" else 1


def cmd_verify(args) -> int:
    progress = Progress(args.json)
    res = verify(args.dest, "full" if args.full else "quick", cancel=_cancel_on_ctrl_c(), on_event=progress)
    progress.end()
    if args.json:
        _print(res, True)
    else:
        print(f"Verify ({res['mode']}): {res['status']}; {res['checked']} checked, {res['ok']} ok, "
              f"{res['mismatched_count']} mismatched, {res['missing_count']} missing")
        for m in res["mismatched"][:20]:
            print(f"  MISMATCH {m['file']}: {m['problem']}")
        for f in res["missing"][:20]:
            print(f"  MISSING  {f}")
    return 0 if res["status"] == "completed" and not (res["mismatched_count"] or res["missing_count"]) else 1


def _open_manifest(dest: str) -> Manifest:
    paths = BackupPaths.for_destination(dest)
    if not paths.exists():
        raise BackupError(f"No backup found at {paths.root}")
    return Manifest(paths.manifest)


def cmd_history(args) -> int:
    with _open_manifest(args.dest) as m:
        runs = [dict(r) for r in m.list_runs(args.limit)]
    if args.json:
        _print(runs, True)
        return 0
    print(f"{'Run':>4}  {'Computer':16}  {'Started':25}  {'Kind':11}  {'Status':9}  {'New':>6}  {'Mod':>5}  {'Same':>7}  {'Err':>4}  Copied")
    for r in runs:
        print(f"{r['id']:>4}  {r['computer'][:16]:16}  {r['started_at']:25}  {r['kind']:11}  {r['status']:9}  {r['new_count']:>6}  "
              f"{r['modified_count']:>5}  {r['skipped_count']:>7}  {r['error_count']:>4}  {format_bytes(r['bytes_copied'])}")
    return 0


def cmd_status(args) -> int:
    """Show backup-status.json: where the latest backup of each computer stands."""
    paths = BackupPaths.for_destination(args.dest)
    data = status_file.read_all(paths)
    computers = data.get("computers") or {}
    if args.json:
        _print(data, True)
        return 0
    if not computers:
        print(f"No status file at {paths.status}")
        return 1
    for name, sec in sorted(computers.items()):
        state = sec.get("state")
        if status_file.is_stale(sec):
            state = "interrupted (no heartbeat since " + str(sec.get("updated_at")) + ")"
        p, r = sec.get("progress") or {}, sec.get("remaining") or {}
        print(f"{name}: {state}" + (f", {sec['phase']}" if sec.get("phase") else "")
              + f"  (run {sec.get('run_id')}, {sec.get('kind')}, updated {sec.get('updated_at')})")
        if p.get("files_total"):
            print(f"  progress: {p.get('files_done', 0)}/{p['files_total']} files, "
                  f"{format_bytes(p.get('bytes_done', 0))}/{format_bytes(p.get('bytes_total', 0))}")
        if r.get("files") or r.get("failed"):
            print(f"  remaining: {r.get('files', 0)} files ({format_bytes(r.get('bytes', 0))}), "
                  f"{r.get('failed', 0)} failed; the next backup resumes with these")
        if sec.get("message"):
            print(f"  {sec['message']}")
        print(f"  last completed: {sec.get('last_completed_at') or 'never'}")
    return 0


def cmd_log(args) -> int:
    path = BackupPaths.for_destination(args.dest).run_log(args.run_id)
    try:
        print(path.read_text(encoding="utf-8"), end="")
    except FileNotFoundError:
        print(f"No log for run {args.run_id}", file=sys.stderr)
        return 1
    return 0


def cmd_browse(args) -> int:
    res = browse(args.dest, args.source_id, args.path or "")
    if args.json:
        _print(res, True)
        return 0
    if "sources" in res:
        for s in res["sources"]:
            print(f"  [{s['id']}] {s['alias']:32} {s['files']:>8} files   {s['path']}")
        if res["versions"]:
            print(f"Versions: {', '.join(res['versions'][:10])}" + (" ..." if len(res["versions"]) > 10 else ""))
        return 0
    for d in res["dirs"]:
        print(f"  {d['name']}/  ({d['files']} files, {format_bytes(d['bytes'])})")
    for f in res["files"]:
        extra = f"  versions: {', '.join(f['versions'])}" if f["versions"] else ""
        flag = "  (deleted at source)" if f["state"] == "missing_at_source" else ""
        print(f"  {f['name']}  {format_bytes(f['size'])}{flag}{extra}")
    return 0


def cmd_restore(args) -> int:
    progress = Progress(args.json)
    res = restore(args.dest, [RestoreItem(args.source_id, args.path or "", args.version)], args.to,
                  overwrite=args.overwrite, cancel=_cancel_on_ctrl_c(), on_event=progress)
    progress.end()
    if args.json:
        _print(res, True)
    else:
        print(f"Restore {res['status']}: {res['restored']} file(s), {format_bytes(res['bytes_restored'])} "
              f"to {res['target']}")
        if res["skipped_existing"]:
            print(f"  {len(res['skipped_existing'])} skipped because they already exist (use --overwrite)")
        for e in res["errors"][:20]:
            print(f"  ERROR {e['file']}: {e['error']}")
        for f in res["hash_mismatches"][:20]:
            print(f"  HASH MISMATCH {f}")
    return 0 if res["status"] == "completed" and not res["errors"] and not res["hash_mismatches"] else 1


def cmd_drives(args) -> int:
    drives = [d.to_dict() for d in list_drives()]
    if args.json:
        _print(drives, True)
    elif not drives:
        print("No external drives found under /Volumes")
    else:
        for d in drives:
            print(f"  {d['name']:20} {d['fs_type']:8} {format_bytes(d['free_bytes']):>10} free of "
                  f"{format_bytes(d['total_bytes']):>10}  {d['path']}" + ("" if d["writable"] else "  (read-only)")
                  + ("" if d["cross_platform"] else "  (not exFAT: Mac-only or Windows-only)"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="smartbackup", description="Smart Backup Manager (command line)")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    sub = p.add_subparsers(dest="command", required=True)

    def with_dest(sp):
        sp.add_argument("--dest", required=True, help="destination drive or folder, e.g. /Volumes/MyDrive")
        return sp

    for name, fn, help_ in (("preview", cmd_preview, "dry run: show what would be copied"),
                            ("backup", cmd_backup, "run a backup")):
        sp = with_dest(sub.add_parser(name, help=help_))
        sp.add_argument("sources", nargs="+", help="source folders")
        sp.add_argument("--exclude", action="append", metavar="PATTERN", help="extra exclusion (repeatable)")
        sp.add_argument("--no-default-exclusions", action="store_true")
        sp.add_argument("--computer", help="computer folder name on the drive (default: this computer's name)")
        sp.set_defaults(fn=fn)

    sp = with_dest(sub.add_parser("verify", help="check the backup against the manifest"))
    sp.add_argument("--full", action="store_true", help="re-hash every file (slow)")
    sp.set_defaults(fn=cmd_verify)

    sp = with_dest(sub.add_parser("status", help="show where the latest backup stands (backup-status.json)"))
    sp.set_defaults(fn=cmd_status)

    sp = with_dest(sub.add_parser("history", help="list runs"))
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(fn=cmd_history)

    sp = with_dest(sub.add_parser("log", help="print a run's log"))
    sp.add_argument("run_id", type=int)
    sp.set_defaults(fn=cmd_log)

    sp = with_dest(sub.add_parser("browse", help="list sources, or a folder in the backup"))
    sp.add_argument("--source-id", type=int)
    sp.add_argument("--path", default="")
    sp.set_defaults(fn=cmd_browse)

    sp = with_dest(sub.add_parser("restore", help="copy files back from the backup"))
    sp.add_argument("--source-id", type=int, required=True)
    sp.add_argument("--path", default="", help="file or folder inside the source (default: all)")
    sp.add_argument("--version", help="version folder name, from browse (default: current copy)")
    sp.add_argument("--to", help="target folder (default: ~/SmartBackup Restores/<time>)")
    sp.add_argument("--overwrite", action="store_true")
    sp.set_defaults(fn=cmd_restore)

    sp = sub.add_parser("drives", help="list mounted external drives")
    sp.set_defaults(fn=cmd_drives)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (BackupError, KeyError, ValueError, FileNotFoundError) as e:
        msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        print(f"Error: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

"""Compare two folders: a source (the master copy) and a destination (the copy being checked).

Read-only: neither folder is ever written to. Every file and folder under both is visited and
classified, then rolled up into a per-folder report and an overall summary.

Modes
  full   Same-size files are read and compared by fingerprint (SHA-256). Proves the contents match.
  quick  Size and modified date only (within 2 s, as FAT/exFAT drives store times coarsely).

File statuses
  identical      in both, same contents (full) or same size and date (quick)
  different      in both, but size, contents or (quick mode) modified date differ
  missing        only in the source: the destination lacks it
  extra          only in the destination: not in the master copy
  type_mismatch  a file on one side, a folder (or link) on the other
  error          could not be read on one side or both
  skipped        cloud-only placeholder (iCloud / OneDrive) in either folder: not downloaded to read it
"""
from __future__ import annotations

import csv
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import system
from .copier import sha256_file
from .errors import BackupError, Cancelled, SourceUnavailable, describe_os_error
from .scanner import ExclusionMatcher

COMPARE_MODES = ("full", "quick")
MTIME_TOLERANCE_NS = 2_000_000_000
STATUSES = ("identical", "different", "missing", "extra", "type_mismatch", "error", "skipped")
PROBLEM_STATUSES = ("different", "missing", "extra", "type_mismatch", "error")

# Files the operating system makes by itself; ignored when ignore_system is on.
SYSTEM_PATTERNS: List[str] = [
    ".DS_Store", "._*", ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", ".localized", "Icon\r",
    "Thumbs.db", "ehthumbs.db", "desktop.ini", "$RECYCLE.BIN", "System Volume Information",
]

# Where Copy / Merge keeps the files it replaced (see syncer.py): never part of a comparison.
SAFETY_DIR = ".compare-replaced"

FILE, DIR, LINK, CLOUD, OTHER = "file", "folder", "link", "cloud", "other"


@dataclass
class Entry:
    kind: str
    size: int = 0
    mtime_ns: int = 0
    target: Optional[str] = None  # symlink target


@dataclass
class Tree:
    root: str
    entries: Dict[str, Entry]
    errors: Dict[str, str]          # rel path -> message (unreadable folders or files)
    ignored: int = 0

    @property
    def files(self) -> int:
        return sum(1 for e in self.entries.values() if e.kind != DIR)

    @property
    def folders(self) -> int:
        return sum(1 for e in self.entries.values() if e.kind == DIR)

    @property
    def bytes(self) -> int:
        return sum(e.size for e in self.entries.values() if e.kind == FILE)


def parent_of(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def ancestors(rel: str) -> Iterable[str]:
    """"" (the top folder) and every folder above rel: "a/b/c.txt" -> "", "a", "a/b"."""
    yield ""
    parts = rel.split("/")[:-1]
    for i in range(1, len(parts) + 1):
        yield "/".join(parts[:i])


def walk(root: str, matcher: ExclusionMatcher, cancel: threading.Event,
         on_progress: Optional[Callable[[int], None]] = None) -> Tree:
    """Every file, folder and link under root. Links are recorded, never followed."""
    tree = Tree(root=root, entries={}, errors={})
    stack = [""]
    seen = 0
    while stack:
        if cancel.is_set():
            raise Cancelled()
        rel_dir = stack.pop()
        abs_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            it = os.scandir(abs_dir)
        except OSError as e:
            if not rel_dir:
                raise SourceUnavailable(f"Cannot read {root}: {describe_os_error(e)}") from e
            tree.errors[rel_dir] = f"Folder cannot be read: {describe_os_error(e)}"
            continue
        with it:
            for entry in it:
                name = entry.name
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if matcher.excluded(name, rel):
                    tree.ignored += 1
                    continue
                try:
                    if entry.is_symlink():
                        tree.entries[rel] = Entry(LINK, target=os.readlink(entry.path))
                    elif entry.is_dir(follow_symlinks=False):
                        tree.entries[rel] = Entry(DIR)
                        stack.append(rel)
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        cloud = system.is_cloud_placeholder_name(name) or system.is_cloud_placeholder_stat(st)
                        tree.entries[rel] = Entry(CLOUD if cloud else FILE, st.st_size, st.st_mtime_ns)
                    else:
                        tree.entries[rel] = Entry(OTHER)
                except OSError as e:
                    tree.errors[rel] = describe_os_error(e)
                    continue
                seen += 1
                if on_progress is not None and seen % 500 == 0:
                    on_progress(seen)
    if on_progress is not None:
        on_progress(seen)
    return tree


def _iso_ns(ns: int) -> Optional[str]:
    return datetime.fromtimestamp(ns / 1e9).isoformat(timespec="seconds") if ns else None


def _newer(a: Entry, b: Entry) -> Optional[str]:
    if abs(a.mtime_ns - b.mtime_ns) <= MTIME_TOLERANCE_NS:
        return None
    return "source" if a.mtime_ns > b.mtime_ns else "destination"


def validate_pair(source: str, destination: str) -> Tuple[str, str]:
    """Absolute, existing, distinct, not nested. Raises ValueError with a readable message."""
    if not (source or "").strip() or not (destination or "").strip():
        raise ValueError("Choose both a source folder and a destination folder")
    src = os.path.abspath(os.path.expanduser(source.strip()))
    dst = os.path.abspath(os.path.expanduser(destination.strip()))
    for label, p in (("Source", src), ("Destination", dst)):
        if not os.path.exists(p):
            raise ValueError(f"{label} folder not found: {p}")
        if not os.path.isdir(p):
            raise ValueError(f"{label} is not a folder: {p}")
    rs, rd = os.path.realpath(src), os.path.realpath(dst)
    if rs == rd:
        raise ValueError("Source and destination are the same folder")
    if rd.startswith(rs.rstrip(os.sep) + os.sep):
        raise ValueError("The destination is inside the source folder. Choose two separate folders.")
    if rs.startswith(rd.rstrip(os.sep) + os.sep):
        raise ValueError("The source is inside the destination folder. Choose two separate folders.")
    return src, dst


class Comparison:
    """One comparison run. Call run(); read .summary, .folders and .items afterwards."""

    def __init__(self, source: str, destination: str, mode: str = "full", ignore_system: bool = True,
                 cancel: Optional[threading.Event] = None,
                 on_event: Optional[Callable[[dict], None]] = None):
        if mode not in COMPARE_MODES:
            raise ValueError(f"mode must be one of {COMPARE_MODES}")
        self.source, self.destination = validate_pair(source, destination)
        self.mode = mode
        self.ignore_system = ignore_system
        self.cancel = cancel or threading.Event()
        self.on_event = on_event
        self.items: List[dict] = []       # one per file, link or mismatched entry, sorted by path
        self.folders: List[dict] = []     # one per folder (including the top folder ""), sorted by path
        self.summary: dict = {}
        self._last_emit = 0.0

    # -- progress ----------------------------------------------------------
    def _emit(self, event: dict, force: bool = False) -> None:
        if self.on_event is None:
            return
        now = time.monotonic()
        if force or now - self._last_emit >= 0.15:
            self._last_emit = now
            try:
                self.on_event({"job": "compare", **event})
            except Exception:
                pass

    # -- main --------------------------------------------------------------
    def run(self) -> dict:
        started = time.monotonic()
        started_at = datetime.now().isoformat(timespec="seconds")
        status, message = "completed", None
        src_tree = dst_tree = None
        try:
            matcher = ExclusionMatcher((SYSTEM_PATTERNS if self.ignore_system else []) + [SAFETY_DIR])
            self._emit({"type": "compare", "phase": "scan_source", "scanned": 0}, force=True)
            src_tree = walk(self.source, matcher, self.cancel,
                            lambda n: self._emit({"type": "compare", "phase": "scan_source", "scanned": n}))
            self._emit({"type": "compare", "phase": "scan_destination", "scanned": 0}, force=True)
            dst_tree = walk(self.destination, matcher, self.cancel,
                            lambda n: self._emit({"type": "compare", "phase": "scan_destination", "scanned": n}))
            self._classify(src_tree, dst_tree)
        except Cancelled:
            status, message = "cancelled", "Comparison stopped before it finished. The results are incomplete."
        except (SourceUnavailable, BackupError, OSError) as e:
            status, message = "failed", str(e)
        self._summarise(src_tree, dst_tree, status, message, started_at, time.monotonic() - started)
        self._emit({"type": "compare_done", **self.summary}, force=True)
        return self.summary

    def _classify(self, src: Tree, dst: Tree) -> None:
        items: Dict[str, dict] = {}
        to_hash: List[Tuple[str, Entry, Entry]] = []

        def add(rel: str, status: str, reason: str, a: Optional[Entry], b: Optional[Entry],
                newer: Optional[str] = None) -> None:
            items[rel] = {
                "path": rel, "folder": parent_of(rel), "status": status, "reason": reason,
                "kind": (a or b).kind if (a or b) else FILE,
                "src_size": a.size if a and a.kind in (FILE, CLOUD) else None,
                "dst_size": b.size if b and b.kind in (FILE, CLOUD) else None,
                "src_mtime": _iso_ns(a.mtime_ns) if a and a.kind in (FILE, CLOUD) else None,
                "dst_mtime": _iso_ns(b.mtime_ns) if b and b.kind in (FILE, CLOUD) else None,
                "newer": newer,
            }

        for rel in sorted(set(src.entries) | set(dst.entries) | set(src.errors) | set(dst.errors)):
            if self.cancel.is_set():
                raise Cancelled()
            a, b = src.entries.get(rel), dst.entries.get(rel)
            if rel in src.errors or rel in dst.errors:
                msgs = [f"source: {src.errors[rel]}" if rel in src.errors else "",
                        f"destination: {dst.errors[rel]}" if rel in dst.errors else ""]
                add(rel, "error", "; ".join(m for m in msgs if m), a, b)
                continue
            if a is None:
                if b.kind != DIR:
                    add(rel, "extra", "Only in the destination", None, b)
                continue
            if b is None:
                if a.kind != DIR:
                    add(rel, "missing", "Missing from the destination", a, None)
                continue
            if a.kind != b.kind and not {a.kind, b.kind} <= {FILE, CLOUD}:
                add(rel, "type_mismatch", f"A {a.kind} in the source but a {b.kind} in the destination", a, b)
                continue
            if a.kind == DIR:
                continue
            if CLOUD in (a.kind, b.kind):
                side = "source" if a.kind == CLOUD else "destination"
                add(rel, "skipped", f"Only in the cloud in the {side} (not downloaded); not compared", a, b)
            elif a.kind == LINK:
                if a.target == b.target:
                    add(rel, "identical", "Link points to the same place", a, b)
                else:
                    add(rel, "different", f"Link points elsewhere ({a.target} vs {b.target})", a, b)
            elif a.kind == OTHER:
                add(rel, "identical", "Special file (not a regular file); present on both sides", a, b)
            elif a.size != b.size:
                add(rel, "different", f"Size differs ({a.size:,} vs {b.size:,} bytes)", a, b, _newer(a, b))
            elif self.mode == "quick":
                newer = _newer(a, b)
                if newer:
                    add(rel, "different", f"Same size but modified date differs ({newer} is newer)", a, b, newer)
                else:
                    add(rel, "identical", "Same size and modified date", a, b)
            else:
                add(rel, "identical", "", a, b)  # placeholder: decided by hashing below
                to_hash.append((rel, a, b))

        self._hash_pairs(to_hash, items)
        self.items = [items[k] for k in sorted(items)]
        self._build_folders(src, dst)

    def _hash_pairs(self, pairs: List[Tuple[str, Entry, Entry]], items: Dict[str, dict]) -> None:
        """Fingerprint both copies of every same-size pair; the two sides are read in parallel."""
        total_files = len(pairs)
        total_bytes = sum(a.size for _r, a, _b in pairs) * 2
        done_bytes = 0
        lock = threading.Lock()

        def progress(n: int) -> None:
            nonlocal done_bytes
            with lock:
                done_bytes += n

        self._emit({"type": "compare", "phase": "contents", "files_done": 0, "files_total": total_files,
                    "bytes_done": 0, "bytes_total": total_bytes}, force=True)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sbm-compare") as pool:
            for i, (rel, a, b) in enumerate(pairs):
                if self.cancel.is_set():
                    raise Cancelled()
                self._emit({"type": "compare", "phase": "contents", "file": rel, "files_done": i,
                            "files_total": total_files, "bytes_done": done_bytes, "bytes_total": total_bytes})
                fa = pool.submit(sha256_file, os.path.join(self.source, rel), self.cancel, progress)
                fb = pool.submit(sha256_file, os.path.join(self.destination, rel), self.cancel, progress)
                errors = []
                hashes = []
                for side, fut in (("source", fa), ("destination", fb)):
                    try:
                        hashes.append(fut.result())
                    except Cancelled:
                        raise
                    except OSError as e:
                        errors.append(f"{side}: {describe_os_error(e)}")
                it = items[rel]
                if errors:
                    it.update(status="error", reason="Cannot read: " + "; ".join(errors))
                elif hashes[0] == hashes[1]:
                    newer = _newer(a, b)
                    it.update(status="identical", reason="Same contents (SHA-256)" +
                              ("; modified dates differ" if newer else ""), sha256=hashes[0])
                else:
                    it.update(status="different", reason="Same size but contents differ (SHA-256)",
                              newer=_newer(a, b))
        self._emit({"type": "compare", "phase": "contents", "files_done": total_files, "files_total": total_files,
                    "bytes_done": total_bytes, "bytes_total": total_bytes}, force=True)

    def _build_folders(self, src: Tree, dst: Tree) -> None:
        """Per folder: where it exists, and the files under it (at any depth) by status."""
        src_dirs = {""} | {r for r, e in src.entries.items() if e.kind == DIR}
        dst_dirs = {""} | {r for r, e in dst.entries.items() if e.kind == DIR}
        folders: Dict[str, dict] = {}
        for rel in src_dirs | dst_dirs:
            presence = "both" if rel in src_dirs and rel in dst_dirs else ("source" if rel in src_dirs else "destination")
            folders[rel] = {"path": rel, "presence": presence, "files": 0, "direct_files": 0,
                            "src_bytes": 0, "dst_bytes": 0, **{s: 0 for s in STATUSES}}
        for it in self.items:
            for anc in ancestors(it["path"]):
                f = folders.get(anc)
                if f is None:  # parent was unreadable or mismatched: still count under the nearest
                    continue
                f["files"] += 1
                f[it["status"]] += 1
                f["src_bytes"] += it["src_size"] or 0
                f["dst_bytes"] += it["dst_size"] or 0
            f = folders.get(it["folder"])
            if f is not None:
                f["direct_files"] += 1
        for f in folders.values():
            problems = sum(f[s] for s in PROBLEM_STATUSES)
            if f["presence"] == "source":
                f["status"] = "missing"
            elif f["presence"] == "destination":
                f["status"] = "extra"
            elif problems:
                f["status"] = "different"
            else:
                f["status"] = "identical"
            f["problems"] = problems
        self.folders = [folders[k] for k in sorted(folders)]

    def _summarise(self, src: Optional[Tree], dst: Optional[Tree], status: str, message: Optional[str],
                   started_at: str, seconds: float) -> None:
        counts = {s: 0 for s in STATUSES}
        bytes_by = {s: 0 for s in STATUSES}
        newer = {"source": 0, "destination": 0}
        for it in self.items:
            counts[it["status"]] += 1
            bytes_by[it["status"]] += (it["src_size"] if it["src_size"] is not None else it["dst_size"]) or 0
            if it["status"] == "different" and it.get("newer"):
                newer[it["newer"]] += 1
        folder_counts = {s: sum(1 for f in self.folders if f["status"] == s)
                         for s in ("identical", "different", "missing", "extra")}
        problems_but_extra = sum(counts[s] for s in PROBLEM_STATUSES if s != "extra") + folder_counts["missing"]
        if status != "completed":
            verdict = "incomplete"
        elif problems_but_extra:
            verdict = "differences"
        elif counts["extra"] or folder_counts["extra"]:
            verdict = "complete_with_extras"
        else:
            verdict = "identical"
        src_files = src.files if src else 0
        self.summary = {
            "status": status, "message": message, "verdict": verdict, "mode": self.mode,
            "ignore_system": self.ignore_system,
            "source": self.source, "destination": self.destination,
            "started_at": started_at, "finished_at": datetime.now().isoformat(timespec="seconds"),
            "seconds": round(seconds, 2),
            "source_totals": {"files": src_files, "folders": src.folders if src else 0,
                              "bytes": src.bytes if src else 0, "ignored": src.ignored if src else 0},
            "destination_totals": {"files": dst.files if dst else 0, "folders": dst.folders if dst else 0,
                                   "bytes": dst.bytes if dst else 0, "ignored": dst.ignored if dst else 0},
            "counts": counts, "bytes": bytes_by, "folder_counts": folder_counts,
            "different_newer": newer,
            "match_percent": round(100.0 * counts["identical"] / src_files, 2) if src_files else
                             (100.0 if verdict == "identical" else 0.0),
            "items_total": len(self.items), "folders_total": len(self.folders),
        }

    # -- report --------------------------------------------------------------
    def export(self, folder: str) -> Dict[str, str]:
        """Write a CSV of every compared item and a readable summary into folder."""
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        base = Path(folder) / f"Folder-comparison_{stamp}"
        csv_path, txt_path = base.with_suffix(".csv"), base.with_suffix(".txt")
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["Path", "Folder", "Status", "Reason", "Type", "Source size", "Destination size",
                        "Source modified", "Destination modified", "Newer side"])
            for it in self.items:
                w.writerow([it["path"], it["folder"] or "/", it["status"], it["reason"], it["kind"],
                            it["src_size"] if it["src_size"] is not None else "",
                            it["dst_size"] if it["dst_size"] is not None else "",
                            it["src_mtime"] or "", it["dst_mtime"] or "", it.get("newer") or ""])
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(self.summary_text())
        return {"csv": str(csv_path), "summary": str(txt_path)}

    def summary_text(self) -> str:
        s = self.summary
        c, fc = s["counts"], s["folder_counts"]
        verdicts = {"identical": "IDENTICAL - the destination is an exact copy of the source.",
                    "complete_with_extras": "COMPLETE - every source item is in the destination, which also has extra items.",
                    "differences": "DIFFERENCES FOUND - the destination does not match the source.",
                    "incomplete": "INCOMPLETE - the comparison did not finish."}
        lines = [
            "Folder comparison report", "=" * 24, "",
            f"Source (master):  {s['source']}", f"Destination:      {s['destination']}",
            f"Method:           {'Contents (SHA-256)' if s['mode'] == 'full' else 'Size and modified date'}",
            f"System files:     {'ignored' if s['ignore_system'] else 'included'}",
            f"Started:          {s['started_at']}   Duration: {s['seconds']} s", "",
            f"Result: {verdicts[s['verdict']]}", "",
        ]
        if s["message"]:
            lines += [f"Note: {s['message']}", ""]
        st, dt = s["source_totals"], s["destination_totals"]
        lines += [
            f"Source:       {st['files']:,} files in {st['folders']:,} folders, {st['bytes']:,} bytes",
            f"Destination:  {dt['files']:,} files in {dt['folders']:,} folders, {dt['bytes']:,} bytes", "",
            "Files", "-----",
            f"  Identical:                {c['identical']:,}  ({s['match_percent']}% of source files)",
            f"  Different:                {c['different']:,}",
            f"  Missing in destination:   {c['missing']:,}",
            f"  Extra in destination:     {c['extra']:,}",
            f"  File/folder type clash:   {c['type_mismatch']:,}",
            f"  Could not be read:        {c['error']:,}",
            f"  Skipped (cloud-only):     {c['skipped']:,}", "",
            "Folders", "-------",
            f"  Identical:                {fc['identical']:,}",
            f"  With differences:         {fc['different']:,}",
            f"  Missing in destination:   {fc['missing']:,}",
            f"  Extra in destination:     {fc['extra']:,}", "",
            "Folder by folder (files at any depth below each folder)", "-" * 55,
        ]
        for f in self.folders:
            name = f["path"] or "(top folder)"
            lines.append(f"  [{f['status'].upper():9}] {name}  - {f['files']:,} files: {f['identical']:,} identical, "
                         f"{f['different']:,} different, {f['missing']:,} missing, {f['extra']:,} extra"
                         + (f", {f['error']:,} unreadable" if f["error"] else ""))
        problems = [it for it in self.items if it["status"] in PROBLEM_STATUSES]
        lines += ["", f"Items that need attention ({len(problems):,})", "-" * 30]
        for it in problems:
            lines.append(f"  [{it['status'].upper():13}] {it['path']}  - {it['reason']}")
        return "\n".join(lines) + "\n"

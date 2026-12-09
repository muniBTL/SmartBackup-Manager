"""Browse the backup and copy files or folders back to the Mac."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from .config import BackupPaths
from .copier import safe_copy
from .errors import BackupError, Cancelled, DriveUnavailable, describe_os_error
from .manifest import IN_BACKUP_STATES, Manifest, row_to_dict
from .names import decode_path, local_path


def clean_rel_path(path: Optional[str]) -> str:
    """Normalise a user-supplied relative path and refuse anything that climbs out of the backup."""
    if not path:
        return ""
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Invalid path: {path}")
    return "/".join(parts)


def list_versions(paths: BackupPaths) -> List[str]:
    """Version folder names, newest first (they are run timestamps)."""
    try:
        return sorted((e.name for e in os.scandir(paths.versions) if e.is_dir()), reverse=True)
    except FileNotFoundError:
        return []


def browse(destination: str, source_id: Optional[int] = None, path: str = "") -> dict:
    """List sources, or the folders and files directly inside one folder of a source,
    with the earlier versions of each file."""
    paths = BackupPaths.for_destination(destination)
    if not paths.exists():
        raise DriveUnavailable(f"No backup found at {paths.root}")
    path = clean_rel_path(path)
    with Manifest(paths.manifest) as m:
        if source_id is None:
            sources = []
            for s in m.list_sources():  # every computer's folders: restore works across Mac and Windows
                d = row_to_dict(s)
                d["files"] = len([r for r in m.files_under(s["id"], "") if r["state"] in IN_BACKUP_STATES])
                sources.append(d)
            return {"sources": sources, "versions": list_versions(paths)}
        src = m.get_source(source_id)
        if src is None:
            raise KeyError(f"Unknown source id {source_id}")
        rows = m.files_under(source_id, path)
    alias = src["alias"]
    prefix = path + "/" if path else ""
    dirs: Dict[str, Dict[str, int]] = {}
    files = []
    for r in rows:
        if r["state"] not in IN_BACKUP_STATES or not r["rel_path"].startswith(prefix):
            continue  # pending/failed files have no complete copy; rel == path means path is a file
        rest = r["rel_path"][len(prefix):]
        if "/" in rest:
            d = dirs.setdefault(rest.split("/", 1)[0], {"files": 0, "bytes": 0})
            d["files"] += 1
            d["bytes"] += r["size"]
        else:
            files.append({"name": rest, "rel_path": r["rel_path"], "size": r["size"], "state": r["state"],
                          "mtime_ns": r["mtime_ns"], "versions": []})
    # earlier copies of these files: one directory listing per version folder, newest first
    by_name = {f["name"]: f for f in files}
    for v in list_versions(paths):
        try:
            names = os.listdir(paths.version_file(v, alias, path))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in map(decode_path, names):
            if name in by_name:
                by_name[name]["versions"].append(v)
    return {
        "source": row_to_dict(src),
        "path": path,
        "dirs": [{"name": k, **v} for k, v in sorted(dirs.items(), key=lambda kv: kv[0].lower())],
        "files": sorted(files, key=lambda f: f["name"].lower()),
    }


@dataclass
class RestoreItem:
    source_id: int
    path: str = ""                 # file or folder inside the source; "" = everything
    version: Optional[str] = None  # a version folder name; None = current backup copy


def default_restore_target() -> str:
    return str(Path.home() / "SmartBackup Restores" / datetime.now().strftime("%Y-%m-%d_%H%M%S"))


def restore(
    destination: str,
    items: Sequence[RestoreItem],
    target: Optional[str] = None,
    overwrite: bool = False,
    cancel: Optional[threading.Event] = None,
    on_event: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Copy items to target/<Computer>/<folder>/<rel_path> under their original names.
    Existing files are skipped unless overwrite=True.
    Current copies are checked against the manifest hash as they are restored."""
    paths = BackupPaths.for_destination(destination)
    if not paths.exists():
        raise DriveUnavailable(f"No backup found at {paths.root}")
    cancel = cancel or threading.Event()
    target_dir = Path(os.path.abspath(os.path.expanduser(target or default_restore_target())))
    root_real = os.path.realpath(paths.root)
    if os.path.realpath(target_dir) == root_real or os.path.realpath(target_dir).startswith(root_real + os.sep):
        raise BackupError("Cannot restore into the backup folder itself")

    # (backup file, output file, expected sha or None, label)
    plan = []
    with Manifest(paths.manifest) as m:
        for item in items:
            rel = clean_rel_path(item.path)
            src = m.get_source(item.source_id)
            if src is None:
                raise KeyError(f"Unknown source id {item.source_id}")
            alias = src["alias"]
            out_root = target_dir / local_path(alias)
            if item.version:
                vroot = paths.version_file(clean_rel_path(item.version), alias)
                base = paths.version_file(clean_rel_path(item.version), alias, rel)
                if base.is_file():
                    plan.append((base, out_root / local_path(rel), None, f"{alias}/{rel}"))
                elif base.is_dir():
                    for dirpath, _d, names in os.walk(base):
                        for n in names:
                            f = Path(dirpath) / n
                            r = decode_path(f.relative_to(vroot).as_posix())
                            plan.append((f, out_root / local_path(r), None, f"{alias}/{r}"))
                else:
                    raise FileNotFoundError(f"{rel or alias} not found in version {item.version}")
            else:
                rows = [r for r in m.files_under(item.source_id, rel) if r["state"] in IN_BACKUP_STATES]
                if not rows:
                    raise FileNotFoundError(f"{alias}/{rel} has no backed-up files")
                for r in rows:
                    plan.append((paths.data_file(alias, r["rel_path"]), out_root / local_path(r["rel_path"]),
                                 r["sha256"], f"{alias}/{r['rel_path']}"))

    report = {"type": "restore", "status": "completed", "target": str(target_dir), "restored": 0,
              "skipped_existing": [], "errors": [], "hash_mismatches": [], "bytes_restored": 0, "message": None}
    total, bytes_total = len(plan), sum(p[0].stat().st_size for p in plan if p[0].exists())
    done_bytes, last = 0, 0.0
    try:
        for i, (bfile, out, sha, label) in enumerate(plan):
            if cancel.is_set():
                raise Cancelled()
            if on_event is not None and time.monotonic() - last >= 0.1:
                last = time.monotonic()
                on_event({"job": "restore", "type": "restore", "file": label, "files_done": i,
                          "files_total": total, "bytes_done": done_bytes, "bytes_total": bytes_total})
            if out.exists() and not overwrite:
                report["skipped_existing"].append(label)
                continue
            try:
                res = safe_copy(bfile, out, cancel=cancel)
            except FileNotFoundError:
                if not os.path.isdir(paths.meta):
                    raise DriveUnavailable("The destination drive was disconnected during restore")
                report["errors"].append({"file": label, "error": "missing from the backup"})
                continue
            except OSError as e:
                report["errors"].append({"file": label, "error": describe_os_error(e)})
                continue
            if sha and res.sha256 != sha:
                report["hash_mismatches"].append(label)
            report["restored"] += 1
            report["bytes_restored"] += res.size
            done_bytes += res.size
    except Cancelled:
        report["status"], report["message"] = "cancelled", "Restore cancelled"
    except DriveUnavailable as e:
        report["status"], report["message"] = "failed", str(e)
    if on_event is not None:
        on_event({**report, "job": "restore", "type": "done"})
    return report

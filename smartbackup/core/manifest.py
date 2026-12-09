"""SQLite manifest stored on the drive: sources, runs, and one row per backed-up file."""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional

from .scanner import FileRecord

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY,
  computer TEXT NOT NULL DEFAULT '',  -- which computer this folder belongs to
  path TEXT NOT NULL,                 -- as that computer sees it: /Users/me/Documents or C:\\Users\\me\\Documents
  alias TEXT UNIQUE NOT NULL,         -- folder under data/: "<Computer>/<folder name>"
  UNIQUE (computer, path)
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  computer TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,        -- running, completed, cancelled, failed
  kind TEXT NOT NULL,          -- full or incremental
  new_count INTEGER DEFAULT 0,
  modified_count INTEGER DEFAULT 0,
  skipped_count INTEGER DEFAULT 0,
  error_count INTEGER DEFAULT 0,
  bytes_copied INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id),
  rel_path TEXT NOT NULL,      -- original name, "/"-separated; the drive may store an encoded name
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,   -- as read from the source
  ctime_ns INTEGER,            -- the source's change time (Mac): catches edits that keep size and mtime
  sha256 TEXT,                 -- hash of the copy in the backup
  state TEXT NOT NULL,         -- backed_up, pending, failed, missing_at_source
  last_run_id INTEGER REFERENCES runs(id),
  last_error TEXT,             -- why the last copy failed
  UNIQUE (source_id, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_files_state ON files(state);
"""

MIGRATE_1_TO_2 = """
CREATE TABLE sources_v2 (
  id INTEGER PRIMARY KEY,
  computer TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL,
  alias TEXT UNIQUE NOT NULL,
  UNIQUE (computer, path)
);
INSERT INTO sources_v2 (id, computer, path, alias) SELECT id, '', path, alias FROM sources;
DROP TABLE sources;
ALTER TABLE sources_v2 RENAME TO sources;
ALTER TABLE runs ADD COLUMN computer TEXT NOT NULL DEFAULT '';
ALTER TABLE files ADD COLUMN last_error TEXT;
"""

MIGRATE_2_TO_3 = """
ALTER TABLE files ADD COLUMN ctime_ns INTEGER;
"""

RUN_COUNT_FIELDS = ("new_count", "modified_count", "skipped_count", "error_count", "bytes_copied")
IN_BACKUP_STATES = ("backed_up", "missing_at_source")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Manifest:
    """Thin wrapper over one SQLite connection. Use one instance per thread."""

    def __init__(self, db_path: os.PathLike):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._migrate()
        self.conn.execute("PRAGMA foreign_keys = ON")

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        exists = self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sources'").fetchone()
        if exists and version > SCHEMA_VERSION:
            raise RuntimeError("This backup was made by a newer version of Smart Backup Manager")
        if exists and version < 2:
            # v1 had one Mac per drive; its folders keep their old place under data/.
            self.conn.execute("PRAGMA foreign_keys = OFF")
            self.conn.executescript("BEGIN;" + MIGRATE_1_TO_2 + "COMMIT;")
        if exists and version < 3:
            self.conn.executescript("BEGIN;" + MIGRATE_2_TO_3 + "COMMIT;")
        self.conn.executescript(SCHEMA)
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    # -- lifecycle -------------------------------------------------------
    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    def __enter__(self) -> "Manifest":
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.close()
        except sqlite3.Error:
            pass

    # -- sources ---------------------------------------------------------
    def find_source(self, path: str, computer: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM sources WHERE computer = ? AND path = ?",
                                 (computer, path)).fetchone()

    def get_source(self, source_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()

    def list_sources(self, computer: Optional[str] = None) -> List[sqlite3.Row]:
        if computer is None:
            return self.conn.execute("SELECT * FROM sources ORDER BY computer, id").fetchall()
        return self.conn.execute("SELECT * FROM sources WHERE computer = ? ORDER BY id", (computer,)).fetchall()

    def list_computers(self) -> List[str]:
        return [r[0] for r in self.conn.execute("SELECT DISTINCT computer FROM sources ORDER BY computer")]

    def ensure_source(self, path: str, computer: str) -> sqlite3.Row:
        """Register a source folder as "<computer>/<folder name>" (then -2, -3... if taken)."""
        row = self.find_source(path, computer)
        if row is not None:
            return row
        base = _folder_name(path)
        prefix = f"{computer}/" if computer else ""
        taken = {r["alias"].casefold() for r in self.list_sources()}
        alias, n = prefix + base, 2
        while alias.casefold() in taken:
            alias = f"{prefix}{base}-{n}"
            n += 1
        self.conn.execute("INSERT INTO sources (computer, path, alias) VALUES (?, ?, ?)", (computer, path, alias))
        self.conn.commit()
        return self.find_source(path, computer)

    # -- runs ------------------------------------------------------------
    def create_run(self, kind: str, computer: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (computer, started_at, status, kind) VALUES (?, ?, 'running', ?)",
            (computer, now_iso(), kind),
        )
        self.conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, status: str, counts: Dict[str, int]) -> None:
        fields = {k: int(counts.get(k, 0)) for k in RUN_COUNT_FIELDS}
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE runs SET status = ?, finished_at = ?, {sets} WHERE id = ?",
            (status, now_iso(), *fields.values(), run_id),
        )
        self.conn.commit()

    def get_run(self, run_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def list_runs(self, limit: int = 100, computer: Optional[str] = None) -> List[sqlite3.Row]:
        if computer is None:
            return self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return self.conn.execute("SELECT * FROM runs WHERE computer = ? ORDER BY id DESC LIMIT ?",
                                 (computer, limit)).fetchall()

    def last_run(self, computer: Optional[str] = None) -> Optional[sqlite3.Row]:
        rows = self.list_runs(1, computer)
        return rows[0] if rows else None

    def has_completed_run(self, computer: str = "") -> bool:
        return self.conn.execute("SELECT 1 FROM runs WHERE status = 'completed' AND computer = ? LIMIT 1",
                                 (computer,)).fetchone() is not None

    def fail_stale_runs(self) -> List[int]:
        """Runs still marked running after a crash or unplug become failed."""
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM runs WHERE status = 'running'")]
        if ids:
            self.conn.execute(
                "UPDATE runs SET status = 'failed', finished_at = COALESCE(finished_at, ?) WHERE status = 'running'",
                (now_iso(),),
            )
            self.conn.commit()
        return ids

    # -- files -----------------------------------------------------------
    def files_for_source(self, source_id: int) -> Dict[str, sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT rel_path, size, mtime_ns, ctime_ns, sha256, state FROM files WHERE source_id = ?",
            (source_id,)
        )
        return {r["rel_path"]: r for r in rows}

    def set_pending(self, source_id: int, records: Iterable[FileRecord], run_id: int) -> None:
        self.conn.executemany(
            """INSERT INTO files (source_id, rel_path, size, mtime_ns, ctime_ns, state, last_run_id)
               VALUES (?, ?, ?, ?, ?, 'pending', ?)
               ON CONFLICT (source_id, rel_path) DO UPDATE SET
                 size = excluded.size, mtime_ns = excluded.mtime_ns, ctime_ns = excluded.ctime_ns,
                 state = 'pending'""",
            ((source_id, r.rel_path, r.size, r.mtime_ns, r.ctime_ns or None, run_id) for r in records),
        )

    def mark_backed_up(self, source_id: int, rel_path: str, size: int, mtime_ns: int, sha256: str, run_id: int,
                       ctime_ns: Optional[int] = None) -> None:
        self.conn.execute(
            """UPDATE files SET size = ?, mtime_ns = ?, ctime_ns = ?, sha256 = ?, state = 'backed_up',
                 last_run_id = ?, last_error = NULL
               WHERE source_id = ? AND rel_path = ?""",
            (size, mtime_ns, ctime_ns or None, sha256, run_id, source_id, rel_path),
        )

    def set_ctimes(self, source_id: int, records: Iterable[FileRecord]) -> None:
        """Record the change time of files whose contents are known to be backed up already."""
        self.conn.executemany(
            "UPDATE files SET ctime_ns = ? WHERE source_id = ? AND rel_path = ?",
            ((r.ctime_ns or None, source_id, r.rel_path) for r in records),
        )

    def pending_summary(self, computer: Optional[str] = None) -> Dict[str, int]:
        """Files an unfinished backup still has to copy: they are copied first on the next run."""
        sql = """SELECT COALESCE(SUM(f.state = 'pending'), 0) AS files,
                        COALESCE(SUM(CASE WHEN f.state = 'pending' THEN f.size ELSE 0 END), 0) AS bytes,
                        COALESCE(SUM(f.state = 'failed'), 0) AS failed
                 FROM files f JOIN sources s ON s.id = f.source_id WHERE f.state IN ('pending', 'failed')"""
        params: tuple = ()
        if computer is not None:
            sql += " AND s.computer = ?"
            params = (computer,)
        row = self.conn.execute(sql, params).fetchone()
        return {"files": row["files"], "bytes": row["bytes"], "failed": row["failed"]}

    def mark_failed(self, source_id: int, rel_path: str, run_id: int, error: Optional[str] = None) -> None:
        self.conn.execute(
            "UPDATE files SET state = 'failed', last_run_id = ?, last_error = ? WHERE source_id = ? AND rel_path = ?",
            (run_id, error, source_id, rel_path),
        )

    def failures(self, computer: Optional[str] = None, limit: int = 1000) -> List[sqlite3.Row]:
        sql = """SELECT f.rel_path, f.size, f.last_error, f.last_run_id, s.id AS source_id, s.alias, s.computer
                 FROM files f JOIN sources s ON s.id = f.source_id WHERE f.state = 'failed'"""
        params: tuple = ()
        if computer is not None:
            sql += " AND s.computer = ?"
            params = (computer,)
        return self.conn.execute(sql + " ORDER BY s.alias, f.rel_path LIMIT ?", (*params, limit)).fetchall()

    def set_state(self, source_id: int, rel_paths: Iterable[str], state: str) -> None:
        self.conn.executemany(
            "UPDATE files SET state = ? WHERE source_id = ? AND rel_path = ?",
            ((state, source_id, p) for p in rel_paths),
        )

    def iter_files(self, states: Optional[Iterable[str]] = None) -> Iterator[sqlite3.Row]:
        sql = """SELECT f.*, s.alias, s.computer, s.path AS source_path FROM files f
                 JOIN sources s ON s.id = f.source_id"""
        params: tuple = ()
        if states:
            states = tuple(states)
            sql += f" WHERE f.state IN ({','.join('?' * len(states))})"
            params = states
        sql += " ORDER BY f.source_id, f.rel_path"
        return iter(self.conn.execute(sql, params).fetchall())

    def files_under(self, source_id: int, rel_prefix: str) -> List[sqlite3.Row]:
        """The file at rel_prefix, or every file below it ("" = whole source)."""
        if not rel_prefix:
            return self.conn.execute(
                "SELECT * FROM files WHERE source_id = ? ORDER BY rel_path", (source_id,)
            ).fetchall()
        like = _escape_like(rel_prefix) + "/%"
        return self.conn.execute(
            """SELECT * FROM files WHERE source_id = ? AND (rel_path = ? OR rel_path LIKE ? ESCAPE '\\')
               ORDER BY rel_path""",
            (source_id, rel_prefix, like),
        ).fetchall()

    def source_stats(self, computer: Optional[str] = None) -> Dict[int, Dict[str, int]]:
        """Per source: files and bytes in the backup, folders, failed and pending counts."""
        sql = "SELECT f.source_id, f.rel_path, f.size, f.state FROM files f JOIN sources s ON s.id = f.source_id"
        params: tuple = ()
        if computer is not None:
            sql += " WHERE s.computer = ?"
            params = (computer,)
        stats: Dict[int, Dict[str, int]] = {}
        folders: Dict[int, set] = {}
        for sid, rel, size, state in self.conn.execute(sql, params):
            st = stats.setdefault(sid, {"files": 0, "bytes": 0, "folders": 0, "failed": 0, "pending": 0,
                                        "deleted_on_computer": 0})
            if state in IN_BACKUP_STATES:
                st["files"] += 1
                st["bytes"] += size
                if state == "missing_at_source":
                    st["deleted_on_computer"] += 1
                if "/" in rel:
                    folders.setdefault(sid, set()).add(rel.rsplit("/", 1)[0])
            elif state == "failed":
                st["failed"] += 1
            elif state == "pending":
                st["pending"] += 1
        for sid, dirs in folders.items():
            stats[sid]["folders"] = len(dirs)
        return stats

    def bytes_by_computer(self) -> Dict[str, int]:
        rows = self.conn.execute(
            f"""SELECT s.computer, COALESCE(SUM(f.size), 0) FROM files f JOIN sources s ON s.id = f.source_id
                WHERE f.state IN ({','.join('?' * len(IN_BACKUP_STATES))}) GROUP BY s.computer""",
            IN_BACKUP_STATES)
        return {c: b for c, b in rows}

    def totals(self) -> Dict[str, int]:
        row = self.conn.execute(
            f"""SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes FROM files
                WHERE state IN ({','.join('?' * len(IN_BACKUP_STATES))})""",
            IN_BACKUP_STATES,
        ).fetchone()
        return {"files": row["files"], "bytes": row["bytes"]}


def _folder_name(path: str) -> str:
    """Last folder of a Mac or Windows path: "/Users/me/Documents" or "C:\\Users\\me\\Docs"."""
    trimmed = path.replace("\\", "/").rstrip("/")
    name = trimmed.rsplit("/", 1)[-1] if trimmed else ""
    if not name or (len(name) == 2 and name[1] == ":"):  # "/" or a bare drive "E:"
        return f"Drive {name[0].upper()}" if name else "root"
    return name


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    return dict(row) if row is not None else None

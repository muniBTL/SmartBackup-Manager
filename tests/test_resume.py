"""Picking up where an interrupted backup stopped, and recognising the backup drive."""
from __future__ import annotations

import os
import threading

import pytest
from fastapi.testclient import TestClient

from smartbackup.core import copier as copier_mod
from smartbackup.core import drive as drive_mod
from smartbackup.core import runner as runner_mod
from smartbackup.core.config import BackupPaths, SettingsStore, read_backup_id
from smartbackup.core.copier import part_path_for, safe_copy, tmp_path_for
from smartbackup.core.errors import Cancelled
from smartbackup.core.manifest import SCHEMA_VERSION, Manifest
from smartbackup.core.runner import BackupJob
from smartbackup.core.system import DriveInfo
from smartbackup.server.app import create_app

from .conftest import bump_mtime, data_dir, manifest_rows, run_backup, sha, tree_hashes, write

TOKEN = "test-token"


@pytest.fixture
def small_resume(monkeypatch):
    """Make "large file" mean 1 MB so resuming can be tested with small files."""
    monkeypatch.setattr(copier_mod, "RESUME_MIN_SIZE", 1024 * 1024)
    monkeypatch.setattr(copier_mod, "RESUME_CHECKPOINT", 1024 * 1024)


# -- resuming a large file part-way ------------------------------------------------
def test_safe_copy_resumes_a_cancelled_large_copy(tmp_path, small_resume):
    s = write(tmp_path / "big.bin", os.urandom(5 * 1024 * 1024 + 123))
    d = tmp_path / "b" / "big.bin"
    ev, seen = threading.Event(), {"n": 0}

    def stop_after_3mb(n):
        seen["n"] += n
        if seen["n"] >= 3 * 1024 * 1024:
            ev.set()

    with pytest.raises(Cancelled):
        safe_copy(s, d, cancel=ev, on_progress=stop_after_3mb, resumable=True)
    tmp = tmp_path_for(d)
    assert not d.exists() and tmp.exists() and part_path_for(tmp).exists()

    progress = []
    res = safe_copy(s, d, on_progress=progress.append, resumable=True)
    assert res.resumed_from >= 2 * 1024 * 1024
    assert sum(progress) == s.stat().st_size  # the resumed part counts towards progress
    assert d.read_bytes() == s.read_bytes() and res.sha256 == sha(s)
    assert not tmp.exists() and not part_path_for(tmp).exists()


def test_partial_copy_is_not_reused_when_source_changed(tmp_path, small_resume):
    s = write(tmp_path / "big.bin", os.urandom(4 * 1024 * 1024))
    d = tmp_path / "b" / "big.bin"
    ev, seen = threading.Event(), {"n": 0}

    def stop_after_3mb(n):
        seen["n"] += n
        if seen["n"] >= 3 * 1024 * 1024:
            ev.set()

    with pytest.raises(Cancelled):
        safe_copy(s, d, cancel=ev, on_progress=stop_after_3mb, resumable=True)
    assert part_path_for(tmp_path_for(d)).exists()
    write(s, os.urandom(4 * 1024 * 1024))
    bump_mtime(s)
    res = safe_copy(s, d, resumable=True)
    assert res.resumed_from == 0 and d.read_bytes() == s.read_bytes()


def test_small_files_never_leave_partials(tmp_path):
    s = write(tmp_path / "s.bin", os.urandom(3 * 1024 * 1024))
    d = tmp_path / "b" / "s.bin"
    ev = threading.Event()
    with pytest.raises(Cancelled):
        safe_copy(s, d, cancel=ev, on_progress=lambda n: ev.set(), resumable=True)
    assert not list(d.parent.iterdir())


def test_backup_resumes_large_file_after_unplug(tmp_path, dest, small_resume, monkeypatch):
    s = tmp_path / "Movies"
    write(s / "film.mov", os.urandom(6 * 1024 * 1024 + 7))
    paths = BackupPaths.for_destination(dest)
    real_write = copier_mod._write_part
    calls = {"n": 0}

    def crash_after_two_checkpoints(part, before, good):
        real_write(part, before, good)
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated crash")  # stands in for the app dying mid-copy

    monkeypatch.setattr(copier_mod, "_write_part", crash_after_two_checkpoints)
    job = BackupJob(str(dest), [str(s)])
    job.start()
    job.execute()
    monkeypatch.setattr(copier_mod, "_write_part", real_write)
    with Manifest(paths.manifest) as m:  # as if the app had died: run still "running"
        m.conn.execute("UPDATE runs SET status = 'running'")
        m.commit()
    assert list(paths.data.rglob("*-part.sbm-tmp"))

    res = run_backup(dest, s)
    assert res["status"] == "completed" and res["resumed_bytes"] >= 2 * 1024 * 1024
    assert tree_hashes(data_dir(dest, "Movies")) == tree_hashes(s)
    assert not list(paths.data.rglob("*.sbm-tmp"))


def test_crash_recovery_keeps_partials_but_removes_plain_temp_files(src, dest):
    run_backup(dest, src)
    paths = BackupPaths.for_destination(dest)
    with Manifest(paths.manifest) as m:
        m.create_run("incremental")
    target = data_dir(dest) / "video.mov"
    tmp = tmp_path_for(target)
    write(tmp, "partial")
    write(part_path_for(tmp), "{}")
    loose = write(data_dir(dest) / ".abc.sbm-tmp", "junk")
    orphan_part = write(data_dir(dest) / ".def-part.sbm-tmp", "{}")
    stale, removed = runner_mod.recover(paths, Manifest(paths.manifest))
    assert stale and removed == 2
    assert tmp.exists() and part_path_for(tmp).exists()
    assert not loose.exists() and not orphan_part.exists()


# -- copies that reached the drive but whose record was lost -------------------------
def _forget(dest, rel_paths=None):
    """Simulate an unplug between copying files and saving their manifest rows."""
    with Manifest(BackupPaths.for_destination(dest).manifest) as m:
        if rel_paths is None:
            m.conn.execute("UPDATE files SET state = 'pending', sha256 = NULL")
        else:
            m.conn.executemany("UPDATE files SET state = 'pending', sha256 = NULL WHERE rel_path = ?",
                               [(p,) for p in rel_paths])
        m.commit()


def test_lost_records_are_recovered_without_copying_or_versioning(src, dest):
    run_backup(dest, src)
    _forget(dest)
    res = run_backup(dest, src)
    assert res["status"] == "completed"
    assert res["recovered"] == 4 and res["bytes_copied"] == 0 and res["versioned"] == 0
    assert not BackupPaths.for_destination(dest).versions.exists() or not any(
        BackupPaths.for_destination(dest).versions.rglob("*.txt"))
    rows = manifest_rows(dest)
    assert all(r["state"] == "backed_up" and r["sha256"] == sha(src / k) for k, r in rows.items())


def test_retry_with_identical_copy_but_other_date_is_not_versioned(src, dest):
    run_backup(dest, src)
    _forget(dest, ["a.txt"])
    os.utime(data_dir(dest) / "a.txt", (1, 1))  # copystat never ran: date differs, contents equal
    res = run_backup(dest, src)
    assert res["recovered"] == 0 and res["new_count"] == 1 and res["versioned"] == 0


def test_touched_but_unchanged_file_is_not_versioned(src, dest):
    run_backup(dest, src)
    bump_mtime(src / "a.txt")
    res = run_backup(dest, src)
    assert res["modified_count"] == 1 and res["versioned"] == 0


def test_really_modified_file_is_still_versioned(src, dest):
    run_backup(dest, src)
    write(src / "a.txt", "alpha changed")
    res = run_backup(dest, src)
    assert res["versioned"] == 1


# -- edits that keep size and modified time -----------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="known limitation: on Windows st_ctime is the creation time, not the change time")
def test_edit_with_restored_mtime_is_detected(src, dest):
    run_backup(dest, src)
    f = src / "a.txt"
    st = f.stat()
    write(f, "ALPHA")  # same size
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # date put back, as some tools do
    res = run_backup(dest, src)
    assert res["checked"] == 1 and res["modified_count"] == 1
    assert (data_dir(dest) / "a.txt").read_text() == "ALPHA"


@pytest.mark.skipif(os.name == "nt", reason="known limitation: on Windows st_ctime is the creation time, not the change time")
def test_metadata_only_change_is_checked_not_copied(src, dest):
    run_backup(dest, src)
    os.chmod(src / "a.txt", 0o600)  # moves ctime, not contents
    res = run_backup(dest, src)
    assert res["checked"] == 1 and res["modified_count"] == 0 and res["bytes_copied"] == 0
    res = run_backup(dest, src)
    assert res["checked"] == 0  # change time recorded: not read again


def test_rows_without_ctime_are_filled_not_checked(src, dest):
    run_backup(dest, src)
    with Manifest(BackupPaths.for_destination(dest).manifest) as m:
        m.conn.execute("UPDATE files SET ctime_ns = NULL")  # as after upgrading an older backup
        m.commit()
    os.chmod(src / "a.txt", 0o600)
    res = run_backup(dest, src)
    assert res["checked"] == 0 and res["modified_count"] == 0
    assert all(r["ctime_ns"] for r in manifest_rows(dest).values())


def test_v2_manifest_gets_ctime_column(tmp_path):
    db = tmp_path / "manifest.db"
    with Manifest(db) as m:
        m.conn.executescript("ALTER TABLE files DROP COLUMN ctime_ns; PRAGMA user_version = 2;")
    with Manifest(db) as m:
        assert m.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = [r[1] for r in m.conn.execute("PRAGMA table_info(files)")]
        assert "ctime_ns" in cols


# -- recognising the drive and showing what is left ----------------------------------
@pytest.fixture
def app(tmp_path):
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=None)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def _backup_via_api(client, app, src, dest):
    assert client.put("/api/settings", json={"destination": str(dest)}).status_code == 200
    assert client.post("/api/sources", json={"path": str(src)}).status_code == 201
    assert client.post("/api/runs").status_code == 202
    app.state.jobs.wait(30)


def _drives(*paths):
    return lambda: [DriveInfo(os.path.basename(p), str(p), "exfat", 1, 1, True) for p in paths]


def test_backup_id_is_created_and_remembered(client, app, src, dest):
    _backup_via_api(client, app, src, dest)
    bid = read_backup_id(BackupPaths.for_destination(dest))
    assert bid and client.get("/api/settings").json()["backup_id"] == bid


def test_drive_mounted_under_new_name_is_found(client, app, src, dest, monkeypatch):
    _backup_via_api(client, app, src, dest)
    moved = dest.parent / (dest.name + " 1")  # macOS after an unclean eject
    dest.rename(moved)
    monkeypatch.setattr(drive_mod, "list_drives", _drives(moved))
    state = client.get("/api/state").json()
    assert state["drive"]["connected"] and state["drive"]["path"] == str(moved)
    assert state["backup"]["files"] == 4
    assert client.post("/api/runs").status_code == 202
    app.state.jobs.wait(30)
    assert app.state.jobs.last.result["status"] == "completed"


def test_other_drive_with_same_name_is_not_used(client, app, src, dest, monkeypatch, tmp_path):
    _backup_via_api(client, app, src, dest)
    dest.rename(tmp_path / "parked")
    dest.mkdir()  # a different, empty drive mounted under the same name
    monkeypatch.setattr(drive_mod, "list_drives", _drives(dest))
    state = client.get("/api/state").json()
    assert not state["drive"]["connected"] and "not your backup drive" in state["drive"]["problem"]
    r = client.post("/api/runs")
    assert r.status_code == 409 and "not your backup drive" in r.json()["detail"]
    assert not (dest / "SmartBackup").exists()
    # choosing it again in Settings is how the user starts a new backup there
    assert client.put("/api/settings", json={"destination": str(dest)}).status_code == 200
    assert client.get("/api/state").json()["drive"]["connected"]


def test_older_backup_without_id_is_adopted(client, app, src, dest):
    run_backup(dest, src)
    BackupPaths.for_destination(dest).identity.unlink()
    store = app.state.store
    store.update(lambda s: (setattr(s, "destination", str(dest)), s.sources.append({"id": 1, "path": str(src)})))
    state = client.get("/api/state").json()
    assert state["drive"]["connected"]
    bid = read_backup_id(BackupPaths.for_destination(dest))
    assert bid and store.get().backup_id == bid


def test_state_reports_unfinished_backup(client, app, src, dest):
    _backup_via_api(client, app, src, dest)
    assert client.get("/api/state").json()["backup"]["unfinished"] is None
    _forget(dest, ["a.txt", "b.txt"])
    with Manifest(BackupPaths.for_destination(dest).manifest) as m:
        m.conn.execute("UPDATE runs SET status = 'running', finished_at = NULL")  # cut off mid-run
        m.commit()
    state = client.get("/api/state").json()
    u = state["backup"]["unfinished"]
    assert u["files"] == 2 and u["bytes"] == (src / "a.txt").stat().st_size + (src / "b.txt").stat().st_size
    assert u["reason"] == "interrupted" and state["backup"]["last_run"]["status"] == "interrupted"
    assert client.get("/api/runs").json()[0]["status"] == "interrupted"

"""backup-status.json on the drive: written during a backup, checked when the drive is plugged in."""
from __future__ import annotations

import errno
import json
import os

import pytest
from fastapi.testclient import TestClient

from smartbackup import cli
from smartbackup.core import runner as runner_mod
from smartbackup.core import status as status_mod
from smartbackup.core.config import BackupPaths, SettingsStore
from smartbackup.core.manifest import Manifest
from smartbackup.core.runner import BackupJob
from smartbackup.server.app import create_app

from .conftest import COMPUTER, run_backup, write

TOKEN = "test-token"


def status_of(dest, computer=COMPUTER):
    return status_mod.read(BackupPaths.for_destination(dest), computer)


def test_completed_backup_writes_status_file(src, dest):
    res = run_backup(dest, src)
    path = BackupPaths.for_destination(dest).status
    assert path == dest / "SmartBackup" / "backup-status.json" and res["status_file"] == str(path)
    data = json.loads(path.read_text())
    assert data["format"] == 1 and data["backup_id"] and "about" in data
    sec = data["computers"][COMPUTER]
    assert sec["state"] == "completed" and sec["run_id"] == res["run_id"] and sec["kind"] == "full"
    assert sec["progress"]["files_done"] == sec["progress"]["files_total"] == 4
    assert sec["remaining"] == {"files": 0, "bytes": 0, "failed": 0}
    assert sec["last_completed_at"] == sec["finished_at"] and sec["sources"] == [str(src)]
    assert sec["counts"]["new_count"] == 4


def test_status_is_running_with_progress_during_backup(tmp_path, dest, monkeypatch):
    monkeypatch.setattr(status_mod, "HEARTBEAT_SECONDS", 0)
    s = tmp_path / "Documents"
    for i in range(10):
        write(s / f"f{i}.txt", f"file {i}")
    seen = []
    real = runner_mod.safe_copy

    def spy(src, dst, **kw):
        seen.append(status_of(dest))
        return real(src, dst, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", spy)
    run_backup(dest, s)
    assert all(sec["state"] == "running" and sec["phase"] == "copying" for sec in seen)
    assert seen[-1]["progress"]["files_total"] == 10 and seen[-1]["progress"]["files_done"] >= 8
    assert seen[-1]["remaining"]["files"] <= 2
    assert status_of(dest)["state"] == "completed"


def test_cancelled_backup_records_what_is_left_and_next_run_resumes(tmp_path, dest):
    s = tmp_path / "Documents"
    for i in range(30):
        write(s / f"f{i:02d}.txt", f"file {i}")
    job = BackupJob(str(dest), [str(s)])
    job._on_event = lambda ev: job.cancel.set() if ev["type"] == "copy" and ev.get("files_done", 0) >= 5 else None
    runner_mod.EMIT_INTERVAL, old = 0, runner_mod.EMIT_INTERVAL
    try:
        res = job.run()
    finally:
        runner_mod.EMIT_INTERVAL = old
    sec = status_of(dest)
    assert sec["state"] == "cancelled" and sec["remaining"]["files"] == 30 - res["new_count"]
    assert sec["last_completed_at"] is None

    res2 = run_backup(dest, s)
    sec = status_of(dest)
    assert res2["new_count"] == 30 - res["new_count"]
    assert sec["state"] == "completed" and sec["resumed_from_run_id"] == res["run_id"]
    assert sec["remaining"]["files"] == 0


@pytest.mark.skipif(os.name == "nt", reason="simulates unplugging by renaming the drive folder, which Windows refuses while the manifest is open")
def test_unplug_leaves_running_and_never_recreates_the_drive_folder(src, dest, monkeypatch, tmp_path):
    real = runner_mod.safe_copy
    parked = tmp_path / "parked"
    calls = {"n": 0}

    def unplug(s, d, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            dest.rename(parked)
            raise OSError(errno.ENOENT, "No such file or directory")
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", unplug)
    res = run_backup(dest, src)
    assert res["status"] == "failed"
    assert not dest.exists()  # nothing written to the computer's disk at the old mount point
    sec = status_mod.read(BackupPaths.for_destination(parked), COMPUTER)
    assert sec["state"] == "running"  # as it was when the drive went away


def test_other_computers_sections_are_kept(src, dest):
    run_backup(dest, src, computer="Other PC")
    run_backup(dest, src)
    data = status_mod.read_all(BackupPaths.for_destination(dest))
    assert set(data["computers"]) == {"Other PC", COMPUTER}


def test_stale_detection():
    assert not status_mod.is_stale({"state": "completed", "updated_at": "2000-01-01T00:00:00+00:00"})
    assert status_mod.is_stale({"state": "running", "updated_at": "2000-01-01T00:00:00+00:00"})
    assert status_mod.is_stale({"state": "running"})
    fresh = {"state": "running", "updated_at": status_mod._now()}
    assert not status_mod.is_stale(fresh)


# -- the check when the drive is plugged in -----------------------------------------
@pytest.fixture
def app(tmp_path):
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=None)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def _setup(client, app, src, dest):
    assert client.put("/api/settings", json={"destination": str(dest)}).status_code == 200
    assert client.post("/api/sources", json={"path": str(src)}).status_code == 201
    assert client.post("/api/runs").status_code == 202
    app.state.jobs.wait(30)


def _simulate_cut_off(dest, pending=("a.txt", "b.txt"), heartbeat="2000-01-01T00:00:00+00:00"):
    """As the drive looks after being unplugged mid-backup."""
    paths = BackupPaths.for_destination(dest)
    with Manifest(paths.manifest) as m:
        m.conn.executemany("UPDATE files SET state = 'pending', sha256 = NULL WHERE rel_path = ?",
                           [(p,) for p in pending])
        m.conn.execute("UPDATE runs SET status = 'running', finished_at = NULL")
        m.commit()
    data = status_mod.read_all(paths)
    sec = data["computers"][COMPUTER]
    sec.update(state="running", phase="copying", finished_at=None, updated_at=heartbeat,
               progress={"files_total": 4, "files_done": 2, "bytes_total": 100, "bytes_done": 40,
                         "current_file": "Documents/b.txt"})
    paths.status.write_text(json.dumps(data))


def test_plug_in_marks_stale_status_interrupted_and_offers_resume(client, app, src, dest):
    _setup(client, app, src, dest)
    assert client.get("/api/state").json()["backup"]["unfinished"] is None
    _simulate_cut_off(dest)
    state = client.get("/api/state").json()
    u = state["backup"]["unfinished"]
    assert u["from"] == "status_file" and u["reason"] == "interrupted" and u["files"] == 2
    assert u["progress"]["files_done"] == 2 and u["progress"]["files_total"] == 4
    sec = status_of(dest)  # the file on the drive was corrected too
    assert sec["state"] == "interrupted" and sec["remaining"]["files"] == 2 and sec["interrupted_detected_at"]

    assert client.post("/api/runs").status_code == 202  # resume
    app.state.jobs.wait(30)
    assert app.state.jobs.last.result["new_count"] == 2
    assert client.get("/api/state").json()["backup"]["unfinished"] is None
    assert status_of(dest)["state"] == "completed"


def test_fresh_heartbeat_is_not_treated_as_interrupted(client, app, src, dest):
    _setup(client, app, src, dest)
    _simulate_cut_off(dest, heartbeat=status_mod._now())  # e.g. the command line is backing up right now
    assert client.get("/api/state").json()["backup"]["unfinished"] is None
    assert status_of(dest)["state"] == "running"


def test_backup_without_status_file_falls_back_to_manifest(client, app, src, dest):
    _setup(client, app, src, dest)
    _simulate_cut_off(dest)
    BackupPaths.for_destination(dest).status.unlink()  # a backup made before status files existed
    u = client.get("/api/state").json()["backup"]["unfinished"]
    assert u["from"] == "manifest" and u["files"] == 2


def test_cli_status(src, dest, capsys):
    run_backup(dest, src)
    assert cli.main(["status", "--dest", str(dest)]) == 0
    out = capsys.readouterr().out
    assert f"{COMPUTER}: completed" in out and "last completed:" in out

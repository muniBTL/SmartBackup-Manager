"""The HTTP API end to end through FastAPI's TestClient (milestone 4: full flow without the UI)."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from smartbackup.core import runner as runner_mod
from smartbackup.core.config import SettingsStore
from smartbackup.server.app import create_app
from smartbackup.server.events import EventBus, sse_stream

from .conftest import tree_hashes, write

TOKEN = "test-token"


@pytest.fixture
def app(tmp_path):
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=None)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def wait_idle(app, timeout=30):
    deadline = time.monotonic() + timeout
    while app.state.jobs.current is not None:
        assert time.monotonic() < deadline, "job did not finish"
        time.sleep(0.02)
    return app.state.jobs.last


def setup(client, src, dest):
    assert client.put("/api/settings", json={"destination": str(dest)}).status_code == 200
    r = client.post("/api/sources", json={"path": str(src)})
    assert r.status_code == 201, r.text
    return r.json()


def test_token_required(app):
    with TestClient(app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"X-SBM-Token": "wrong"}).status_code == 401
        assert c.get(f"/api/state?token={TOKEN}").status_code == 200


def test_rejects_foreign_host_header(client):
    assert client.get("/api/state", headers={"host": "evil.example"}).status_code == 400


def test_full_flow(client, app, src, dest, tmp_path):
    state = client.get("/api/state").json()
    assert state["drive"]["configured"] is False

    # backing up before setup gives a clear error
    assert client.post("/api/runs").status_code == 400

    source = setup(client, src, dest)
    assert client.post("/api/sources", json={"path": str(src)}).status_code == 400  # duplicate
    assert client.post("/api/sources", json={"path": str(tmp_path / "nope")}).status_code == 400

    preview = client.post("/api/preview").json()
    assert preview["totals"]["new"] == 4 and preview["enough_space"]

    r = client.post("/api/runs")
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    job = wait_idle(app)
    assert job.status == "completed" and job.result["new_count"] == 4

    state = client.get("/api/state").json()
    assert state["drive"]["connected"] and state["backup"]["files"] == 4
    assert state["backup"]["last_run"]["id"] == run_id
    assert state["sources"][0]["alias"] == "TestMac/Documents" and state["computer"] == "TestMac"

    runs = client.get("/api/runs").json()
    assert runs[0]["status"] == "completed" and runs[0]["kind"] == "full"
    assert "Copied TestMac/Documents/a.txt" in client.get(f"/api/runs/{run_id}/log").text
    assert client.get("/api/runs/999/log").status_code == 404

    # incremental run, then verify
    write(src / "a.txt", "alpha v2")
    client.post("/api/runs")
    assert wait_idle(app).result["modified_count"] == 1
    assert client.post("/api/verify", json={"mode": "full"}).status_code == 202
    v = wait_idle(app)
    assert v.kind == "verify" and v.result["ok"] == 4 and v.result["mismatched_count"] == 0

    # browse and restore an old version and the whole source
    top = client.get("/api/browse").json()
    sid = top["sources"][0]["id"]
    files = {f["name"]: f for f in client.get(f"/api/browse?source_id={sid}").json()["files"]}
    assert len(files["a.txt"]["versions"]) == 1
    out = tmp_path / "restored"
    r = client.post("/api/restore", json={"items": [{"source_id": sid}], "target": str(out)})
    assert r.status_code == 202
    assert wait_idle(app).result["restored"] == 4
    assert tree_hashes(out / "TestMac" / "Documents") == tree_hashes(src)
    out2 = tmp_path / "old"
    client.post("/api/restore", json={"items": [{"source_id": sid, "path": "a.txt",
                                                 "version": files["a.txt"]["versions"][0]}],
                                      "target": str(out2)})
    wait_idle(app)
    assert (out2 / "TestMac" / "Documents" / "a.txt").read_text() == "alpha"

    # removing a source keeps its backup
    assert client.delete(f"/api/sources/{source['id']}").status_code == 200
    assert client.delete(f"/api/sources/{source['id']}").status_code == 404
    assert client.get("/api/state").json()["backup"]["files"] == 4


def test_one_job_at_a_time_and_cancel(client, app, tmp_path, dest, monkeypatch):
    s = tmp_path / "Documents"
    for i in range(20):
        write(s / f"f{i}.txt", str(i))
    setup(client, s, dest)
    gate = threading.Event()
    real = runner_mod.safe_copy

    def slow(src, dst, **kw):
        gate.wait(10)
        return real(src, dst, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", slow)
    run_id = client.post("/api/runs").json()["run_id"]
    assert client.post("/api/runs").status_code == 409
    assert client.post("/api/verify").status_code == 409
    assert client.post("/api/preview").status_code == 409
    assert client.get("/api/jobs/current").json()["current"]["kind"] == "backup"
    assert client.post(f"/api/runs/{run_id + 1}/cancel").status_code == 404
    assert client.post(f"/api/runs/{run_id}/cancel").status_code == 200
    gate.set()
    job = wait_idle(app)
    assert job.status == "cancelled"
    assert client.get("/api/runs").json()[0]["status"] == "cancelled"
    # the next click resumes
    client.post("/api/runs")
    job = wait_idle(app)
    assert job.status == "completed" and job.result["new_count"] + job.result["modified_count"] >= 1
    assert tree_hashes(dest / "SmartBackup" / "data" / "TestMac" / "Documents") == tree_hashes(s)


def test_drive_not_connected(client, src, dest):
    setup(client, src, dest)
    dest.rmdir()
    state = client.get("/api/state").json()
    assert state["drive"]["connected"] is False
    r = client.post("/api/runs")
    assert r.status_code == 409 and "not connected" in r.json()["detail"]


def test_settings_validation(client, tmp_path):
    assert client.put("/api/settings", json={"verify_mode": "weird"}).status_code == 400
    assert client.put("/api/settings", json={"destination": str(tmp_path / "nope")}).status_code == 400
    r = client.put("/api/settings", json={"exclusions": ["*.tmp", " ", "node_modules"]})
    assert r.json()["exclusions"] == ["*.tmp", "node_modules"]
    assert client.get("/api/settings").json()["exclusions"] == ["*.tmp", "node_modules"]


def test_drives_endpoint_lists(client):
    r = client.get("/api/drives")
    assert r.status_code == 200 and isinstance(r.json(), list)


def test_event_bus_streams_sse_frames():
    async def scenario():
        bus = EventBus()
        bus.publish({"type": "copy", "files_done": 1})
        frames = []
        disconnected = {"v": False}

        async def is_disconnected():
            return disconnected["v"]

        gen = sse_stream(bus, is_disconnected, heartbeat=0.05)
        frames.append(await gen.__anext__())          # retry hint
        frames.append(await gen.__anext__())          # latest event replayed
        threading.Thread(target=bus.publish, args=({"type": "done", "status": "completed"},)).start()
        frames.append(await gen.__anext__())          # live event from another thread
        frames.append(await gen.__anext__())          # heartbeat
        disconnected["v"] = True
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()
        assert bus.subscriber_count == 0
        return frames

    frames = asyncio.run(scenario())
    assert frames[0].startswith("retry:")
    assert '"files_done": 1' in frames[1]
    assert '"status": "completed"' in frames[2]
    assert frames[3] == ": keep-alive\n\n"


def test_failures_reveal_and_computer_name(client, app, src, dest, monkeypatch):
    setup(client, src, dest)
    real = runner_mod.safe_copy

    def flaky(s, d, **kw):
        if str(s).endswith("b.txt"):
            raise OSError(13, "Permission denied")
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", flaky)
    client.post("/api/runs")
    wait_idle(app)
    failures = client.get("/api/failures").json()
    assert [(f["rel_path"], f["last_error"]) for f in failures] == [("b.txt", "Permission denied")]
    assert client.get("/api/settings").json()["computer_name"] == "TestMac"  # pinned at first backup

    from smartbackup.core import system
    shown = []
    monkeypatch.setattr(system, "reveal", shown.append)
    sid = client.get("/api/browse").json()["sources"][0]["id"]
    r = client.post("/api/reveal", json={"source_id": sid, "path": "a.txt"})
    assert r.status_code == 200 and shown[0].replace("\\", "/").endswith("TestMac/Documents/a.txt")
    assert client.post("/api/reveal", json={"source_id": sid, "path": "nope.txt"}).status_code == 404
    assert client.post("/api/reveal", json={"source_id": sid, "path": "../../etc"}).status_code == 400

    assert client.put("/api/settings", json={"computer_name": "  "}).status_code == 400
    assert client.put("/api/settings", json={"computer_name": "Work:Mac"}).json()["computer_name"] == "Work-Mac"
    assert client.get("/api/runs").json() == []                       # Work-Mac has no runs yet
    assert len(client.get("/api/runs?all_computers=true").json()) == 1


def test_state_reports_format(client, src, dest):
    setup(client, src, dest)
    drive = client.get("/api/state").json()["drive"]
    assert "fs_type" in drive and "format_note" in drive

"""About, Help (user manual) and Exit."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from smartbackup import APP_NAME, DEVELOPER, __version__
from smartbackup.core import runner as runner_mod
from smartbackup.core.config import SettingsStore
from smartbackup.server import app as app_mod
from smartbackup.server.app import UI_DIR, create_app

from .conftest import write

TOKEN = "test-token"


@pytest.fixture
def quit_called():
    return threading.Event()


@pytest.fixture
def app(tmp_path, quit_called):
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=UI_DIR,
                      on_quit=quit_called.set)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def test_about(client):
    a = client.get("/api/about").json()
    assert (a["name"], a["version"], a["developer"], a["owner"]) == (
        "Smart Backup Manager", "1.2.1", "Claudification by Muni", "Claudification by Muni")
    assert (APP_NAME, __version__, DEVELOPER) == (a["name"], a["version"], a["developer"])


def test_version_matches_pyproject():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    assert f'version = "{__version__}"' in text


def test_user_manual_is_served_and_complete(client):
    r = client.get("/help/user-manual.html")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    page = r.text
    for anchor in ("start", "setup", "dashboard", "backup", "resume", "contents", "app-settings", "verify",
                   "eject", "troubleshooting", "about", "compare"):
        assert f'id="{anchor}"' in page
    assert "Claudification by Muni" in page and "Version 1.2.1" in page


def test_help_open_uses_browser(client, monkeypatch):
    opened = []
    monkeypatch.setattr(app_mod.webbrowser, "open", lambda url: opened.append(url) or True)
    r = client.post("/api/help/open")
    assert r.status_code == 200 and opened and opened[0].endswith("/help/user-manual.html")


def test_exit_when_idle(client, quit_called):
    r = client.post("/api/app/quit", json={})
    assert r.status_code == 202 and r.json()["stopping"] is None
    assert quit_called.wait(5)


def test_exit_unavailable_without_hook(tmp_path):
    app = create_app(SettingsStore(tmp_path / "s.json"), token=TOKEN, ui_dir=None)
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        assert c.post("/api/app/quit", json={}).status_code == 400


def test_exit_during_backup_needs_confirmation_then_stops_it_safely(client, app, quit_called, tmp_path, dest,
                                                                     monkeypatch):
    src = tmp_path / "Documents"
    for i in range(40):
        write(src / f"f{i:02d}.txt", f"file {i}")
    real = runner_mod.safe_copy

    def slow(s, d, **kw):
        time.sleep(0.05)
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", slow)
    client.put("/api/settings", json={"destination": str(dest)})
    client.post("/api/sources", json={"path": str(src)})
    assert client.post("/api/runs").status_code == 202

    r = client.post("/api/app/quit", json={})
    assert r.status_code == 409 and "backup is running" in r.json()["detail"]
    assert not quit_called.is_set()

    r = client.post("/api/app/quit", json={"stop_job": True})
    assert r.status_code == 202 and r.json()["stopping"] == "backup"
    assert quit_called.wait(10)
    last = app.state.jobs.last
    assert app.state.jobs.current is None and last.result["status"] == "cancelled"

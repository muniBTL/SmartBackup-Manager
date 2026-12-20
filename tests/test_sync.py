"""Copy / Merge after a comparison (core/syncer.py and /api/compare/sync*)."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from smartbackup.core.comparer import SAFETY_DIR, Comparison
from smartbackup.core.config import SettingsStore
from smartbackup.core.errors import BackupError
from smartbackup.core.syncer import Sync, plan
from smartbackup.server.app import create_app

from .conftest import write

TOKEN = "test-token"


@pytest.fixture
def pair(tmp_path):
    src, dst = tmp_path / "Master", tmp_path / "Copy"
    write(src / "same.txt", "same", mtime_s=1_700_000_000)
    write(dst / "same.txt", "same", mtime_s=1_700_000_000)
    write(src / "docs" / "a.txt", "only in master")                     # missing (whole folder)
    (src / "docs" / "empty").mkdir()                                     # empty folder missing
    write(src / "photos" / "p.jpg", b"\x01" * 4000, mtime_s=1_700_000_500)
    write(dst / "photos" / "p.jpg", b"\x01" * 1000, mtime_s=1_700_000_000)  # truncated copy
    write(src / "notes.txt", "AAAA", mtime_s=1_700_000_000)
    write(dst / "notes.txt", "BBBB", mtime_s=1_700_000_000)             # damaged: same size, other contents
    write(dst / "extra" / "x.txt", "only in copy")                      # extra
    os.symlink("target", src / "link")                                   # missing link
    return src, dst


def compared(src, dst, mode="full") -> Comparison:
    c = Comparison(str(src), str(dst), mode)
    c.run()
    return c


def test_plan_writes_nothing(pair):
    src, dst = pair
    before = sorted(p.as_posix() for p in dst.rglob("*"))
    p = plan(compared(src, dst), "to_destination", "all")
    assert (p["copy_count"], p["replace_count"], p["folder_count"]) == (2, 2, 2)
    assert sorted(p.as_posix() for p in dst.rglob("*")) == before


def test_missing_only(pair):
    src, dst = pair
    r = Sync(compared(src, dst), "to_destination", "missing").run()
    assert r["status"] == "completed" and (r["copied"], r["replaced"]) == (2, 0)
    assert (dst / "docs" / "a.txt").read_text() == "only in master"
    assert (dst / "docs" / "empty").is_dir()
    assert os.readlink(dst / "link") == "target"
    assert (dst / "photos" / "p.jpg").stat().st_size == 1000           # incomplete ones left alone
    assert (dst / "extra" / "x.txt").exists()                           # never deleted


def test_incomplete_only_keeps_old_versions(pair):
    src, dst = pair
    r = Sync(compared(src, dst), "to_destination", "incomplete").run()
    assert (r["copied"], r["replaced"]) == (0, 2)
    assert (dst / "photos" / "p.jpg").read_bytes() == b"\x01" * 4000
    assert (dst / "notes.txt").read_text() == "AAAA"
    assert not (dst / "docs").exists()
    safety = Path(r["safety_folder"])
    assert safety.parent.name == SAFETY_DIR and safety.parent.parent == dst
    assert (safety / "photos" / "p.jpg").stat().st_size == 1000         # old version kept
    assert (safety / "notes.txt").read_text() == "BBBB"
    assert "REPLACED notes.txt" in (safety / "copy-log.txt").read_text()
    # dates are carried over, so a quick comparison agrees too
    assert (dst / "notes.txt").stat().st_mtime_ns == (src / "notes.txt").stat().st_mtime_ns


def test_merge_all_then_identical_but_for_extras(pair):
    src, dst = pair
    Sync(compared(src, dst), "to_destination", "all").run()
    after = compared(src, dst).summary
    assert after["verdict"] == "complete_with_extras"                   # only the copy's own extra remains
    assert after["counts"]["missing"] == after["counts"]["different"] == 0


def test_to_source_brings_extras_back(pair):
    src, dst = pair
    c = compared(src, dst)
    p = plan(c, "to_source", "all")
    assert p["copy_count"] == 1 and p["folder_count"] == 1 and p["replace_count"] == 2
    assert p["warning_count"] == 1     # p.jpg would be replaced by an older, smaller copy; notes.txt has no hint
    r = Sync(c, "to_source", "missing").run()
    assert r["copied"] == 1 and (src / "extra" / "x.txt").read_text() == "only in copy"
    assert (src / "photos" / "p.jpg").stat().st_size == 4000             # master untouched by "missing"


def test_warnings_explain_risky_replacements(pair):
    src, dst = pair
    p = plan(compared(src, dst), "to_source", "incomplete")
    w = {x["path"]: x["warning"] for x in p["warnings"]}
    assert "newer" in w["photos/p.jpg"]          # the master's version is newer than the copy's
    p2 = plan(compared(src, dst), "to_destination", "incomplete")
    assert p2["warning_count"] == 0


def test_safety_folder_ignored_by_later_comparisons(pair):
    src, dst = pair
    Sync(compared(src, dst), "to_destination", "incomplete").run()
    items = {it["path"] for it in compared(src, dst).items}
    assert not any(SAFETY_DIR in p for p in items)


def test_file_that_appeared_is_not_overwritten(pair):
    src, dst = pair
    c = compared(src, dst)
    write(dst / "docs" / "a.txt", "made meanwhile")
    r = Sync(c, "to_destination", "missing").run()
    assert (dst / "docs" / "a.txt").read_text() == "made meanwhile"
    assert any(s["path"] == "docs/a.txt" for s in r["skipped"])


def test_source_gone_is_reported(pair):
    src, dst = pair
    c = compared(src, dst)
    (src / "docs" / "a.txt").unlink()
    r = Sync(c, "to_destination", "missing").run()
    assert r["failed"] and r["failed"][0]["path"] == "docs/a.txt"


def test_needs_a_complete_comparison(pair):
    src, dst = pair
    cancel = threading.Event()
    cancel.set()
    c = Comparison(str(src), str(dst), cancel=cancel)
    c.run()
    with pytest.raises(BackupError, match="complete comparison"):
        plan(c, "to_destination", "all")
    with pytest.raises(ValueError):
        plan(compared(src, dst), "sideways", "all")


def test_cancel_keeps_what_was_copied(pair):
    src, dst = pair
    cancel = threading.Event()
    cancel.set()
    r = Sync(compared(src, dst), "to_destination", "all", cancel=cancel).run()
    assert r["status"] == "cancelled"


# ---------------------------------------------------------------- API
@pytest.fixture
def app(tmp_path):
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=None)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def wait(app, timeout=30):
    deadline = time.monotonic() + timeout
    while app.state.compares.current is not None:
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_api_copy_flow(client, app, pair):
    src, dst = pair
    body = {"direction": "to_destination", "scope": "all"}
    assert client.post("/api/compare/sync/preview", json=body).status_code == 404   # nothing compared yet
    client.post("/api/compare", json={"source": str(src), "destination": str(dst)})
    wait(app)
    p = client.post("/api/compare/sync/preview", json=body).json()
    assert p["copy_count"] == 2 and p["replace_count"] == 2 and "actions" not in p
    assert client.post("/api/compare/sync/preview", json={**body, "scope": "x"}).status_code == 400

    r = client.post("/api/compare/sync", json=body)
    assert r.status_code == 202, r.text
    wait(app)
    st = client.get("/api/compare").json()
    assert st["sync"]["status"] == "completed" and st["sync"]["replaced"] == 2
    assert app.state.jobs.current is None and app.state.jobs.last is None             # backup lane untouched
    assert (dst / "docs" / "a.txt").exists()


def test_api_nothing_to_copy(client, app, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "f.txt", "x")
    write(b / "f.txt", "x")
    client.post("/api/compare", json={"source": str(a), "destination": str(b)})
    wait(app)
    r = client.post("/api/compare/sync", json={"direction": "to_destination", "scope": "all"})
    assert r.status_code == 400 and "Nothing to copy" in r.json()["detail"]

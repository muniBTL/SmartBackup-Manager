"""Compare two folders: the engine (core/comparer.py) and its API (/api/compare*)."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from smartbackup.core.comparer import Comparison, validate_pair
from smartbackup.core.config import SettingsStore
from smartbackup.server.app import create_app

from .conftest import tree_hashes, write

TOKEN = "test-token"


@pytest.fixture
def pair(tmp_path):
    """A master folder and a copy with one of every kind of difference."""
    src, dst = tmp_path / "Master", tmp_path / "Copy"
    for root in (src, dst):
        write(root / "same.txt", "same", mtime_s=1_700_000_000)
        write(root / "photos" / "a.jpg", b"\x01" * 5000, mtime_s=1_700_000_000)
        write(root / "photos" / "2023" / "b.jpg", b"\x02" * 3000, mtime_s=1_700_000_000)
        (root / "empty_both").mkdir()
    write(src / "photos" / "2023" / "c.jpg", "only in master")            # missing
    write(src / "docs" / "report.pdf", "pdf")                               # whole folder missing
    (src / "docs" / "empty").mkdir()
    write(dst / "junk" / "old.tmp", "extra")                                # extra folder + file
    write(dst / "photos" / "extra.png", "extra file")                       # extra file
    write(src / "size.txt", "short", mtime_s=1_700_000_000)
    write(dst / "size.txt", "much longer", mtime_s=1_700_000_000)          # size differs
    write(src / "content.txt", "AAAA", mtime_s=1_700_000_000)
    write(dst / "content.txt", "BBBB", mtime_s=1_700_000_000)              # same size+date, contents differ
    write(src / "touched.txt", "data", mtime_s=1_700_000_000)
    write(dst / "touched.txt", "data", mtime_s=1_700_009_000)              # same contents, date differs
    write(src / "clash", "a file")
    (dst / "clash").mkdir()                                                 # file vs folder
    write(src / ".DS_Store", "x")
    write(dst / "Thumbs.db", "y")                                           # system files
    return src, dst


def by_path(c: Comparison) -> dict:
    return {it["path"]: it for it in c.items}


def test_full_mode_classifies_every_file(pair):
    src, dst = pair
    before = tree_hashes(src), tree_hashes(dst)
    c = Comparison(str(src), str(dst), "full")
    s = c.run()
    items = by_path(c)
    assert s["status"] == "completed" and s["verdict"] == "differences"
    assert items["same.txt"]["status"] == "identical"
    assert items["photos/2023/b.jpg"]["status"] == "identical"
    assert items["photos/2023/c.jpg"]["status"] == "missing"
    assert items["docs/report.pdf"]["status"] == "missing"
    assert items["junk/old.tmp"]["status"] == "extra"
    assert items["photos/extra.png"]["status"] == "extra"
    assert items["size.txt"]["status"] == "different" and "Size" in items["size.txt"]["reason"]
    assert items["content.txt"]["status"] == "different" and "contents differ" in items["content.txt"]["reason"]
    assert items["touched.txt"]["status"] == "identical" and "dates differ" in items["touched.txt"]["reason"]
    assert items["clash"]["status"] == "type_mismatch"
    assert ".DS_Store" not in items and "Thumbs.db" not in items  # system files ignored by default
    assert s["counts"]["missing"] == 2 and s["counts"]["extra"] == 2 and s["counts"]["different"] == 2
    # read-only: neither folder was touched
    assert (tree_hashes(src), tree_hashes(dst)) == before


def test_quick_mode_uses_size_and_date(pair):
    src, dst = pair
    c = Comparison(str(src), str(dst), "quick")
    c.run()
    items = by_path(c)
    assert items["content.txt"]["status"] == "identical"   # cannot see contents in quick mode
    assert items["touched.txt"]["status"] == "different"
    assert items["touched.txt"]["newer"] == "destination"


def test_folder_rollup(pair):
    src, dst = pair
    c = Comparison(str(src), str(dst), "full")
    c.run()
    folders = {f["path"]: f for f in c.folders}
    assert folders["docs"]["status"] == "missing" and folders["docs"]["missing"] == 1
    assert folders["docs/empty"]["status"] == "missing"        # empty folders count too
    assert folders["junk"]["status"] == "extra"
    assert folders["empty_both"]["status"] == "identical"
    photos = folders["photos"]
    assert photos["status"] == "different"
    assert (photos["files"], photos["identical"], photos["missing"], photos["extra"]) == (4, 2, 1, 1)
    assert photos["direct_files"] == 2                          # a.jpg, extra.png
    assert folders["photos/2023"]["files"] == 2
    assert folders[""]["files"] == len(c.items)                 # the top folder sees everything
    assert c.summary["folder_counts"]["missing"] == 2


def test_identical_and_extras_verdicts(tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    for root in (src, dst):
        write(root / "x" / "1.txt", "one")
        write(root / "2.bin", os.urandom(3 * 1024 * 1024 + 5))  # several hash chunks
    write(dst / "2.bin", (src / "2.bin").read_bytes())
    s = Comparison(str(src), str(dst)).run()
    assert s["verdict"] == "identical" and s["match_percent"] == 100.0
    write(dst / "more.txt", "extra")
    s = Comparison(str(src), str(dst)).run()
    assert s["verdict"] == "complete_with_extras"


def test_include_system_files(pair):
    src, dst = pair
    c = Comparison(str(src), str(dst), ignore_system=False)
    c.run()
    items = by_path(c)
    assert items[".DS_Store"]["status"] == "missing" and items["Thumbs.db"]["status"] == "extra"


def test_symlinks_compared_by_target(tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    src.mkdir(); dst.mkdir()
    os.symlink("target-1", src / "link")
    os.symlink("target-2", dst / "link")
    os.symlink("same", src / "ok")
    os.symlink("same", dst / "ok")
    c = Comparison(str(src), str(dst))
    c.run()
    items = by_path(c)
    assert items["link"]["status"] == "different" and items["ok"]["status"] == "identical"


def test_validation(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    (a / "inner").mkdir()
    write(tmp_path / "file.txt", "x")
    with pytest.raises(ValueError, match="same folder"):
        validate_pair(str(a), str(a))
    with pytest.raises(ValueError, match="inside the source"):
        validate_pair(str(a), str(a / "inner"))
    with pytest.raises(ValueError, match="inside the destination"):
        validate_pair(str(a / "inner"), str(a))
    with pytest.raises(ValueError, match="not found"):
        validate_pair(str(a), str(tmp_path / "nope"))
    with pytest.raises(ValueError, match="not a folder"):
        validate_pair(str(a), str(tmp_path / "file.txt"))
    with pytest.raises(ValueError, match="both"):
        validate_pair("", str(a))


def test_cancel(pair):
    src, dst = pair
    cancel = threading.Event()
    cancel.set()
    s = Comparison(str(src), str(dst), cancel=cancel).run()
    assert s["status"] == "cancelled" and s["verdict"] == "incomplete"


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="permissions differ on Windows / as root")
def test_unreadable_file_is_reported(pair):
    src, dst = pair
    locked = dst / "same.txt"
    locked.chmod(0)
    try:
        c = Comparison(str(src), str(dst))
        c.run()
        it = by_path(c)["same.txt"]
        assert it["status"] == "error" and "destination" in it["reason"]
    finally:
        locked.chmod(0o644)


def test_export(pair, tmp_path):
    src, dst = pair
    c = Comparison(str(src), str(dst))
    c.run()
    out = c.export(str(tmp_path / "reports"))
    csv_text = Path(out["csv"]).read_text(encoding="utf-8-sig")
    assert csv_text.splitlines()[0].startswith("Path,Folder,Status")
    assert "photos/2023/c.jpg" in csv_text and len(csv_text.splitlines()) == len(c.items) + 1
    txt = Path(out["summary"]).read_text(encoding="utf-8")
    assert "DIFFERENCES FOUND" in txt and "Missing in destination:   2" in txt and "[MISSING  ] docs" in txt


# ---------------------------------------------------------------- API
@pytest.fixture
def app(tmp_path, monkeypatch):
    from smartbackup.core import system
    monkeypatch.setattr(system, "reveal", lambda p: None)  # do not open Finder during tests
    return create_app(SettingsStore(tmp_path / "settings.json"), token=TOKEN, ui_dir=None)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-SBM-Token": TOKEN}) as c:
        yield c


def wait_compare(app, timeout=30):
    deadline = time.monotonic() + timeout
    while app.state.compares.current is not None:
        assert time.monotonic() < deadline, "comparison did not finish"
        time.sleep(0.02)


def test_api_flow(client, app, pair, tmp_path):
    src, dst = pair
    assert client.get("/api/compare").json() == {"running": False, "job": None, "summary": None, "sync": None}
    assert client.get("/api/compare/files").status_code == 404           # nothing compared yet
    assert client.post("/api/compare", json={"source": str(src), "destination": str(src)}).status_code == 400
    assert client.post("/api/compare", json={"source": str(src), "destination": str(dst),
                                             "mode": "bogus"}).status_code == 400

    r = client.post("/api/compare", json={"source": str(src), "destination": str(dst)})
    assert r.status_code == 202, r.text
    wait_compare(app)
    st = client.get("/api/compare").json()
    assert st["running"] is False and st["summary"]["verdict"] == "differences"

    problems = client.get("/api/compare/files?status=problems").json()
    assert problems["total"] == 7 and all(r["status"] != "identical" for r in problems["rows"])
    missing = client.get("/api/compare/files?status=missing").json()
    assert {r["path"] for r in missing["rows"]} == {"photos/2023/c.jpg", "docs/report.pdf"}
    in_photos = client.get("/api/compare/files?folder=photos").json()
    assert in_photos["total"] == 4
    paged = client.get("/api/compare/files?limit=2&offset=1").json()
    assert len(paged["rows"]) == 2 and paged["total"] == st["summary"]["items_total"]
    assert client.get("/api/compare/files?q=REPORT").json()["total"] == 1
    assert client.get("/api/compare/files?status=nope").status_code == 400

    folders = client.get("/api/compare/folders?status=problems").json()
    assert {"docs", "junk", "photos"} <= {f["path"] for f in folders["rows"]}
    assert "empty_both" not in {f["path"] for f in folders["rows"]}

    out = client.post("/api/compare/export", json={"folder": str(tmp_path / "out")}).json()
    assert Path(out["csv"]).is_file() and Path(out["summary"]).is_file()

    assert client.post("/api/compare/cancel").status_code == 404          # nothing running


def test_compare_does_not_block_backup_jobs(client, app, pair):
    """A comparison runs in its own lane: backup/verify/restore state is untouched."""
    src, dst = pair
    client.post("/api/compare", json={"source": str(src), "destination": str(dst)})
    assert app.state.jobs.current is None
    wait_compare(app)
    assert client.get("/api/state").json()["jobs"] == {"current": None, "last": None}


def test_pick_folder_uses_the_window_dialog(client, app, tmp_path):
    """Browse... asks the server to open the app window's native dialog (pywebview's JS bridge is
    blocked by the page's Content-Security-Policy, so the page cannot call it directly)."""
    assert client.post("/api/pick-folder", json={}).json() == {"available": False, "path": None}
    calls = []
    app.state.pick_folder = lambda start: calls.append(start) or str(tmp_path)
    r = client.post("/api/pick-folder", json={"start": str(tmp_path)}).json()
    assert r == {"available": True, "path": str(tmp_path)} and calls == [str(tmp_path)]
    client.post("/api/pick-folder", json={"start": str(tmp_path / "gone")})
    assert calls[-1] == ""                                   # a start folder that does not exist is dropped
    app.state.pick_folder = lambda start: None               # dialog cancelled
    assert client.post("/api/pick-folder").json() == {"available": True, "path": None}

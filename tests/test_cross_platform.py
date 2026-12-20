"""Decisions of 2026-12-08: exFAT drives shared by Mac and Windows, a folder per computer,
keep all versions, platform-specific code in core/system/{macos,windows}.py."""
from __future__ import annotations

import os
import sqlite3
import types

import pytest

from smartbackup.core import names, system
from smartbackup.core.config import BackupPaths, Settings, SettingsStore
from smartbackup.core.drive import format_note, is_cross_platform
from smartbackup.core.manifest import SCHEMA_VERSION, Manifest
from smartbackup.core.restorer import RestoreItem, browse, restore
from smartbackup.core.system import macos, windows
from smartbackup.core.verifier import verify

from .conftest import data_dir, manifest_rows, run_backup, sha, tree_hashes, write


# -- names that exFAT and Windows reject -----------------------------------------
@pytest.mark.parametrize("name", ['Invoice 1:2.pdf', 'What?.txt', 'a*b<c>d|e"f\\g', "trailing dot.",
                                  "trailing space ", "tab\there", "plain.txt", "café ünïcode.txt"])
def test_encode_decode_round_trip(name):
    enc = names.encode_name(name)
    assert names.decode_name(enc) == name
    assert not set(enc) & set(':*?"<>|\\\t')
    assert not enc.endswith((" ", "."))
    assert len(enc) == len(name)  # exFAT's 255-character limit is unaffected


def test_encode_path_is_per_component():
    assert names.encode_path("a:b/c?d") == "ab/cd"
    assert names.decode_path(names.encode_path("x./y /z")) == "x./y /z"


def test_sanitize_computer_name():
    assert names.sanitize_computer_name("Muni's MacBook Pro") == "Muni's MacBook Pro"
    assert names.sanitize_computer_name('a/b:c*?') == "a-b-c-"
    assert names.sanitize_computer_name(" .. ") == "Computer"


@pytest.mark.skipif(os.name == "nt", reason="Mac-only: these names (? : \" |) cannot be created on Windows")
def test_mac_only_names_are_stored_encoded_and_restored_exactly(tmp_path, dest):
    s = tmp_path / "Documents"
    odd = ["Q1:Q2 report.txt", "why?.txt", "sub:dir/inner|file.txt", 'say "hi".txt']
    for i, n in enumerate(odd):
        write(s / n, f"content {i}")
    res = run_backup(dest, s)
    assert res["status"] == "completed" and res["new_count"] == 4 and res["error_count"] == 0
    on_drive = {p.relative_to(data_dir(dest)).as_posix() for p in data_dir(dest).rglob("*") if p.is_file()}
    assert on_drive == {names.encode_path(n) for n in odd}
    assert all(not set(p) & set(':?|"') for p in on_drive)
    assert set(manifest_rows(dest)) == set(odd)  # the manifest keeps the real names
    assert verify(str(dest), "full")["ok"] == 4

    out = tmp_path / "restored"
    restore(str(dest), [RestoreItem(1)], str(out))
    assert tree_hashes(out / "TestMac" / "Documents") == tree_hashes(s)

    # modify one: the old copy goes to versions under the encoded name, and browse finds it
    write(s / "why?.txt", "changed")
    run_backup(dest, s)
    listing = browse(str(dest), 1, "")
    f = next(x for x in listing["files"] if x["name"] == "why?.txt")
    assert len(f["versions"]) == 1
    out2 = tmp_path / "old"
    restore(str(dest), [RestoreItem(1, "why?.txt", f["versions"][0])], str(out2))
    assert (out2 / "TestMac" / "Documents" / "why?.txt").read_text() == "content 1"
    restore(str(dest), [RestoreItem(1, "sub:dir", None)], str(out2))
    assert (out2 / "TestMac" / "Documents" / "sub:dir" / "inner|file.txt").read_text() == "content 2"


@pytest.mark.skipif(os.name == "nt", reason="simulates Windows from a Mac: needs a ':' in a source file name")
def test_restore_on_windows_keeps_look_alike_names(tmp_path, dest, monkeypatch):
    s = tmp_path / "Documents"
    write(s / "a:b.txt", "x")
    run_backup(dest, s)
    monkeypatch.setattr(names.sys, "platform", "win32")
    out = tmp_path / "r"
    restore(str(dest), [RestoreItem(1)], str(out))
    assert (out / "TestMac" / "Documents" / "ab.txt").read_text() == "x"


# -- one drive, several computers -------------------------------------------------
def test_two_computers_share_a_drive(tmp_path, dest):
    mac = tmp_path / "mac" / "Documents"
    pc = tmp_path / "pc" / "Documents"
    write(mac / "m.txt", "from mac")
    write(pc / "p.txt", "from pc")
    r1 = run_backup(dest, mac, computer="MacBook-Pro")
    r2 = run_backup(dest, pc, computer="Office-PC")
    assert r1["kind"] == "full" and r2["kind"] == "full"  # each computer's first backup is full
    assert (data_dir(dest, computer="MacBook-Pro") / "m.txt").read_text() == "from mac"
    assert (data_dir(dest, computer="Office-PC") / "p.txt").read_text() == "from pc"
    assert run_backup(dest, mac, computer="MacBook-Pro")["kind"] == "incremental"

    with Manifest(BackupPaths.for_destination(dest).manifest) as m:
        assert m.list_computers() == ["MacBook-Pro", "Office-PC"]
        assert [r["id"] for r in m.list_runs(computer="Office-PC")] == [2]
        assert m.last_run("MacBook-Pro")["id"] == 3

    top = browse(str(dest))
    assert {(s["computer"], s["alias"]) for s in top["sources"]} == {
        ("MacBook-Pro", "MacBook-Pro/Documents"), ("Office-PC", "Office-PC/Documents")}
    # restore the PC's files from the Mac
    pc_id = next(s["id"] for s in top["sources"] if s["computer"] == "Office-PC")
    out = tmp_path / "out"
    restore(str(dest), [RestoreItem(pc_id)], str(out))
    assert (out / "Office-PC" / "Documents" / "p.txt").read_text() == "from pc"


def test_computer_name_is_pinned_on_first_save(tmp_path, monkeypatch):
    store = SettingsStore(tmp_path / "s.json")
    assert store.computer_name() == "TestMac"
    store.update(lambda s: None)
    monkeypatch.setattr(system, "computer_name", lambda: "Renamed Mac")
    assert SettingsStore(tmp_path / "s.json").computer_name() == "TestMac"


# -- upgrading a v1 backup ------------------------------------------------------------
V1_SCHEMA = """
CREATE TABLE sources (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, alias TEXT NOT NULL);
CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
  kind TEXT NOT NULL, new_count INTEGER DEFAULT 0, modified_count INTEGER DEFAULT 0,
  skipped_count INTEGER DEFAULT 0, error_count INTEGER DEFAULT 0, bytes_copied INTEGER DEFAULT 0);
CREATE TABLE files (id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
  rel_path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT, state TEXT NOT NULL,
  last_run_id INTEGER REFERENCES runs(id), UNIQUE (source_id, rel_path));
INSERT INTO sources VALUES (1, '/Users/me/Documents', 'Documents');
INSERT INTO runs (id, started_at, status, kind) VALUES (1, '2026-12-07T18:30:00', 'completed', 'full');
INSERT INTO files VALUES (1, 1, 'a.txt', 5, 1, 'abc', 'backed_up', 1);
PRAGMA user_version = 1;
"""


def test_v1_manifest_is_migrated(tmp_path):
    db = tmp_path / "manifest.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(V1_SCHEMA)
    conn.close()
    with Manifest(db) as m:
        assert m.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        src = m.get_source(1)
        assert (src["computer"], src["alias"], src["path"]) == ("", "Documents", "/Users/me/Documents")
        assert m.files_for_source(1)["a.txt"]["sha256"] == "abc"
        assert m.list_runs()[0]["computer"] == ""
        assert m.conn.execute("PRAGMA foreign_key_check").fetchall() == []
        m.mark_failed(1, "a.txt", 1, "boom")
        assert m.failures()[0]["last_error"] == "boom"


# -- drive formats -------------------------------------------------------------------
def test_format_notes():
    assert is_cross_platform("exfat") and is_cross_platform("msdos")
    assert format_note("exfat") is None
    assert "Windows cannot read" in format_note("apfs")
    assert "can read but not write" in format_note("ntfs")


# -- the Windows module, exercised from any system -------------------------------------
def test_windows_helpers(monkeypatch, tmp_path):
    monkeypatch.setenv("COMPUTERNAME", "OFFICE-PC")
    assert windows.computer_name() == "OFFICE-PC"
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert windows.app_data_dir() == tmp_path / "SmartBackup"
    online_only = types.SimpleNamespace(st_file_attributes=windows.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)
    local = types.SimpleNamespace(st_file_attributes=0x20)
    assert windows.is_cloud_placeholder_stat(online_only) and not windows.is_cloud_placeholder_stat(local)
    assert not windows.is_cloud_placeholder_name(".x.icloud")


def test_mac_dataless_files_are_skipped():
    assert macos.is_cloud_placeholder_stat(types.SimpleNamespace(st_flags=macos.SF_DATALESS))
    assert not macos.is_cloud_placeholder_stat(types.SimpleNamespace(st_flags=0))
    assert macos.is_cloud_placeholder_name(".Report.pdf.icloud")


def test_windows_file_in_use_message():
    e = OSError(13, "Permission denied")
    e.winerror = 32
    from smartbackup.core.errors import describe_os_error
    assert describe_os_error(e) == "The file is in use by another program"


def test_keep_all_versions_is_the_default():
    assert Settings().version_retention == "all"

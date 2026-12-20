"""Unit tests: scanner, differ, copier, manifest."""
from __future__ import annotations

import os
import threading

import pytest

from smartbackup.core.config import TMP_SUFFIX
from smartbackup.core.copier import safe_copy, tmp_path_for
from smartbackup.core.differ import MODIFIED, NEW, RETRY, diff
from smartbackup.core.errors import Cancelled, SourceChanged, SourceUnavailable
from smartbackup.core.manifest import Manifest
from smartbackup.core.runner import find_collisions
from smartbackup.core.scanner import ExclusionMatcher, FileRecord, scan

from .conftest import sha, write


# -- scanner ---------------------------------------------------------------
def test_scan_records_files_with_relative_posix_paths(src):
    res = scan(str(src))
    assert set(res.files) == {"a.txt", "b.txt", "sub/c.txt", "sub/deep/d.bin"}
    rec = res.files["sub/c.txt"]
    st = (src / "sub" / "c.txt").stat()
    assert (rec.size, rec.mtime_ns) == (st.st_size, st.st_mtime_ns)


def test_scan_exclusions(tmp_path):
    s = tmp_path / "home"
    write(s / ".DS_Store", "x")
    write(s / "node_modules" / "pkg" / "i.js", "x")
    write(s / "Library" / "Caches" / "c.db", "x")
    write(s / "Library" / "Prefs" / "p.plist", "x")
    write(s / "work" / ("f" + TMP_SUFFIX), "x")
    write(s / "keep.txt", "x")
    res = scan(str(s), ["*" + TMP_SUFFIX, ".DS_Store", "node_modules", "Library/Caches"])
    assert set(res.files) == {"Library/Prefs/p.plist", "keep.txt"}
    assert res.excluded_count == 4


def test_exclusion_path_pattern_matches_tail():
    m = ExclusionMatcher(["Library/Caches", "*.log"])
    assert m.excluded("Caches", "Library/Caches")
    assert m.excluded("Caches", "Users/me/Library/Caches")
    assert not m.excluded("Caches", "Caches")
    assert m.excluded("x.log", "a/x.log")


@pytest.mark.skipif(os.name == "nt", reason="iCloud .icloud placeholders exist only on macOS")
def test_scan_skips_symlinks_and_icloud_placeholders(tmp_path):
    s = tmp_path / "s"
    write(s / "real.txt", "x")
    write(s / ".Report.pdf.icloud", "stub")
    os.symlink(s / "real.txt", s / "link.txt")
    os.symlink(tmp_path, s / "loop")  # a dir symlink must not be followed
    res = scan(str(s))
    assert set(res.files) == {"real.txt"}
    assert sorted(res.symlinks) == ["link.txt", "loop"]
    assert res.cloud_placeholders == [".Report.pdf.icloud"]


def test_scan_skip_paths_and_missing_source(tmp_path):
    s = tmp_path / "s"
    write(s / "a.txt", "x")
    write(s / "SmartBackup" / "data" / "a.txt", "x")
    res = scan(str(s), skip_paths=[str(s / "SmartBackup")])
    assert set(res.files) == {"a.txt"}
    with pytest.raises(SourceUnavailable):
        scan(str(tmp_path / "nope"))


@pytest.mark.skipif(os.name == "nt", reason="chmod 0 does not make a folder unreadable on Windows")
def test_scan_unreadable_subfolder_is_reported(tmp_path):
    s = tmp_path / "s"
    write(s / "ok.txt", "x")
    write(s / "locked" / "secret.txt", "x")
    os.chmod(s / "locked", 0)
    try:
        res = scan(str(s))
    finally:
        os.chmod(s / "locked", 0o755)
    if os.geteuid() == 0:
        pytest.skip("root can read anything")
    assert set(res.files) == {"ok.txt"}
    assert res.unreadable_dirs == ["locked"]


def test_scan_cancel(src):
    ev = threading.Event()
    ev.set()
    with pytest.raises(Cancelled):
        scan(str(src), cancel=ev)


# -- differ ----------------------------------------------------------------
def _row(size, mtime, state="backed_up", sha256="h"):
    return {"size": size, "mtime_ns": mtime, "state": state, "sha256": sha256}


def test_diff_classification():
    scanned = {
        "new.txt": FileRecord("new.txt", 1, 1),
        "same.txt": FileRecord("same.txt", 2, 2),
        "size.txt": FileRecord("size.txt", 9, 3),
        "time.txt": FileRecord("time.txt", 4, 99),
        "pending.txt": FileRecord("pending.txt", 5, 5),
        "failed.txt": FileRecord("failed.txt", 6, 6),
        "back.txt": FileRecord("back.txt", 7, 7),
    }
    rows = {
        "same.txt": _row(2, 2),
        "size.txt": _row(3, 3),
        "time.txt": _row(4, 4),
        "pending.txt": _row(5, 5, "pending", None),
        "failed.txt": _row(6, 6, "failed"),
        "back.txt": _row(7, 7, "missing_at_source"),
        "gone.txt": _row(8, 8),
        "gone-before.txt": _row(8, 8, "missing_at_source"),
    }
    d = diff(scanned, rows)
    kinds = {i.record.rel_path: (i.reason, i.had_backup) for i in d.to_copy}
    assert kinds == {
        "new.txt": (NEW, False),
        "size.txt": (MODIFIED, True),
        "time.txt": (MODIFIED, True),
        "pending.txt": (RETRY, False),
        "failed.txt": (RETRY, True),
    }
    assert d.unchanged == 1
    assert d.reappeared == ["back.txt"]
    assert d.missing == ["gone.txt"]
    assert d.bytes_to_copy == 1 + 9 + 4 + 5 + 6


def test_diff_does_not_mark_unreadable_folders_missing():
    rows = {"locked/a.txt": _row(1, 1), "other.txt": _row(1, 1)}
    d = diff({}, rows, unreadable=["locked"])
    assert d.missing == ["other.txt"]


def test_find_collisions_case_and_normalization():
    files = {p: FileRecord(p, 1, 1) for p in ["Readme.md", "README.md", "café.txt", "café.txt", "x.txt"]}
    assert sorted(r.rel_path for r in find_collisions(files)) == ["Readme.md", "café.txt"]


# -- copier ----------------------------------------------------------------
def test_safe_copy_copies_and_hashes(src, tmp_path):
    s = src / "sub" / "deep" / "d.bin"
    d = tmp_path / "out" / "x" / "d.bin"
    res = safe_copy(s, d)
    assert d.read_bytes() == s.read_bytes()
    assert res.sha256 == sha(s)
    assert res.size == s.stat().st_size
    assert d.stat().st_mtime_ns == s.stat().st_mtime_ns  # copystat
    assert not tmp_path_for(d).exists()


def test_safe_copy_versions_existing_destination(tmp_path):
    s = write(tmp_path / "s.txt", "new")
    d = write(tmp_path / "b" / "s.txt", "old")
    v = tmp_path / "v" / "s.txt"
    res = safe_copy(s, d, version_path=v)
    assert d.read_text() == "new" and v.read_text() == "old" and res.versioned_to == v


def test_safe_copy_detects_source_change_and_leaves_no_partial(tmp_path):
    s = write(tmp_path / "s.bin", os.urandom(3 * 1024 * 1024))
    d = write(tmp_path / "b" / "s.bin", "previous good copy")

    def grow(_n):
        with open(s, "ab") as f:
            f.write(b"more")

    with pytest.raises(SourceChanged):
        safe_copy(s, d, version_path=tmp_path / "v" / "s.bin", on_progress=grow)
    assert d.read_text() == "previous good copy"
    assert not tmp_path_for(d).exists()
    assert not (tmp_path / "v" / "s.bin").exists()


def test_safe_copy_cancel_midway(tmp_path):
    s = write(tmp_path / "s.bin", os.urandom(3 * 1024 * 1024))
    d = tmp_path / "b" / "s.bin"
    ev = threading.Event()
    with pytest.raises(Cancelled):
        safe_copy(s, d, cancel=ev, on_progress=lambda n: ev.set())
    assert not d.exists() and not tmp_path_for(d).exists()


def test_tmp_name_stays_short_for_long_names(tmp_path):
    d = tmp_path / ("n" * 250 + ".txt")
    assert len(tmp_path_for(d).name) < 40


# -- manifest --------------------------------------------------------------
def test_manifest_aliases_are_unique(tmp_path):
    with Manifest(tmp_path / "m.db") as m:
        a = m.ensure_source("/Users/me/Pictures", "Mac")
        b = m.ensure_source("/Volumes/Old/pictures", "Mac")
        c = m.ensure_source("/Users/me/Pictures", "Mac")
        d = m.ensure_source("/Users/me/Pictures", "Other-Mac")      # same path, another computer
        e = m.ensure_source("C:\\Users\\me\\Pictures", "Office-PC")
        f = m.ensure_source("E:\\", "Office-PC")
        assert a["alias"] == "Mac/Pictures" and b["alias"] == "Mac/pictures-2" and c["id"] == a["id"]
        assert d["alias"] == "Other-Mac/Pictures" and e["alias"] == "Office-PC/Pictures"
        assert f["alias"] == "Office-PC/Drive E"


def test_manifest_files_under_escapes_like(tmp_path):
    with Manifest(tmp_path / "m.db") as m:
        sid = m.ensure_source("/s", "Mac")["id"]
        run = m.create_run("full")
        m.set_pending(sid, [FileRecord(p, 1, 1) for p in ["a_b/x", "aXb/y", "a_b", "a_bc/z"]], run)
        assert [r["rel_path"] for r in m.files_under(sid, "a_b")] == ["a_b", "a_b/x"]


# -- change times ---------------------------------------------------------------
def _ct_rec(rel, ctime):
    return FileRecord(rel, 5, 1_000, ctime)


def _ct_row(ctime, sha="abc"):
    return {"state": "backed_up", "sha256": sha, "size": 5, "mtime_ns": 1_000, "ctime_ns": ctime}


def test_change_time_of_another_kind_is_refreshed_not_checked():
    """Windows change times are stored negated. Creation times recorded by earlier versions (positive)
    are refreshed on the first run, not treated as edits (which would re-read every file)."""
    res = diff({"a": _ct_rec("a", -500)}, {"a": _ct_row(123)})
    assert not res.to_check and [r.rel_path for r in res.ctime_fill] == ["a"] and res.unchanged == 1
    res = diff({"a": _ct_rec("a", -500)}, {"a": _ct_row(-400)})      # same kind, moved: a real change
    assert [i.record.rel_path for i in res.to_check] == ["a"]
    res = diff({"a": _ct_rec("a", 0)}, {"a": _ct_row(123)})          # unknown (FAT/exFAT): no check
    assert not res.to_check and not res.ctime_fill and res.unchanged == 1


def test_change_time_on_this_system(tmp_path):
    from smartbackup.core import system
    f = write(tmp_path / "f.txt", "aaaa")
    st = f.stat()
    before = system.change_time_ns(str(f), st)
    assert before != 0
    if os.name == "nt":
        assert before < 0              # negated NTFS change time
    else:
        assert before == st.st_ctime_ns
    import time
    time.sleep(0.05)
    write(f, "bbbb")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # contents edited, date put back
    st2 = f.stat()
    assert st2.st_mtime_ns == st.st_mtime_ns
    assert system.change_time_ns(str(f), st2) != before

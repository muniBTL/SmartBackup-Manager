"""Scenario and fault-injection tests for full runs (plan section 14)."""
from __future__ import annotations

import errno
import os
import shutil

import pytest

from smartbackup.core import runner as runner_mod
from smartbackup.core.config import TMP_SUFFIX, BackupPaths
from smartbackup.core.errors import SourceChanged
from smartbackup.core.manifest import Manifest
from smartbackup.core.restorer import RestoreItem, browse, restore
from smartbackup.core.runner import BackupJob
from smartbackup.core.verifier import verify

from .conftest import bump_mtime, data_dir, manifest_rows, run_backup, sha, tree_hashes, write


def test_first_run_is_full_and_copies_everything(src, dest):
    res = run_backup(dest, src)
    assert res["status"] == "completed" and res["kind"] == "full"
    assert res["new_count"] == 4 and res["error_count"] == 0
    assert tree_hashes(data_dir(dest)) == tree_hashes(src)
    rows = manifest_rows(dest)
    assert all(r["state"] == "backed_up" for r in rows.values())
    assert rows["a.txt"]["sha256"] == sha(src / "a.txt")
    paths = BackupPaths.for_destination(dest)
    assert paths.run_log(1).exists() and paths.config.exists()


def test_second_run_with_no_changes_copies_nothing(src, dest):
    run_backup(dest, src)
    res = run_backup(dest, src)
    assert res["kind"] == "incremental"
    assert (res["new_count"], res["modified_count"], res["skipped_count"], res["bytes_copied"]) == (0, 0, 4, 0)


def test_added_and_modified_files(src, dest):
    run_backup(dest, src)
    write(src / "new.txt", "fresh")
    write(src / "a.txt", "alpha v2")
    res = run_backup(dest, src)
    assert (res["new_count"], res["modified_count"], res["skipped_count"]) == (1, 1, 3)
    assert res["versioned"] == 1
    assert (data_dir(dest) / "a.txt").read_text() == "alpha v2"
    versions = list(BackupPaths.for_destination(dest).versions.glob("*/TestMac/Documents/a.txt"))
    assert len(versions) == 1 and versions[0].read_text() == "alpha"


def test_same_size_modification_detected_by_mtime(src, dest):
    run_backup(dest, src)
    write(src / "a.txt", "ALPHA")
    bump_mtime(src / "a.txt")
    res = run_backup(dest, src)
    assert res["modified_count"] == 1
    assert (data_dir(dest) / "a.txt").read_text() == "ALPHA"


def test_deleted_file_is_kept_in_backup(src, dest):
    run_backup(dest, src)
    (src / "b.txt").unlink()
    res = run_backup(dest, src)
    assert res["missing"] == 1
    assert (data_dir(dest) / "b.txt").exists()
    assert manifest_rows(dest)["b.txt"]["state"] == "missing_at_source"
    # it comes back unchanged: no copy needed
    shutil.copy2(data_dir(dest) / "b.txt", src / "b.txt")
    res = run_backup(dest, src)
    assert res["new_count"] == 0 and res["modified_count"] == 0
    assert manifest_rows(dest)["b.txt"]["state"] == "backed_up"


def test_rename_is_one_missing_and_one_new(src, dest):
    run_backup(dest, src)
    (src / "a.txt").rename(src / "renamed.txt")
    res = run_backup(dest, src)
    assert (res["new_count"], res["missing"]) == (1, 1)
    assert (data_dir(dest) / "a.txt").exists() and (data_dir(dest) / "renamed.txt").exists()


def test_cancel_mid_run_then_resume(tmp_path, dest):
    s = tmp_path / "Documents"
    for i in range(30):
        write(s / f"f{i:02d}.txt", f"file {i}")
    job = BackupJob(str(dest), [str(s)])

    def on_event(ev):
        if ev["type"] == "copy" and ev.get("files_done", 0) >= 5:
            job.cancel.set()

    job._on_event = on_event
    runner_mod.EMIT_INTERVAL, old = 0, runner_mod.EMIT_INTERVAL
    try:
        res = job.run()
    finally:
        runner_mod.EMIT_INTERVAL = old
    assert res["status"] == "cancelled"
    copied = res["new_count"]
    assert 5 <= copied < 30
    states = [r["state"] for r in manifest_rows(dest).values()]
    assert states.count("pending") == 30 - copied
    assert not list(BackupPaths.for_destination(dest).data.rglob("*" + TMP_SUFFIX))

    res2 = run_backup(dest, s)
    assert res2["status"] == "completed" and res2["new_count"] == 30 - copied and res2["kind"] == "full"
    assert tree_hashes(data_dir(dest)) == tree_hashes(s)


@pytest.mark.skipif(os.name == "nt", reason="iCloud .icloud placeholders exist only on macOS")
def test_exclusions_icloud_and_symlinks_not_copied(tmp_path, dest):
    s = tmp_path / "Documents"
    write(s / "keep.txt", "k")
    write(s / ".DS_Store", "x")
    write(s / "node_modules" / "m.js", "x")
    write(s / ".Big.mov.icloud", "stub")
    os.symlink(s / "keep.txt", s / "alias.txt")
    res = run_backup(dest, s)
    assert res["new_count"] == 1
    assert sorted(p.name for p in data_dir(dest).rglob("*")) == ["keep.txt"]
    log = BackupPaths.for_destination(dest).run_log(1).read_text()
    assert "online-only file" in log and "symlink skipped" in log


def test_two_sources_with_same_name_get_suffix(tmp_path, dest):
    a = tmp_path / "one" / "Pictures"
    b = tmp_path / "two" / "Pictures"
    write(a / "x.jpg", "a")
    write(b / "x.jpg", "b")
    run_backup(dest, a, b)
    assert (data_dir(dest, "Pictures") / "x.jpg").read_text() == "a"
    assert (data_dir(dest, "Pictures-2") / "x.jpg").read_text() == "b"


def test_destination_inside_source_is_not_backed_up(tmp_path):
    s = tmp_path / "home"
    write(s / "a.txt", "x")
    res = run_backup(s, s)  # backup root is s/SmartBackup
    assert res["status"] == "completed" and res["new_count"] == 1
    res = run_backup(s, s)
    assert res["new_count"] == 0 and res["modified_count"] == 0


def test_missing_source_reports_error_and_marks_nothing_missing(src, dest, tmp_path):
    run_backup(dest, src)
    moved = tmp_path / "elsewhere"
    src.rename(moved)
    res = run_backup(dest, src)
    assert res["status"] == "completed" and res["error_count"] == 1 and res["missing"] == 0
    assert all(r["state"] == "backed_up" for r in manifest_rows(dest).values())


def test_preview_counts_without_writing(src, dest):
    res = BackupJob(str(dest), [str(src)]).preview()
    assert res["totals"]["new"] == 4 and res["enough_space"]
    assert not BackupPaths.for_destination(dest).root.exists()
    run_backup(dest, src)
    write(src / "a.txt", "changed!")
    res = BackupJob(str(dest), [str(src)]).preview()
    assert res["totals"]["modified"] == 1 and res["totals"]["unchanged"] == 3
    assert len(manifest_rows(dest)) == 4  # preview recorded nothing


# -- fault injection --------------------------------------------------------
def test_io_error_on_one_file_continues_and_retries_next_run(src, dest, monkeypatch):
    real = runner_mod.safe_copy

    def flaky(s, d, **kw):
        if str(s).endswith("b.txt"):
            raise OSError(errno.EIO, "Input/output error")
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", flaky)
    res = run_backup(dest, src)
    assert res["status"] == "completed" and res["error_count"] == 1 and res["new_count"] == 3
    assert manifest_rows(dest)["b.txt"]["state"] == "failed"

    monkeypatch.setattr(runner_mod, "safe_copy", real)
    res = run_backup(dest, src)
    assert res["new_count"] == 1 and res["error_count"] == 0
    assert manifest_rows(dest)["b.txt"]["state"] == "backed_up"


def test_file_that_keeps_changing_is_deferred(src, dest, monkeypatch):
    real = runner_mod.safe_copy

    def changing(s, d, **kw):
        if str(s).endswith("a.txt"):
            raise SourceChanged(str(s))
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", changing)
    res = run_backup(dest, src)
    assert res["status"] == "completed" and res["deferred"] == 1
    assert manifest_rows(dest)["a.txt"]["state"] == "pending"


def test_not_enough_space_blocks_before_copying(src, dest, monkeypatch):
    monkeypatch.setattr(runner_mod, "disk_space", lambda p: {"total_bytes": 10, "free_bytes": 10})
    res = run_backup(dest, src)
    assert res["status"] == "failed" and "Not enough free space" in res["message"]
    assert res["new_count"] == 0
    assert not data_dir(dest).exists() or not any(p.is_file() for p in data_dir(dest).rglob("*"))


def test_drive_full_mid_copy_fails_run(src, dest, monkeypatch):
    real = runner_mod.safe_copy
    calls = {"n": 0}

    def fills_up(s, d, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", fills_up)
    res = run_backup(dest, src)
    assert res["status"] == "failed" and "full" in res["message"]
    assert res["new_count"] == 1


@pytest.mark.skipif(os.name == "nt", reason="simulates unplugging by renaming the drive folder, which Windows refuses while the manifest is open")
def test_drive_unplugged_mid_run(src, dest, monkeypatch, tmp_path):
    real = runner_mod.safe_copy
    calls = {"n": 0}
    parked = tmp_path / "parked"

    def unplug(s, d, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            dest.rename(parked)  # the volume disappears
            raise OSError(errno.ENOENT, "No such file or directory")
        return real(s, d, **kw)

    monkeypatch.setattr(runner_mod, "safe_copy", unplug)
    res = run_backup(dest, src)
    assert res["status"] == "failed" and "disconnected" in res["message"]

    parked.rename(dest)  # plugged back in
    monkeypatch.setattr(runner_mod, "safe_copy", real)
    res = run_backup(dest, src)
    assert res["status"] == "completed"
    assert tree_hashes(data_dir(dest)) == tree_hashes(src)


def test_crash_recovery_fails_stale_run_and_removes_temp_files(src, dest):
    run_backup(dest, src)
    paths = BackupPaths.for_destination(dest)
    with Manifest(paths.manifest) as m:
        stale = m.create_run("incremental")
    leftover = write(data_dir(dest) / (".abc" + TMP_SUFFIX), "partial")
    res = run_backup(dest, src)
    assert res["status"] == "completed"
    assert not leftover.exists()
    with Manifest(paths.manifest) as m:
        assert m.get_run(stale)["status"] == "failed"


# -- verify and restore -------------------------------------------------------
def test_verify_quick_and_full(src, dest):
    run_backup(dest, src)
    assert verify(str(dest), "full")["ok"] == 4
    target = data_dir(dest) / "b.txt"
    st = target.stat()
    target.write_bytes(b"X" * st.st_size)                 # same size, silent corruption
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))  # and same time
    assert verify(str(dest), "quick")["mismatched_count"] == 0  # quick cannot see this
    full = verify(str(dest), "full")
    assert full["mismatched_count"] == 1 and full["mismatched"][0]["file"] == "TestMac/Documents/b.txt"
    (data_dir(dest) / "a.txt").unlink()
    q = verify(str(dest), "quick")
    assert q["missing"] == ["TestMac/Documents/a.txt"] and q["ok"] == 3  # b.txt corruption is invisible to quick


def test_restore_everything_matches_source(src, dest, tmp_path):
    run_backup(dest, src)
    out = tmp_path / "restored"
    res = restore(str(dest), [RestoreItem(1)], str(out))
    assert res["status"] == "completed" and res["restored"] == 4 and not res["hash_mismatches"]
    assert tree_hashes(out / "TestMac" / "Documents") == tree_hashes(src)


def test_verify_and_restore_finish_with_a_done_event(src, dest, tmp_path):
    # The UI waits for type == "done"; the report's own "type" key must not replace it.
    run_backup(dest, src)
    for run in (lambda ev: verify(str(dest), "quick", on_event=ev),
                lambda ev: restore(str(dest), [RestoreItem(1)], str(tmp_path / "r"), on_event=ev)):
        events = []
        run(events.append)
        assert events[-1]["type"] == "done" and events[-1]["status"] == "completed"
        assert events[-1]["job"] in ("verify", "restore")


def test_restore_folder_old_version_and_no_overwrite(src, dest, tmp_path):
    run_backup(dest, src)
    write(src / "sub" / "c.txt", "charlie v2")
    run_backup(dest, src)
    listing = browse(str(dest), 1, "sub")
    c = next(f for f in listing["files"] if f["name"] == "c.txt")
    assert len(c["versions"]) == 1 and listing["dirs"][0]["name"] == "deep"

    out = tmp_path / "r"
    res = restore(str(dest), [RestoreItem(1, "sub/c.txt", c["versions"][0])], str(out))
    assert res["restored"] == 1 and (out / "TestMac" / "Documents" / "sub" / "c.txt").read_text() == "charlie"

    res = restore(str(dest), [RestoreItem(1, "sub")], str(out))
    assert res["skipped_existing"] == ["TestMac/Documents/sub/c.txt"] and res["restored"] == 1
    res = restore(str(dest), [RestoreItem(1, "sub")], str(out), overwrite=True)
    assert res["restored"] == 2 and (out / "TestMac" / "Documents" / "sub" / "c.txt").read_text() == "charlie v2"


def test_restore_rejects_path_traversal_and_backup_target(src, dest, tmp_path):
    run_backup(dest, src)
    with pytest.raises(ValueError):
        restore(str(dest), [RestoreItem(1, "../../etc")], str(tmp_path / "x"))
    from smartbackup.core.errors import BackupError
    with pytest.raises(BackupError):
        restore(str(dest), [RestoreItem(1)], str(BackupPaths.for_destination(dest).data / "x"))


@pytest.mark.skipif(not os.environ.get("SBM_LARGE"), reason="set SBM_LARGE=1 for the large data test")
def test_large_tree(tmp_path, dest):
    s = tmp_path / "big"
    for i in range(100_000):
        write(s / f"d{i // 1000:03d}" / f"f{i}.txt", str(i))
    write(s / "video.bin", os.urandom(1024 * 1024) * 2048)  # 2 GB
    res = run_backup(dest, s)
    assert res["status"] == "completed" and res["new_count"] == 100_001
    res = run_backup(dest, s)
    assert res["new_count"] == 0 and res["skipped_count"] == 100_001

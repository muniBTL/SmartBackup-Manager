from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Dict

import pytest

from smartbackup.core.config import BackupPaths
from smartbackup.core.manifest import Manifest
from smartbackup.core.runner import BackupJob


def write(path: Path, data, mtime_s: float = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    if mtime_s is not None:
        os.utime(path, (mtime_s, mtime_s))
    return path


def bump_mtime(path: Path, seconds: float = 10) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + int(seconds * 1e9)))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_hashes(root: Path) -> Dict[str, str]:
    return {p.relative_to(root).as_posix(): sha(p) for p in root.rglob("*") if p.is_file()}


COMPUTER = "TestMac"


@pytest.fixture(autouse=True)
def fixed_computer_name(monkeypatch):
    """Every test runs as computer "TestMac", whatever this machine is called."""
    from smartbackup.core import system
    monkeypatch.setattr(system, "computer_name", lambda: COMPUTER)


@pytest.fixture
def src(tmp_path) -> Path:
    s = tmp_path / "Documents"
    write(s / "a.txt", "alpha")
    write(s / "b.txt", "bravo" * 100)
    write(s / "sub" / "c.txt", "charlie")
    write(s / "sub" / "deep" / "d.bin", os.urandom(3 * 1024 * 1024 + 17))  # spans several 1 MB chunks
    return s


@pytest.fixture
def dest(tmp_path) -> Path:
    d = tmp_path / "Volumes" / "MyDrive"
    d.mkdir(parents=True)
    return d


def run_backup(dest, *sources, **kw) -> dict:
    return BackupJob(str(dest), [str(s) for s in sources], **kw).run()


def manifest_rows(dest) -> Dict[str, dict]:
    with Manifest(BackupPaths.for_destination(dest).manifest) as m:
        return {r["rel_path"]: dict(r) for r in m.iter_files()}


def data_dir(dest, folder="Documents", computer=COMPUTER) -> Path:
    return BackupPaths.for_destination(dest).data_file(f"{computer}/{folder}")

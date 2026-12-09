"""Settings, default exclusions, and the on-drive backup layout."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import system
from .names import encode_path, sanitize_computer_name

BACKUP_DIR_NAME = "SmartBackup"   # folder created at the root of the destination drive
META_DIR_NAME = ".sbm"
DATA_DIR_NAME = "data"
TMP_SUFFIX = ".sbm-tmp"
CHUNK_SIZE = 1024 * 1024          # 1 MB copy and hash chunks
SPACE_HEADROOM = 64 * 1024 * 1024  # free space kept in reserve beyond the bytes to copy

DEFAULT_EXCLUSIONS: List[str] = [
    ".DS_Store",
    ".Trash",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    ".TemporaryItems",
    "Library/Caches",
    "node_modules",
    "*" + TMP_SUFFIX,
    # Windows
    "$RECYCLE.BIN",
    "System Volume Information",
    "Thumbs.db",
    "desktop.ini",
    "AppData/Local/Temp",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
]

VERIFY_MODES = ("quick", "full")


@dataclass(frozen=True)
class BackupPaths:
    """Where everything lives inside <destination>/SmartBackup/."""

    root: Path

    @classmethod
    def for_destination(cls, destination: os.PathLike | str) -> "BackupPaths":
        return cls(Path(destination) / BACKUP_DIR_NAME)

    @property
    def data(self) -> Path:
        return self.root / DATA_DIR_NAME

    @property
    def meta(self) -> Path:
        return self.root / META_DIR_NAME

    @property
    def manifest(self) -> Path:
        return self.meta / "manifest.db"

    @property
    def versions(self) -> Path:
        return self.meta / "versions"

    @property
    def logs(self) -> Path:
        return self.meta / "logs"

    @property
    def config(self) -> Path:
        return self.meta / "config.json"

    @property
    def status(self) -> Path:
        """Human-readable status of the latest backup per computer (see core/status.py)."""
        return self.root / "backup-status.json"

    @property
    def identity(self) -> Path:
        """Holds this backup's unique id, so the drive is recognised whatever it is mounted as."""
        return self.meta / "backup-id.json"

    def exists(self) -> bool:
        return self.manifest.exists()

    def ensure(self) -> None:
        for d in (self.data, self.meta, self.versions, self.logs):
            d.mkdir(parents=True, exist_ok=True)

    def run_log(self, run_id: int) -> Path:
        return self.logs / f"run-{run_id:04d}.log"

    def data_file(self, alias: str, rel_path: str = "") -> Path:
        """Where a source file lives on the drive. alias is "<Computer>/<folder>"."""
        p = self.data / encode_path(alias)
        return p / encode_path(rel_path) if rel_path else p

    def version_file(self, version: str, alias: str, rel_path: str = "") -> Path:
        p = self.versions / version / encode_path(alias)
        return p / encode_path(rel_path) if rel_path else p


def default_settings_path() -> Path:
    override = os.environ.get("SMARTBACKUP_SETTINGS")
    if override:
        return Path(override)
    return system.app_data_dir() / "settings.json"


def default_computer_name() -> str:
    return sanitize_computer_name(system.computer_name())


@dataclass
class Settings:
    """Per-Mac settings: what to back up and where to."""

    destination: Optional[str] = None
    computer_name: Optional[str] = None  # folder name on the drive; fixed once saved
    sources: List[dict] = field(default_factory=list)  # [{"id": 1, "path": "/Users/me/Documents"}]
    exclusions: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUSIONS))
    verify_mode: str = "quick"
    version_retention: str = "all"  # decided: keep every old version; nothing is ever deleted
    next_source_id: int = 1
    backup_id: Optional[str] = None  # id of the backup on the chosen drive (see read_backup_id)
    last_verify: Optional[dict] = None  # summary of the last completed verify

    def source_paths(self) -> List[str]:
        return [s["path"] for s in self.sources]


class SettingsStore:
    """Loads and atomically saves Settings as JSON. Thread-safe."""

    def __init__(self, path: Optional[os.PathLike] = None):
        self.path = Path(path) if path else default_settings_path()
        self._lock = threading.RLock()
        self._settings = self._load()

    def _load(self) -> Settings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Settings()
        known = {k: v for k, v in raw.items() if k in Settings.__dataclass_fields__}
        return Settings(**known)

    def computer_name(self) -> str:
        """The saved name, or this computer's current name until settings are first saved."""
        return self.get().computer_name or default_computer_name()

    def get(self) -> Settings:
        with self._lock:
            return Settings(**json.loads(json.dumps(asdict(self._settings))))

    def save(self, settings: Settings) -> None:
        with self._lock:
            if not settings.computer_name:  # pin it, so renaming the computer keeps one backup folder
                settings.computer_name = default_computer_name()
            write_json_atomic(self.path, asdict(settings))
            self._settings = settings

    def update(self, fn) -> Settings:
        """Apply fn(settings) to a copy and save it; returns the saved settings."""
        with self._lock:
            s = self.get()
            fn(s)
            self.save(s)
            return s


def read_backup_id(paths: BackupPaths) -> Optional[str]:
    """The id written into a backup when it was created, or None (no backup, or an older one)."""
    try:
        value = json.loads(paths.identity.read_text(encoding="utf-8")).get("backup_id")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


def ensure_backup_id(paths: BackupPaths) -> str:
    """Read the backup's id, giving it one first if it has none (new or older backups)."""
    found = read_backup_id(paths)
    if found:
        return found
    new_id = uuid.uuid4().hex
    created = datetime.now().astimezone().isoformat(timespec="seconds")
    write_json_atomic(paths.identity, {"backup_id": new_id, "created_at": created}, create_dirs=False)
    return new_id


def write_json_atomic(path: Path, data, create_dirs: bool = True) -> None:
    """create_dirs=False for files on the backup drive written mid-run: if the drive was unplugged,
    creating the folder again would put it on the computer's own disk under the old mount point."""
    if create_dirs:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def format_bytes(n: float) -> str:
    """1536 -> '1.5 KB'. Decimal units, as Finder shows them."""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"

"""Entry point bundled by PyInstaller on both Mac and Windows."""
import os
import sys


def _ensure_output_streams() -> None:
    """A windowed (no console) Windows program has sys.stdout and sys.stderr set to None, so the first
    print() or log line would crash it at start-up. Send them to a log file in the app's data folder
    instead (%APPDATA%\\SmartBackup\\app-output.log), which also helps when something goes wrong."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from smartbackup.core import system
        folder = system.app_data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stream = open(folder / "app-output.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


_ensure_output_streams()

from smartbackup.main import main  # noqa: E402  (after the streams exist)

if __name__ == "__main__":
    sys.exit(main())

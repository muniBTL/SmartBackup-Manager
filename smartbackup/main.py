"""Start the local server and open the UI (pywebview window if installed, else the browser).

  python -m smartbackup.main               # window or browser
  python -m smartbackup.main --no-window   # just serve; prints the URL
"""
from __future__ import annotations

import argparse
import secrets
import socket
import sys
import threading
import time
import webbrowser

import uvicorn

from . import APP_NAME
from .core.config import SettingsStore
from .server.app import create_app


class Bridge:
    """Methods the page can call through window.pywebview.api (native window only)."""

    def __init__(self) -> None:
        self._window = None  # private: pywebview must not expose the window object to JavaScript

    def pick_folder(self, start: str = ""):
        import webview

        dialog = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
        result = self._window.create_file_dialog(dialog, directory=start or "")
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else result


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="smartbackup-app")
    ap.add_argument("--port", type=int, default=0, help="default: a random free port")
    ap.add_argument("--no-window", action="store_true", help="serve only; do not open a window or browser")
    ap.add_argument("--insecure-no-token", action="store_true", help="development only: disable the API token")
    args = ap.parse_args(argv)

    token = None if args.insecure_no_token else secrets.token_urlsafe(24)
    port = args.port or free_port()
    window = {"w": None}  # the native window, once created

    def quit_app() -> None:
        """The Exit button: close the window (which ends webview.start) and stop the server."""
        server.should_exit = True
        if window["w"] is not None:
            try:
                window["w"].destroy()
            except Exception:
                pass

    app = create_app(SettingsStore(), token, on_quit=quit_app)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    url = f"http://127.0.0.1:{port}/" + (f"?token={token}" if token else "")
    print(f"Smart Backup Manager running at {url}", flush=True)

    if args.no_window:
        server.run()
        return 0

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started and thread.is_alive():
        time.sleep(0.05)
    try:
        import webview  # pywebview, optional
    except ImportError:
        webbrowser.open(url)
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
    else:
        bridge = Bridge()
        bridge._window = window["w"] = webview.create_window(APP_NAME, url, js_api=bridge,
                                                             width=1200, height=820, min_size=(900, 600))
        app.state.pick_folder = bridge.pick_folder  # Browse... buttons use it via /api/pick-folder
        webview.start()
    server.should_exit = True
    thread.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())

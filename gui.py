#!/usr/bin/env python3
"""Native-style desktop launcher for the auto-clipper local FastAPI Web UI.

Starts the local FastAPI server on 127.0.0.1 and opens it inside a native
desktop window (pywebview, Chromium --app, or system GTK4 + WebKit 6.0 on
Linux), falling back cleanly to the default browser when headless/unavailable.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

import web_api

APP_TITLE = "Auto-Clipper"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8741
WINDOW_WIDTH = 1420
WINDOW_HEIGHT = 900

CHROMIUM_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "brave-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "vivaldi",
)

_GTK4_WEBKIT_RUNNER = r"""
import sys
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gio, Gtk, WebKit, Gdk

url = sys.argv[1]
title = sys.argv[2]
width = int(sys.argv[3])
height = int(sys.argv[4])

class AutoClipperWindow(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="local.autoclipper.webui", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def do_activate(self):
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.set_property("gtk-application-prefer-dark-theme", True)

        win = Gtk.ApplicationWindow(application=self)
        win.set_title(title)
        win.set_default_size(width, height)

        webview = WebKit.WebView()
        rgba = Gdk.RGBA()
        rgba.parse("#F6F2EA")
        webview.set_background_color(rgba)
        wsettings = webview.get_settings()
        wsettings.set_enable_developer_extras(True)
        wsettings.set_media_playback_requires_user_gesture(False)
        webview.load_uri(url)

        win.set_child(webview)
        win.present()

app = AutoClipperWindow()
raise SystemExit(app.run([]))
"""


def _pick_free_port(host: str, preferred: int) -> int:
    if preferred > 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    health_url = f"{url.rstrip('/')}/api/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=0.6) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.08)
    return False


def _has_graphical_session() -> bool:
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _can_use_pywebview() -> bool:
    try:
        import webview  # noqa: F401
    except ImportError:
        return False
    if sys.platform in ("darwin", "win32"):
        return True
    # On Linux, pywebview requires either PyQt/PySide WebEngine or PyGObject + WebKit2 4.x
    for mod in ("PyQt6.QtWebEngineWidgets", "PyQt5.QtWebEngineWidgets", "PySide6.QtWebEngineWidgets"):
        try:
            __import__(mod)
            return True
        except Exception:
            pass
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        for ver in ("4.1", "4.0"):
            try:
                gi.require_version("WebKit2", ver)
                __import__("gi.repository.WebKit2")
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _find_chromium() -> str | None:
    for name in CHROMIUM_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return None


def _system_python_has_gtk4_webkit() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    for py in ("/usr/bin/python3", shutil.which("python3")):
        if not py:
            continue
        try:
            res = subprocess.run(
                [
                    py,
                    "-c",
                    "import gi; gi.require_version('Gtk','4.0'); gi.require_version('WebKit','6.0'); "
                    "from gi.repository import Gtk, WebKit",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            if res.returncode == 0:
                return py
        except Exception:
            continue
    return None


def _launch_pywebview(url: str) -> int:
    import webview

    print(f"[gui] Opening native desktop window via pywebview ({url})")
    webview.create_window(
        APP_TITLE,
        url,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        min_size=(960, 640),
        background_color="#F6F2EA",
    )
    webview.start()
    return 0


def _launch_chromium_app(binary: str, url: str) -> int:
    print(f"[gui] Opening desktop app window via {Path(binary).name} --app ({url})")
    profile_dir = tempfile.mkdtemp(prefix="auto-clipper-app-")
    try:
        proc = subprocess.Popen(
            [
                binary,
                f"--app={url}",
                f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}",
                "--class=auto-clipper",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return proc.wait()
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)


def _launch_gtk4_webkit(sys_python: str, url: str) -> int:
    print(f"[gui] Opening native GTK4 + WebKit 6.0 window ({url})")
    env = os.environ.copy()
    # Avoid known WebKitGTK DMABuf blank-window issue on Linux NVIDIA + Wayland setups
    if Path("/dev/nvidia0").exists():
        env.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
    proc = subprocess.Popen(
        [sys_python, "-c", _GTK4_WEBKIT_RUNNER, url, APP_TITLE, str(WINDOW_WIDTH), str(WINDOW_HEIGHT)],
        env=env,
    )
    return proc.wait()


def _wait_forever(url: str, open_browser: bool) -> int:
    if open_browser:
        print(f"[gui] Opening {url} in default browser (press Ctrl+C to quit)")
        webbrowser.open(url)
    else:
        print(f"[gui] Local Web UI running at {url} (press Ctrl+C to quit)")
    stop_event = threading.Event()

    def _on_sig(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)
    while not stop_event.is_set():
        stop_event.wait(0.3)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Launch the auto-clipper local Web UI.")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port (0 = ephemeral, default: {DEFAULT_PORT})")
    p.add_argument(
        "--backend",
        choices=("auto", "pywebview", "chromium", "gtk4", "browser", "headless"),
        default="auto",
        help="Desktop window host (default: auto)",
    )
    p.add_argument("--headless", action="store_true", help="Serve HTTP only without opening a window")
    p.add_argument("--browser", action="store_true", help="Open in default system browser instead of app window")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    backend = "headless" if args.headless else ("browser" if args.browser else args.backend)

    port = _pick_free_port(args.host, args.port)
    url = f"http://{args.host}:{port}"

    uv_config = uvicorn.Config(
        web_api.app,
        host=args.host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not _wait_for_server(url):
        print("[gui] error: local FastAPI server did not become ready in time.", file=sys.stderr)
        server.should_exit = True
        return 1

    rc = 0
    try:
        if backend == "headless":
            rc = _wait_forever(url, open_browser=False)
        elif backend == "browser" or not _has_graphical_session():
            rc = _wait_forever(url, open_browser=_has_graphical_session())
        elif backend == "pywebview":
            rc = _launch_pywebview(url)
        elif backend == "chromium":
            chrome = _find_chromium()
            if not chrome:
                print("[gui] error: no Chromium/Chrome binary found in PATH.", file=sys.stderr)
                rc = 1
            else:
                rc = _launch_chromium_app(chrome, url)
        elif backend == "gtk4":
            sys_py = _system_python_has_gtk4_webkit()
            if not sys_py:
                print("[gui] error: GTK4 + WebKit 6.0 bindings not available.", file=sys.stderr)
                rc = 1
            else:
                rc = _launch_gtk4_webkit(sys_py, url)
        else:
            # auto priority: pywebview -> chromium --app -> native GTK4 WebKit 6.0 -> browser
            if _can_use_pywebview():
                rc = _launch_pywebview(url)
            else:
                chrome = _find_chromium()
                if chrome:
                    rc = _launch_chromium_app(chrome, url)
                else:
                    sys_py = _system_python_has_gtk4_webkit()
                    if sys_py:
                        t0 = time.monotonic()
                        rc = _launch_gtk4_webkit(sys_py, url)
                        if rc != 0 and (time.monotonic() - t0) < 2.0:
                            print("[gui] Native GTK4 window failed to initialize; falling back to system browser.")
                            rc = _wait_forever(url, open_browser=True)
                    else:
                        rc = _wait_forever(url, open_browser=True)
    except KeyboardInterrupt:
        rc = 0
    finally:
        web_api.stop_active_preview()
        if web_api.RUNNER.is_running():
            web_api.RUNNER.stop()
        server.should_exit = True
        server_thread.join(timeout=2.0)

    return rc


if __name__ == "__main__":
    raise SystemExit(main())

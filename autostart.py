"""
autostart.py - start the app quietly in the background when you log in to your computer.

So watched playlists keep downloading without you opening anything. The app runs with
`--background`: no browser tab is opened and output goes to a log file in the data folder.

  * Windows: a small script in your Startup folder (runs pythonw, so no console window)
  * macOS:   a LaunchAgent in ~/Library/LaunchAgents
  * Linux:   a .desktop entry in ~/.config/autostart
"""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

APP = Path(__file__).resolve().with_name("app.py")
NAME = "Drop and Download"


def _python(windowless: bool) -> str:
    exe = Path(sys.executable)
    if windowless and platform.system() == "Windows":
        w = exe.with_name("pythonw.exe")
        if w.is_file():
            return str(w)
    return str(exe)


def _entry() -> Path:
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "DropAndDownload.vbs"
    if system == "Darwin":
        return Path.home() / "Library" / "LaunchAgents" / "com.dropanddownload.app.plist"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autostart" / "drop-and-download.desktop"


def enabled() -> bool:
    return _entry().is_file()


def supported() -> bool:
    """In Docker the container's restart policy starts the app, not a login item."""
    return os.environ.get("MUSICDL_DOCKER") != "1"


def status() -> dict:
    if not supported():
        return {"enabled": False, "supported": False, "system": "Docker", "path": ""}
    return {"enabled": enabled(), "supported": True, "system": platform.system(), "path": str(_entry())}


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def enable() -> dict:
    if not supported():
        raise OSError("Not available in Docker: the container starts with Docker instead.")
    entry = _entry()
    entry.parent.mkdir(parents=True, exist_ok=True)
    system = platform.system()
    py = _python(windowless=True)
    if system == "Windows":
        # Run hidden (window style 0), don't wait. VBScript doubles quotes inside strings.
        cmd = f'"{py}" "{APP}" --background'.replace('"', '""')
        entry.write_text(f'CreateObject("WScript.Shell").Run "{cmd}", 0, False\r\n', encoding="utf-8")
    elif system == "Darwin":
        entry.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.dropanddownload.app</string>
  <key>ProgramArguments</key><array>
    <string>{_xml(py)}</string><string>{_xml(str(APP))}</string><string>--background</string>
  </array>
  <key>WorkingDirectory</key><string>{_xml(str(APP.parent))}</string>
  <key>RunAtLoad</key><true/>
</dict></plist>
""", encoding="utf-8")
    else:
        def q(s: str) -> str:
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        entry.write_text(f"""[Desktop Entry]
Type=Application
Name={NAME}
Comment=Downloads new songs from your watched playlists
Exec={q(py)} {q(str(APP))} --background
Path={APP.parent}
Terminal=false
X-GNOME-Autostart-enabled=true
""", encoding="utf-8")
    return status()


def disable() -> dict:
    try:
        _entry().unlink()
    except FileNotFoundError:
        pass
    return status()

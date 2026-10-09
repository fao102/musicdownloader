#!/usr/bin/env python3
"""Start the local FastAPI backend and open the React app in your browser.

    python app.py                 normal start, opens the app in your browser
    python app.py --background    quiet start (used by "Start when I log in", see autostart.py):
                                  no browser tab, output goes to <data folder>/app.log
"""
from __future__ import annotations

import json
import threading
import time
import webbrowser
import socket
import sys
from urllib.request import urlopen

import config


def already_running(url: str) -> bool:
    """Is a copy of this app already answering at `url`? (e.g. the one started at login)"""
    try:
        with urlopen(url + "/api/watches", timeout=3) as resp:
            return "watches" in json.loads(resp.read() or b"{}")
    except Exception:  # noqa: BLE001
        return False


def main() -> None:
    background = "--background" in sys.argv[1:]
    if background or sys.stdout is None:   # pythonw has no console: keep a log instead
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        log = open(config.DATA_DIR / "app.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stderr = log
        print(f"\n=== started {time.strftime('%Y-%m-%d %H:%M:%S')} (background) ===")

    import uvicorn  # noqa: PLC0415 - after the log redirect, so its output lands in the log too

    import accounts  # noqa: PLC0415
    import store  # noqa: PLC0415
    import watcher  # noqa: PLC0415

    url = config.base_url()
    try:
        # Uvicorn logs bind failures instead of raising them from run(); preflight to retain the
        # previous launcher's actionable error when another app copy already owns this port.
        with socket.socket(socket.AF_INET6 if ":" in config.HOST else socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((config.HOST, config.PORT))
    except OSError as exc:
        if already_running(url):
            # Typically the copy started in the background at login: just show it.
            print(f"Drop & Download is already running at {url}")
            if not background:
                webbrowser.open(url)
            return
        print(f"! Can't start on port {config.PORT}: {exc}")
        print(f"  Another program is using port {config.PORT}. Close it or set MUSICDL_PORT in .env.")
        sys.exit(1)

    print(f"Drop & Download running at {url}  (Ctrl+C to stop)")
    print(f"Saved data: {config.DB_PATH}")
    for account in accounts.status():
        state = (f"connected as {account['displayName']}" if account["connected"]
                 else "ready to log in" if account["loginConfigured"] or account.get("browserLogin")
                 else "connect it in the app with a token" if account.get("tokenPaste")
                 else "login needs a one-time setup (see the app)")
        print(f"{account['name']}: {state}")
    watching = len(store.list_watches())
    if watching:
        print(f"Watching {watching} playlist{'s' if watching != 1 else ''} for new songs "
              f"(every {watcher.interval_hours():g} hours)")
    if not (config.HERE / "frontend" / "dist" / "index.html").is_file():
        print("React bundle not built yet. Run: npm --prefix frontend run build  (or for development:"
              " npm --prefix frontend run dev)")
    elif config.IN_DOCKER:
        print(f"Open {url} in your browser.")
    elif not background:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    # uvicorn's default logging config expects real console streams; keep it simple in the background.
    uvicorn.run("api:app", host=config.HOST, port=config.PORT, log_level="warning",
                **({"log_config": None} if background else {}))


if __name__ == "__main__":
    main()

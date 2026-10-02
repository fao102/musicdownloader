#!/usr/bin/env python3
"""Start the local FastAPI backend and open the React app in your browser."""
from __future__ import annotations

import threading
import webbrowser
import socket
import sys

import uvicorn

import accounts
import config


def main() -> None:
    url = config.base_url()
    print(f"Drop & Download running at {url}  (Ctrl+C to stop)")
    print(f"Saved data: {config.DB_PATH}")
    for account in accounts.status():
        state = (f"connected as {account['displayName']}" if account["connected"]
                 else "ready to log in" if account["loginConfigured"]
                 else "login needs a one-time setup (see the app)")
        print(f"{account['name']}: {state}")
    try:
        # Uvicorn logs bind failures instead of raising them from run(); preflight to retain the
        # previous launcher's actionable error when another app copy already owns this port.
        with socket.socket(socket.AF_INET6 if ":" in config.HOST else socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((config.HOST, config.PORT))
        if (config.HERE / "frontend" / "dist" / "index.html").is_file():
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        else:
            print("React bundle not built yet. For development, run: npm --prefix frontend run dev")
        uvicorn.run("api:app", host=config.HOST, port=config.PORT, log_level="warning")
    except OSError as exc:
        print(f"! Can't start on port {config.PORT}: {exc}")
        print(f"  Another copy may be running at {url}. Close it or set MUSICDL_PORT in .env.")
        sys.exit(1)


if __name__ == "__main__":
    main()

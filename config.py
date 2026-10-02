"""
config.py - settings shared by app.py, musicdl.py and the account/storage modules.

Values come from environment variables, optionally loaded from a `.env` file next to this
script (see .env.example). Real environment variables win over the file.
"""

from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_env(path: Path = HERE / ".env") -> None:
    """Minimal .env reader: KEY=value lines, # comments, optional quotes. No dependency needed."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_env()


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


HOST = env("MUSICDL_HOST", "127.0.0.1")
PORT = int(env("MUSICDL_PORT", "8765"))
DEFAULT_OUT = env("MUSICDL_OUTPUT", str(Path.home() / "Music" / "musicdl"))

# Where connected accounts and the download queue are stored (an SQLite file).
DATA_DIR = Path(env("MUSICDL_DATA", str(Path.home() / ".musicdl"))).expanduser()
DB_PATH = DATA_DIR / "musicdl.db"

SPOTIFY_CLIENT_ID = env("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = env("SPOTIFY_CLIENT_SECRET")
SOUNDCLOUD_CLIENT_ID = env("SOUNDCLOUD_CLIENT_ID")
SOUNDCLOUD_CLIENT_SECRET = env("SOUNDCLOUD_CLIENT_SECRET")
# Legacy: a token pasted into .env still works for downloads, but connecting in the app is preferred.
SOUNDCLOUD_AUTH_TOKEN = env("SOUNDCLOUD_AUTH_TOKEN")


def base_url() -> str:
    """The address the browser uses for the app. OAuth redirect URIs are built from it."""
    host = "127.0.0.1" if HOST in {"0.0.0.0", "", "::"} else HOST
    return f"http://{host}:{PORT}"


def redirect_uri(service: str) -> str:
    return f"{base_url()}/auth/{service}/callback"

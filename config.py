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


# Set by the Docker image: there's no desktop, so no login windows / file explorer / login items.
IN_DOCKER = env("MUSICDL_DOCKER") == "1"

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


# The address your browser uses, when it differs from where the server listens (e.g. Docker
# publishing container port 8765 on the host as http://127.0.0.1:9000).
PUBLIC_URL = env("MUSICDL_PUBLIC_URL").rstrip("/")
# Extra "host:port" names the app may be reached by (comma separated), e.g. a NAS's LAN address.
EXTRA_HOSTS = {h.strip() for h in env("MUSICDL_ALLOWED_HOSTS").split(",") if h.strip()}


def base_url() -> str:
    """The address the browser uses for the app. OAuth redirect URIs are built from it."""
    if PUBLIC_URL:
        return PUBLIC_URL
    host = "127.0.0.1" if HOST in {"0.0.0.0", "", "::"} else HOST
    return f"http://{host}:{PORT}"


def allowed_hosts() -> set[str]:
    """Host headers the app answers to (blocks other websites reaching it via DNS rebinding).
    Empty set = allow any, only when listening on all interfaces without a known public address."""
    if HOST in {"0.0.0.0", "::", ""} and not PUBLIC_URL and not EXTRA_HOSTS:
        return set()
    hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}", f"{HOST}:{PORT}"} | EXTRA_HOSTS
    if PUBLIC_URL:
        public = PUBLIC_URL.split("://", 1)[-1].split("/", 1)[0]
        port = public.rsplit(":", 1)[1] if public.rsplit(":", 1)[-1].isdigit() else "80"
        hosts |= {public, f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    return hosts


def redirect_uri(service: str) -> str:
    return f"{base_url()}/auth/{service}/callback"

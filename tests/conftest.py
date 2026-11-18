"""Shared fixtures. Every test gets its own empty SQLite database and no real credentials,
so nothing touches ~/.musicdl or the network."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Before config is imported: never point at the real data folder.
os.environ["MUSICDL_DATA"] = tempfile.mkdtemp(prefix="musicdl-test-")

import pytest  # noqa: E402

import config  # noqa: E402
import store  # noqa: E402


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    for name in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SOUNDCLOUD_CLIENT_ID",
                 "SOUNDCLOUD_CLIENT_SECRET", "SOUNDCLOUD_AUTH_TOKEN"):
        monkeypatch.setattr(config, name, "")
        monkeypatch.delenv(name, raising=False)
    store.close()
    conn = store.connect(tmp_path / "test.db")
    yield conn
    store.close()


def make_job(**overrides) -> dict:
    job = {"input": "https://open.spotify.com/track/abc", "title": None, "source": "spotify",
           "kind": "track", "format": "mp3", "output": "/music", "split": False, "status": "queued",
           "done": 0, "total": None, "log": [], "added": 1.0, "started": None, "finished": None}
    job.update(overrides)
    return job

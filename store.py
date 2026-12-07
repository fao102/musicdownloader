"""
store.py - persistent storage (SQLite, Python standard library only).

One file, by default ~/.musicdl/musicdl.db (set MUSICDL_DATA to move it), holds:
  * accounts - connected Spotify / SoundCloud logins (tokens + profile info)
  * jobs     - the download queue and history, so it survives restarts
  * settings - values entered in the app (e.g. your Spotify Client ID), so no .env editing is needed
  * watches / watch_songs - playlists checked automatically for new songs, and every song the
    watcher has seen with what happened to it (so failed songs aren't retried forever)

The file lives outside the project folder so it never ends up in git, and on Mac/Linux
it is created readable by your user only, because it contains login tokens.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import config

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    service       TEXT PRIMARY KEY,          -- 'spotify' | 'soundcloud'
    method        TEXT NOT NULL,             -- 'oauth' (logged in) | 'token' (pasted token)
    user_id       TEXT,
    display_name  TEXT,
    profile_url   TEXT,
    avatar_url    TEXT,
    access_token  TEXT NOT NULL,
    refresh_token TEXT,
    expires_at    REAL,                      -- unix time; NULL = unknown / doesn't expire
    scope         TEXT,
    extra         TEXT NOT NULL DEFAULT '{}',-- JSON for service-specific bits
    connected_at  REAL NOT NULL,
    updated_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    input     TEXT NOT NULL,
    title     TEXT,                          -- friendly name (e.g. playlist name from your library)
    source    TEXT NOT NULL,
    kind      TEXT NOT NULL,
    format    TEXT NOT NULL,
    output    TEXT NOT NULL,
    split     INTEGER NOT NULL DEFAULT 0,
    status    TEXT NOT NULL,                 -- queued | running | done | failed | cancelled
    done      INTEGER NOT NULL DEFAULT 0,
    total     INTEGER,
    log       TEXT NOT NULL DEFAULT '[]',    -- JSON list of the last log lines
    added     REAL NOT NULL,
    started   REAL,
    finished  REAL,
    position  REAL                           -- order in the queue (lowest downloads first); added in v4
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS settings (        -- added in schema version 2
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watches (         -- added in schema version 3
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    service      TEXT NOT NULL,
    kind         TEXT NOT NULL,              -- 'playlist' | 'liked' | 'uploads'
    list_id      TEXT,
    input        TEXT NOT NULL,              -- the playlist's own link
    name         TEXT NOT NULL,
    format       TEXT NOT NULL,              -- download settings captured when you started watching
    output       TEXT NOT NULL,
    split        INTEGER NOT NULL DEFAULT 0,
    created      REAL NOT NULL,
    last_checked REAL,
    next_check   REAL,
    last_new     INTEGER,                    -- songs queued by the last check
    last_error   TEXT,
    UNIQUE (service, input)
);

CREATE TABLE IF NOT EXISTS watch_songs (     -- added in schema version 3
    watch_id   INTEGER NOT NULL,
    song       TEXT NOT NULL,                -- the song's own link
    title      TEXT,
    status     TEXT NOT NULL,                -- queued | done | failed | cancelled
    job_id     INTEGER,
    first_seen REAL NOT NULL,
    updated    REAL NOT NULL,
    PRIMARY KEY (watch_id, song)
);
CREATE INDEX IF NOT EXISTS watch_songs_job ON watch_songs(job_id);
"""

JOB_FIELDS = ("input", "title", "source", "kind", "format", "output", "split", "status",
              "done", "total", "log", "added", "started", "finished", "position")
ACCOUNT_FIELDS = ("method", "user_id", "display_name", "profile_url", "avatar_url", "access_token",
                  "refresh_token", "expires_at", "scope", "extra")

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open (and create / migrate) the database. Safe to call more than once."""
    global _conn
    with _lock:
        if _conn is not None:
            return _conn
        path = Path(path or config.DB_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if new and os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            conn.executescript(SCHEMA)
            # Tables made before version 4 have no queue order column; existing jobs keep their
            # old first-in-first-out order (api.py falls back to the job id).
            columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
            if "position" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN position REAL")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        _conn = conn
        return conn


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _db() -> sqlite3.Connection:
    return _conn or connect()


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #

def _account_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    acc = dict(row)
    acc["extra"] = json.loads(acc.get("extra") or "{}")
    return acc


def get_account(service: str) -> dict | None:
    with _lock:
        row = _db().execute("SELECT * FROM accounts WHERE service=?", (service,)).fetchone()
    return _account_row(row)


def list_accounts() -> dict[str, dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM accounts").fetchall()
    return {r["service"]: _account_row(r) for r in rows}


def save_account(service: str, **fields) -> dict:
    """Insert or replace the account for a service (one account per service)."""
    now = time.time()
    data = {k: fields.get(k) for k in ACCOUNT_FIELDS}
    data["extra"] = json.dumps(fields.get("extra") or {})
    cols = ", ".join(ACCOUNT_FIELDS)
    marks = ", ".join("?" for _ in ACCOUNT_FIELDS)
    with _lock:
        prev = _db().execute("SELECT connected_at FROM accounts WHERE service=?", (service,)).fetchone()
        connected = prev["connected_at"] if prev else now
        _db().execute(
            f"INSERT OR REPLACE INTO accounts (service, {cols}, connected_at, updated_at) "
            f"VALUES (?, {marks}, ?, ?)",
            (service, *[data[k] for k in ACCOUNT_FIELDS], connected, now),
        )
    return get_account(service)  # type: ignore[return-value]


def update_tokens(service: str, access_token: str, refresh_token: str | None,
                  expires_at: float | None) -> None:
    with _lock:
        _db().execute(
            "UPDATE accounts SET access_token=?, refresh_token=COALESCE(?, refresh_token), "
            "expires_at=?, updated_at=? WHERE service=?",
            (access_token, refresh_token, expires_at, time.time(), service),
        )


def delete_account(service: str) -> None:
    with _lock:
        _db().execute("DELETE FROM accounts WHERE service=?", (service,))


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def get_setting(key: str, default: str = "") -> str:
    with _lock:
        row = _db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock:
        if value:
            _db().execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        else:
            _db().execute("DELETE FROM settings WHERE key=?", (key,))


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #

def _job_row(row: sqlite3.Row) -> dict:
    job = dict(row)
    job["split"] = bool(job["split"])
    job["log"] = json.loads(job.get("log") or "[]")
    return job


def _encode(field: str, value):
    if field == "log":
        return json.dumps(value or [])
    if field == "split":
        return int(bool(value))
    return value


def insert_job(job: dict) -> int:
    cols = ", ".join(JOB_FIELDS)
    marks = ", ".join("?" for _ in JOB_FIELDS)
    with _lock:
        cur = _db().execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})",
                            [_encode(f, job.get(f)) for f in JOB_FIELDS])
        return int(cur.lastrowid)


def update_job(jid: int, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in JOB_FIELDS}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        _db().execute(f"UPDATE jobs SET {sets} WHERE id=?",
                      [*(_encode(k, v) for k, v in fields.items()), jid])


def delete_jobs(ids: list[int]) -> None:
    if not ids:
        return
    with _lock:
        _db().executemany("DELETE FROM jobs WHERE id=?", [(i,) for i in ids])


def load_jobs() -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM jobs ORDER BY id").fetchall()
    return [_job_row(r) for r in rows]


# --------------------------------------------------------------------------- #
# Watched playlists
# --------------------------------------------------------------------------- #

WATCH_FIELDS = ("service", "kind", "list_id", "input", "name", "format", "output", "split",
                "created", "last_checked", "next_check", "last_new", "last_error")


def _watch_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    w = dict(row)
    w["split"] = bool(w["split"])
    return w


def add_watch(**fields) -> dict:
    """Start watching a playlist (or return the existing watch for the same link)."""
    data = {k: fields.get(k) for k in WATCH_FIELDS}
    data["split"] = int(bool(data["split"]))
    with _lock:
        row = _db().execute("SELECT * FROM watches WHERE service=? AND input=?",
                            (data["service"], data["input"])).fetchone()
        if row:
            return _watch_row(row)  # type: ignore[return-value]
        cols = ", ".join(WATCH_FIELDS)
        marks = ", ".join("?" for _ in WATCH_FIELDS)
        cur = _db().execute(f"INSERT INTO watches ({cols}) VALUES ({marks})", [data[k] for k in WATCH_FIELDS])
        return get_watch(int(cur.lastrowid))  # type: ignore[return-value]


def get_watch(wid: int) -> dict | None:
    with _lock:
        return _watch_row(_db().execute("SELECT * FROM watches WHERE id=?", (wid,)).fetchone())


def list_watches() -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM watches ORDER BY name COLLATE NOCASE").fetchall()
    return [_watch_row(r) for r in rows]  # type: ignore[misc]


def update_watch(wid: int, **fields) -> None:
    fields = {k: (int(bool(v)) if k == "split" else v) for k, v in fields.items() if k in WATCH_FIELDS}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        _db().execute(f"UPDATE watches SET {sets} WHERE id=?", [*fields.values(), wid])


def delete_watch(wid: int) -> None:
    with _lock:
        _db().execute("DELETE FROM watch_songs WHERE watch_id=?", (wid,))
        _db().execute("DELETE FROM watches WHERE id=?", (wid,))


def known_watch_songs(wid: int) -> set[str]:
    with _lock:
        rows = _db().execute("SELECT song FROM watch_songs WHERE watch_id=?", (wid,)).fetchall()
    return {r["song"] for r in rows}


def save_watch_songs(wid: int, songs: list[tuple[str, str | None, str, int | None]]) -> None:
    """Insert or update (song, title, status, job_id) rows for a watch."""
    now = time.time()
    with _lock:
        _db().executemany(
            "INSERT INTO watch_songs (watch_id, song, title, status, job_id, first_seen, updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(watch_id, song) DO UPDATE SET "
            "title=COALESCE(excluded.title, title), status=excluded.status, job_id=excluded.job_id, "
            "updated=excluded.updated",
            [(wid, song, title, status, job_id, now, now) for song, title, status, job_id in songs],
        )


def set_watch_song_status(job_id: int, status: str) -> None:
    """A download finished / failed / was retried: update every watched song tied to that job."""
    with _lock:
        _db().execute("UPDATE watch_songs SET status=?, updated=? WHERE job_id=?",
                      (status, time.time(), job_id))


def watch_songs(wid: int, statuses: tuple[str, ...] | None = None) -> list[dict]:
    q = "SELECT * FROM watch_songs WHERE watch_id=?"
    args: list = [wid]
    if statuses:
        q += f" AND status IN ({', '.join('?' for _ in statuses)})"
        args += list(statuses)
    with _lock:
        return [dict(r) for r in _db().execute(q + " ORDER BY first_seen, rowid", args).fetchall()]


def watch_song_counts() -> dict[int, dict[str, int]]:
    """{watch_id: {status: count}} for every watch."""
    with _lock:
        rows = _db().execute("SELECT watch_id, status, COUNT(*) AS n FROM watch_songs "
                             "GROUP BY watch_id, status").fetchall()
    out: dict[int, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["watch_id"], {})[r["status"]] = r["n"]
    return out

import store
from conftest import make_job


def test_connect_creates_schema_and_is_idempotent(db, tmp_path):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"accounts", "jobs", "settings", "watches", "watch_songs"} <= tables
    assert db.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert store.connect(tmp_path / "other.db") is db   # already connected: same connection


# --- accounts --------------------------------------------------------------- #

def test_save_and_get_account_round_trip():
    acc = store.save_account("spotify", method="oauth", access_token="tok", user_id="u1",
                             display_name="Me", extra={"product": "premium"})
    assert acc["service"] == "spotify"
    assert acc["access_token"] == "tok"
    assert acc["extra"] == {"product": "premium"}
    assert store.get_account("spotify") == acc
    assert store.get_account("soundcloud") is None


def test_save_account_keeps_original_connected_at():
    first = store.save_account("spotify", method="oauth", access_token="a")
    second = store.save_account("spotify", method="oauth", access_token="b")
    assert second["connected_at"] == first["connected_at"]
    assert second["access_token"] == "b"


def test_update_tokens_keeps_refresh_token_when_none():
    store.save_account("spotify", method="oauth", access_token="a", refresh_token="r1", expires_at=1.0)
    store.update_tokens("spotify", "b", None, 2.0)
    acc = store.get_account("spotify")
    assert (acc["access_token"], acc["refresh_token"], acc["expires_at"]) == ("b", "r1", 2.0)
    store.update_tokens("spotify", "c", "r2", None)
    acc = store.get_account("spotify")
    assert (acc["access_token"], acc["refresh_token"], acc["expires_at"]) == ("c", "r2", None)


def test_list_and_delete_accounts():
    store.save_account("spotify", method="oauth", access_token="a")
    store.save_account("soundcloud", method="token", access_token="b")
    assert set(store.list_accounts()) == {"spotify", "soundcloud"}
    store.delete_account("spotify")
    assert set(store.list_accounts()) == {"soundcloud"}


# --- settings --------------------------------------------------------------- #

def test_settings_set_get_and_clear():
    assert store.get_setting("k", "dflt") == "dflt"
    store.set_setting("k", "v")
    assert store.get_setting("k") == "v"
    store.set_setting("k", "")
    assert store.get_setting("k", "gone") == "gone"


# --- jobs ------------------------------------------------------------------- #

def test_insert_update_load_and_delete_jobs():
    jid = store.insert_job(make_job(split=True, log=["a"]))
    other = store.insert_job(make_job(input="x"))
    store.update_job(jid, status="running", log=["a", "b"], done=3, not_a_field="ignored")
    store.update_job(jid)   # nothing to update: no error
    jobs = store.load_jobs()
    assert [j["id"] for j in jobs] == [jid, other]
    job = jobs[0]
    assert job["split"] is True
    assert job["log"] == ["a", "b"]
    assert (job["status"], job["done"]) == ("running", 3)
    store.delete_jobs([jid])
    store.delete_jobs([])
    assert [j["id"] for j in store.load_jobs()] == [other]


# --- watches ---------------------------------------------------------------- #

def _watch(**overrides):
    fields = dict(service="spotify", kind="playlist", list_id="pl1", input="https://open.spotify.com/playlist/pl1",
                  name="Gym", format="mp3", output="/music", split=True, created=1.0, next_check=1.0)
    fields.update(overrides)
    return store.add_watch(**fields)


def test_add_watch_returns_existing_for_same_link():
    w1 = _watch()
    w2 = _watch(name="Different name")
    assert w1["id"] == w2["id"]
    assert w2["name"] == "Gym"
    assert w1["split"] is True


def test_list_update_and_delete_watches():
    a = _watch(name="beta", input="b")
    b = _watch(name="Alpha", input="a")
    assert [w["name"] for w in store.list_watches()] == ["Alpha", "beta"]   # case-insensitive order
    store.update_watch(a["id"], last_new=5, split=False, bogus=1)
    updated = store.get_watch(a["id"])
    assert updated["last_new"] == 5 and updated["split"] is False
    store.save_watch_songs(b["id"], [("s1", "Song", "queued", 1)])
    store.delete_watch(b["id"])
    assert store.get_watch(b["id"]) is None
    assert store.watch_songs(b["id"]) == []


def test_watch_songs_upsert_status_and_counts():
    w = _watch()
    store.save_watch_songs(w["id"], [("s1", "One", "queued", 10), ("s2", "Two", "queued", 11)])
    assert store.known_watch_songs(w["id"]) == {"s1", "s2"}
    # Upsert keeps the old title when the new one is None.
    store.save_watch_songs(w["id"], [("s1", None, "queued", 12)])
    s1 = next(s for s in store.watch_songs(w["id"]) if s["song"] == "s1")
    assert (s1["title"], s1["job_id"]) == ("One", 12)

    store.set_watch_song_status(12, "done")
    store.set_watch_song_status(11, "failed")
    assert [s["song"] for s in store.watch_songs(w["id"], ("failed",))] == ["s2"]
    assert store.watch_song_counts() == {w["id"]: {"done": 1, "failed": 1}}


def test_old_database_gets_queue_position_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(store.SCHEMA.replace(
        "    finished  REAL,\n    position  REAL                           -- order in the queue (lowest downloads first); added in v4\n",
        "    finished  REAL\n"))
    old.execute("PRAGMA user_version=3")
    assert "position" not in {row[1] for row in old.execute("PRAGMA table_info(jobs)")}
    old.close()
    store.close()
    store.connect(path)
    jid = store.insert_job(make_job(position=2.5))
    assert store.load_jobs()[0]["id"] == jid and store.load_jobs()[0]["position"] == 2.5

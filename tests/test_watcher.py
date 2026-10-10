import time

import pytest

import accounts
import store
import watcher


class FakeQueue:
    """Stands in for api.queue_items as passed to watcher.start()."""

    def __init__(self):
        self.calls = []
        self.next_id = 100

    def __call__(self, items, titles, folder, fmt, output, split):
        self.calls.append({"items": list(items), "titles": dict(titles), "folder": folder,
                           "format": fmt, "output": output, "split": split})
        ids = {}
        for item in items:
            ids[item] = self.next_id
            self.next_id += 1
        return ids


@pytest.fixture
def queue(monkeypatch):
    fake = FakeQueue()
    monkeypatch.setattr(watcher, "_queue", fake)
    watcher._checking.clear()
    return fake


@pytest.fixture
def tracks(monkeypatch):
    """Set .value to the list library_tracks returns (or an exception to raise)."""
    class Holder:
        value: object = []
        calls: list = []

    holder = Holder()
    holder.calls = []

    def library_tracks(service, kind, list_id=""):
        holder.calls.append((service, kind, list_id))
        if isinstance(holder.value, Exception):
            raise holder.value
        return holder.value

    monkeypatch.setattr(accounts, "library_tracks", library_tracks)
    return holder


def _track(n, artist="Artist"):
    return {"name": f"Song {n}", "artist": artist, "input": f"https://open.spotify.com/track/{n}"}


def _add(**overrides):
    args = dict(service="spotify", kind="playlist", list_id="PL", link="https://open.spotify.com/playlist/PL",
                name="Gym", fmt="flac", output="/music", split=True)
    args.update(overrides)
    return watcher.add(**args)


# --------------------------------------------------------------------------- #
# add / remove
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("overrides, message", [
    ({"service": "youtube"}, "can't be watched"),
    ({"kind": "album"}, "can't be watched"),
    ({"list_id": ""}, "Missing playlist id"),
])
def test_add_validation(overrides, message):
    with pytest.raises(ValueError, match=message):
        _add(**overrides)


def test_add_schedules_first_check_now():
    w = _add(kind="liked", list_id="", name="x" * 300)
    assert w["next_check"] <= time.time()
    assert len(w["name"]) == 200
    watcher.remove(w["id"])
    assert store.get_watch(w["id"]) is None


def test_check_soon():
    w = _add()
    store.update_watch(w["id"], next_check=time.time() + 9999)
    watcher.check_soon(w["id"])
    assert store.get_watch(w["id"])["next_check"] <= time.time()


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #

def test_check_without_queue_does_nothing(monkeypatch, tracks):
    monkeypatch.setattr(watcher, "_queue", None)
    w = _add()
    assert watcher.check(w["id"])["last_checked"] is None
    assert tracks.calls == []
    assert watcher.check(99999) is None


def test_check_queues_only_new_songs(queue, tracks):
    w = _add()
    tracks.value = [_track(1), _track(2, artist=""), _track(1)]
    result = watcher.check(w["id"])

    assert tracks.calls == [("spotify", "playlist", "PL")]
    assert queue.calls == [{
        "items": [_track(1)["input"], _track(2)["input"]],
        "titles": {_track(1)["input"]: "Artist - Song 1", _track(2)["input"]: "Song 2"},
        "folder": "Gym", "format": "flac", "output": "/music", "split": True,
    }]
    assert result["last_new"] == 2 and result["last_error"] is None
    assert result["next_check"] == pytest.approx(result["last_checked"] + watcher.interval_hours() * 3600)
    songs = store.watch_songs(w["id"])
    assert [(s["status"], s["job_id"]) for s in songs] == [("queued", 100), ("queued", 101)]

    # Second check: one new song only, the earlier ones are left alone even if they failed.
    store.set_watch_song_status(100, "failed")
    tracks.value = [_track(1), _track(2), _track(3)]
    result = watcher.check(w["id"])
    assert queue.calls[-1]["items"] == [_track(3)["input"]]
    assert result["last_new"] == 1


def test_check_with_nothing_new_does_not_queue(queue, tracks):
    w = _add()
    tracks.value = []
    assert watcher.check(w["id"])["last_new"] == 0
    assert queue.calls == []


def test_check_error_is_recorded_and_retried_later(queue, tracks):
    w = _add()
    tracks.value = accounts.AuthError("Your Spotify login has expired. Please reconnect.")
    result = watcher.check(w["id"])
    assert result["last_error"] == "Your Spotify login has expired. Please reconnect."
    assert result["next_check"] == pytest.approx(result["last_checked"] + watcher.RETRY_AFTER_ERROR)
    assert queue.calls == []

    tracks.value = RuntimeError()
    assert watcher.check(w["id"])["last_error"] == "RuntimeError"


# --------------------------------------------------------------------------- #
# retry / job status
# --------------------------------------------------------------------------- #

def test_retry_failed_requeues_failed_and_cancelled(queue):
    w = _add()
    store.save_watch_songs(w["id"], [("s1", "One", "failed", 1), ("s2", None, "cancelled", 2),
                                     ("s3", "Three", "done", 3)])
    assert watcher.retry_failed(w["id"]) == 2
    assert queue.calls[0]["items"] == ["s1", "s2"]
    assert queue.calls[0]["titles"] == {"s1": "One", "s2": "s2"}
    assert {s["song"]: (s["status"], s["job_id"]) for s in store.watch_songs(w["id"])} == {
        "s1": ("queued", 100), "s2": ("queued", 101), "s3": ("done", 3)}
    assert watcher.retry_failed(w["id"]) == 0          # nothing failed any more
    assert watcher.retry_failed(99999) == 0


def test_job_finished_updates_song_status():
    w = _add()
    store.save_watch_songs(w["id"], [("s1", "One", "queued", 7)])
    watcher.job_finished(7, "done")
    assert store.watch_songs(w["id"])[0]["status"] == "done"
    watcher.job_finished(7, "running")                 # not a song status: ignored
    assert store.watch_songs(w["id"])[0]["status"] == "done"


# --------------------------------------------------------------------------- #
# interval / summary
# --------------------------------------------------------------------------- #

def test_interval_default_and_clamping():
    assert watcher.interval_hours() == watcher.DEFAULT_INTERVAL_HOURS
    store.set_setting("watch_interval_hours", "nonsense")
    assert watcher.interval_hours() == watcher.DEFAULT_INTERVAL_HOURS
    watcher.set_interval_hours(0.1)
    assert watcher.interval_hours() == 1
    watcher.set_interval_hours(10_000)
    assert watcher.interval_hours() == 168


def test_set_interval_reschedules_healthy_watches():
    ok = _add(link="a")
    broken = _add(link="b")
    never = _add(link="c")
    store.update_watch(ok["id"], last_checked=1000.0, next_check=5.0)
    store.update_watch(broken["id"], last_checked=1000.0, next_check=5.0, last_error="offline")
    before = store.get_watch(never["id"])["next_check"]
    watcher.set_interval_hours(2)
    assert store.get_watch(ok["id"])["next_check"] == 1000.0 + 2 * 3600
    assert store.get_watch(broken["id"])["next_check"] == 5.0
    assert store.get_watch(never["id"])["next_check"] == before


def test_summary():
    w = _add()
    store.save_watch_songs(w["id"], [("s1", "One", "done", 1), ("s2", "Two", "failed", 2),
                                     ("s3", "Three", "queued", 3)])
    data = watcher.summary()
    assert data["intervalHours"] == watcher.DEFAULT_INTERVAL_HOURS
    assert data["choices"] == list(watcher.INTERVAL_CHOICES)
    (entry,) = data["watches"]
    assert (entry["songs"], entry["downloaded"], entry["pending"]) == (3, 1, 1)
    assert entry["failed"] == [{"song": "s2", "title": "Two", "status": "failed"}]
    assert entry["checking"] is False

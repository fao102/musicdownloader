"""
watcher.py - watch playlists and queue their new songs automatically.

Every watched playlist is re-checked on a schedule (every 12 hours by default). Each check
lists the playlist's songs through your connected account and compares them with every song
this watch has seen before (store.watch_songs):

  * songs never seen before are queued for download (into a folder named after the playlist);
    on the first check that means every song you don't have yet
  * songs seen before are left alone whatever happened to them, so a song whose download
    failed is NOT retried on every check. It stays listed as failed until you press
    "Retry failed" (or Retry on the download itself).

Songs you already have on disk are skipped by the downloaders themselves, so watching a
playlist you downloaded earlier doesn't download it twice.
"""

from __future__ import annotations

import threading
import time

import accounts
import store

DEFAULT_INTERVAL_HOURS = 12
INTERVAL_CHOICES = (1, 3, 6, 12, 24, 48, 168)
RETRY_AFTER_ERROR = 3600     # seconds; e.g. a login that needs renewing or no internet
TICK = 60                    # how often the scheduler looks for due checks

# Set by start(): queue(items, titles, folder, fmt, output, split) -> {item: job_id}
_queue = None
_check_lock = threading.Lock()
_wake = threading.Event()
_checking: set[int] = set()


def start(queue) -> None:
    """Begin checking in the background. `queue` adds downloads and returns their job ids."""
    global _queue
    _queue = queue
    threading.Thread(target=_loop, daemon=True, name="playlist-watcher").start()


def _loop() -> None:
    while True:
        now = time.time()
        for w in store.list_watches():
            if (w["next_check"] or 0) <= now:
                check(w["id"])
        _wake.wait(TICK)
        _wake.clear()


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def interval_hours() -> float:
    try:
        hours = float(store.get_setting("watch_interval_hours") or DEFAULT_INTERVAL_HOURS)
    except ValueError:
        hours = DEFAULT_INTERVAL_HOURS
    return min(max(hours, 1), 168)


def set_interval_hours(hours: float) -> None:
    hours = min(max(float(hours), 1), 168)
    store.set_setting("watch_interval_hours", str(hours))
    for w in store.list_watches():           # reschedule from each playlist's last check
        if w["last_checked"] and not w["last_error"]:
            store.update_watch(w["id"], next_check=w["last_checked"] + hours * 3600)
    _wake.set()


# --------------------------------------------------------------------------- #
# Watches
# --------------------------------------------------------------------------- #

def add(service: str, kind: str, list_id: str, link: str, name: str,
        fmt: str, output: str, split: bool) -> dict:
    if service not in accounts.SERVICES or kind not in {"playlist", "liked", "uploads"}:
        raise ValueError("That can't be watched.")
    if kind == "playlist" and not list_id:
        raise ValueError("Missing playlist id.")
    w = store.add_watch(service=service, kind=kind, list_id=list_id, input=link, name=name[:200],
                        format=fmt, output=output, split=split, created=time.time(),
                        next_check=time.time())   # first check right away
    _wake.set()
    return w


def remove(wid: int) -> None:
    store.delete_watch(wid)


def check_soon(wid: int) -> None:
    store.update_watch(wid, next_check=time.time())
    _wake.set()


def check(wid: int) -> dict | None:
    """Check one playlist now and queue its new songs. Returns the updated watch."""
    with _check_lock:
        w = store.get_watch(wid)
        if not w or _queue is None:
            return w
        _checking.add(wid)
        try:
            return _check(w)
        finally:
            _checking.discard(wid)


def _check(w: dict) -> dict | None:
    now = time.time()
    try:
        tracks = accounts.library_tracks(w["service"], w["kind"], w["list_id"] or "")
    except Exception as exc:  # noqa: BLE001 - login needs renewing, offline, playlist deleted...
        store.update_watch(w["id"], last_checked=now, next_check=now + RETRY_AFTER_ERROR,
                           last_error=str(exc) or exc.__class__.__name__)
        return store.get_watch(w["id"])

    known = store.known_watch_songs(w["id"])
    new: dict[str, str] = {}
    for t in tracks:
        if t["input"] not in known and t["input"] not in new:
            new[t["input"]] = f"{t['artist']} - {t['name']}" if t.get("artist") else t["name"]
    if new:
        job_ids = _queue(list(new), new, w["name"], w["format"], w["output"], w["split"])  # type: ignore[misc]
        store.save_watch_songs(w["id"], [(song, title, "queued", job_ids.get(song)) for song, title in new.items()])
    store.update_watch(w["id"], last_checked=now, next_check=now + interval_hours() * 3600,
                       last_new=len(new), last_error=None)
    return store.get_watch(w["id"])


def retry_failed(wid: int) -> int:
    """Queue this watch's failed / cancelled songs again. Returns how many."""
    w = store.get_watch(wid)
    if not w or _queue is None:
        return 0
    songs = store.watch_songs(wid, ("failed", "cancelled"))
    if not songs:
        return 0
    titles = {s["song"]: s["title"] or s["song"] for s in songs}
    job_ids = _queue(list(titles), titles, w["name"], w["format"], w["output"], w["split"])
    store.save_watch_songs(wid, [(s["song"], None, "queued", job_ids.get(s["song"])) for s in songs])
    return len(songs)


def job_finished(job_id: int, status: str) -> None:
    """Called by the download worker: remember how each watched song's download ended."""
    if status in {"queued", "done", "failed", "cancelled"}:
        store.set_watch_song_status(job_id, status)


# --------------------------------------------------------------------------- #
# For the UI
# --------------------------------------------------------------------------- #

def summary() -> dict:
    counts = store.watch_song_counts()
    watches = []
    for w in store.list_watches():
        c = counts.get(w["id"], {})
        failed = store.watch_songs(w["id"], ("failed", "cancelled")) if c.get("failed") or c.get("cancelled") else []
        watches.append({
            **w,
            "checking": w["id"] in _checking,
            "songs": sum(c.values()),
            "downloaded": c.get("done", 0),
            "pending": c.get("queued", 0),
            "failed": [{"song": s["song"], "title": s["title"], "status": s["status"]} for s in failed],
        })
    return {"intervalHours": interval_hours(), "choices": list(INTERVAL_CHOICES), "watches": watches}

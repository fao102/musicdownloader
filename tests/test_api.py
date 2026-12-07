import queue as queue_mod
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import accounts
import api
import autostart
import browser_login
import musicdl
import store
import watcher
from conftest import make_job

BASE = "http://127.0.0.1:8765"


class SyncThread:
    """Runs a thread's target immediately, so background work finishes inside the test."""

    def __init__(self, target, daemon=None, name=None):
        self.target = target

    def start(self):
        self.target()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "HOST", "127.0.0.1")
    monkeypatch.setattr(api, "PORT", 8765)
    monkeypatch.setattr(api, "DEFAULT_OUT", str(tmp_path / "music"))
    monkeypatch.setattr(api, "work", queue_mod.Queue())
    # Only api's own reference: replacing threading.Thread globally would break the test client.
    monkeypatch.setattr(api, "threading", SimpleNamespace(Thread=SyncThread))
    monkeypatch.setattr(accounts, "spotify_link_name", lambda link: None)
    monkeypatch.setattr(watcher, "_queue", None)
    api.jobs.clear()
    # No lifespan (no `with`): the download worker and watcher threads never start.
    yield TestClient(api.app, base_url=BASE)
    api.jobs.clear()


def post(client, path, body=None):
    return client.post(path, json=body if body is not None else {})


def queued_ids():
    ids = []
    while not api.work.empty():
        ids.append(api.work.get_nowait())
    return ids


# --------------------------------------------------------------------------- #
# security middleware
# --------------------------------------------------------------------------- #

def test_rejects_unknown_host(client):
    assert client.get("/api/state", headers={"host": "evil.example:8765"}).status_code == 403


def test_allows_localhost_variants(client, monkeypatch):
    monkeypatch.setattr(musicdl, "find_ffmpeg", lambda: None)
    for host in ("127.0.0.1:8765", "localhost:8765"):
        assert client.get("/api/state", headers={"host": host}).status_code == 200


def test_wildcard_host_allows_any_host_header(monkeypatch):
    monkeypatch.setattr(api, "HOST", "0.0.0.0")
    assert api.allowed_hosts() == set()


def test_post_requires_json(client):
    resp = client.post("/api/clear", content="x", headers={"content-type": "text/plain"})
    assert resp.status_code == 415
    assert resp.json() == {"error": "Expected JSON."}
    resp = client.post("/api/clear", content="{}", headers={"content-type": "application/json; charset=utf-8"})
    assert resp.status_code == 200


# --------------------------------------------------------------------------- #
# queue
# --------------------------------------------------------------------------- #

def test_add_jobs_and_state(client, monkeypatch):
    monkeypatch.setattr(musicdl, "find_ffmpeg", lambda: "/bin/ffmpeg")
    resp = post(client, "/api/jobs", {"items": [" https://open.spotify.com/track/A ", "", "artist - song",
                                                "https://open.spotify.com/track/A"],
                                      "format": "wav", "titles": {"artist - song": "Nice title"}})
    added = resp.json()["added"]
    assert len(added) == 2
    assert queued_ids() == added

    state = client.get("/api/state").json()
    assert state["ffmpeg"] is True
    assert state["defaultOutput"] == api.DEFAULT_OUT
    newest, oldest = state["jobs"]                      # newest first
    assert oldest["source"] == "spotify" and newest["source"] == "search"
    assert newest["title"] == "Nice title"
    assert oldest["format"] == "wav" and oldest["status"] == "queued"
    assert [j["id"] for j in store.load_jobs()] == sorted(added)


def test_add_jobs_ignores_bad_input(client):
    assert post(client, "/api/jobs", {"items": "not a list"}).json() == {"added": []}
    post(client, "/api/jobs", {"items": ["x"], "format": "exe", "titles": "nope"})
    (job,) = api.jobs.values()
    assert job["format"] == "mp3" and job["title"] is None


def test_queue_items_does_not_duplicate_active_jobs(client):
    ids, added = api.queue_items(["a"])
    ids2, added2 = api.queue_items(["a", "b"])
    assert ids2["a"] == ids["a"] and added2 == [ids2["b"]]
    api.jobs[ids["a"]]["status"] = "done"
    _, added3 = api.queue_items(["a"])
    assert len(added3) == 1                             # finished jobs can be queued again


def test_queue_items_folder_naming(client, tmp_path):
    out = str(tmp_path)
    ids, _ = api.queue_items(["soundcloud.com/a/b"], folder='My: "Mix"?. ', output=out, split=True)
    job = api.jobs[ids["soundcloud.com/a/b"]]
    assert job["output"] == str(Path(out, "SoundCloud", "My Mix"))
    assert job["split"] is False                        # the subfolder already did the split

    ids, _ = api.queue_items(["spotify:track:T"], folder="Gym", output=out, split=False)
    assert api.jobs[ids["spotify:track:T"]]["output"] == str(Path(out, "Gym"))


def test_name_jobs_titles_spotify_links(client, monkeypatch):
    monkeypatch.setattr(accounts, "spotify_link_name", lambda link: "Playlist Name" if "playlist" in link else None)
    ids, _ = api.queue_items(["https://open.spotify.com/playlist/P", "https://open.spotify.com/track/T",
                              "soundcloud.com/a/b"])
    titles = {item: api.jobs[jid]["title"] for item, jid in ids.items()}
    assert titles == {"https://open.spotify.com/playlist/P": "Playlist Name",
                      "https://open.spotify.com/track/T": None, "soundcloud.com/a/b": None}
    stored = {j["id"]: j["title"] for j in store.load_jobs()}
    assert stored[ids["https://open.spotify.com/playlist/P"]] == "Playlist Name"


def test_cancel_removes_only_queued_jobs(client, monkeypatch):
    finished = []
    monkeypatch.setattr(watcher, "job_finished", lambda jid, status: finished.append((jid, status)))
    _, (jid,) = api.queue_items(["a"])
    _, (running,) = api.queue_items(["b"])
    api.jobs[running]["status"] = "running"

    assert post(client, "/api/cancel", {"id": running}).json() == {"ok": True, "removed": False}
    assert post(client, "/api/cancel", {"id": "junk"}).json()["removed"] is False
    assert post(client, "/api/cancel", {"id": jid}).json() == {"ok": True, "removed": True}
    assert jid not in api.jobs
    assert jid not in {j["id"] for j in store.load_jobs()}
    assert finished == [(jid, "cancelled")]


def test_retry_failed_job(client, monkeypatch):
    finished = []
    monkeypatch.setattr(watcher, "job_finished", lambda jid, status: finished.append((jid, status)))
    _, (jid,) = api.queue_items(["a"])
    queued_ids()
    api.set_job(api.jobs[jid], status="failed", done=3, log=["boom"], finished=1.0)

    post(client, "/api/retry", {"id": jid})
    job = api.jobs[jid]
    assert (job["status"], job["done"], job["log"], job["finished"]) == ("queued", 0, [], None)
    assert queued_ids() == [jid]
    assert finished == [(jid, "queued")]

    post(client, "/api/retry", {"id": jid})            # already queued: nothing happens
    assert queued_ids() == []


def test_clear_finished(client):
    ids, _ = api.queue_items(["a", "b", "c", "d"])
    for item, status in zip("abc", ("done", "failed", "cancelled")):
        api.jobs[ids[item]]["status"] = status
    post(client, "/api/clear")
    assert list(api.jobs) == [ids["d"]]
    assert [j["id"] for j in store.load_jobs()] == [ids["d"]]


def test_load_jobs_resumes_running_and_drops_cancelled(client):
    running = store.insert_job(make_job(status="running", log=["x"], title="t"))
    cancelled = store.insert_job(make_job(status="cancelled", title="t"))
    done = store.insert_job(make_job(status="done", title="t"))
    api.load_jobs()
    assert set(api.jobs) == {running, done}
    assert api.jobs[running]["status"] == "queued"
    assert api.jobs[running]["log"][-1] == "(app restarted - resuming this download)"
    assert queued_ids() == [running]
    assert cancelled not in {j["id"] for j in store.load_jobs()}


def queue_order():
    return [job["id"] for job in sorted((j for j in api.jobs.values() if j["status"] == "queued"),
                                        key=lambda j: (j["position"], j["id"]))]


def test_add_to_top_of_queue(client):
    _, (a, b) = api.queue_items(["a", "b"])
    resp = post(client, "/api/jobs", {"items": ["c", "d"], "top": True})
    c, d = resp.json()["added"]
    assert queue_order() == [c, d, a, b]
    assert api.next_queued()["id"] == c


def test_reorder_queue(client):
    _, ids = api.queue_items(["a", "b", "c", "d"])
    a, b, c, d = ids
    api.jobs[a]["status"] = "running"                  # not queued: ignored
    assert post(client, "/api/reorder", {"ids": [d, a, b, 9999]}).json() == {"ok": True}
    assert queue_order() == [d, c, b]                  # c wasn't listed, keeps its slot
    saved = {j["id"]: j["position"] for j in store.load_jobs()}
    assert saved[d] < saved[c] < saved[b]
    assert post(client, "/api/reorder", {"ids": "nope"}).status_code == 400
    assert post(client, "/api/reorder", {"ids": ["x"]}).status_code == 400


def test_retry_goes_to_back_of_queue(client):
    _, (a, b) = api.queue_items(["a", "b"])
    api.set_job(api.jobs[a], status="failed")
    post(client, "/api/retry", {"id": a})
    assert queue_order() == [b, a]


def test_worker_follows_queue_order(worker_env, client, monkeypatch):
    monkeypatch.setattr(musicdl, "download_spotify", lambda *args, **kwargs: True)
    _, (a, b) = api.queue_items(["a", "b"])
    post(client, "/api/reorder", {"ids": [b, a]})
    run_worker(monkeypatch, a, b)                      # wake-ups in add order; runs in queue order
    assert worker_env == [(b, "done"), (a, "done")]


def test_load_jobs_gives_old_jobs_a_position(client):
    jid = store.insert_job(make_job(title="t"))
    api.load_jobs()
    assert api.jobs[jid]["position"] == float(jid)


# --------------------------------------------------------------------------- #
# worker
# --------------------------------------------------------------------------- #

class StopWorker(Exception):
    pass


class OneShotQueue:
    def __init__(self, *ids):
        self.ids = list(ids)

    def get(self):
        if not self.ids:
            raise StopWorker
        return self.ids.pop(0)


def run_worker(monkeypatch, *ids):
    monkeypatch.setattr(api, "work", OneShotQueue(*ids))
    with pytest.raises(StopWorker):
        api.worker()


@pytest.fixture
def worker_env(client, monkeypatch):
    finished = []
    monkeypatch.setattr(watcher, "job_finished", lambda jid, status: finished.append((jid, status)))
    monkeypatch.setattr(accounts, "tokens_for_downloads", lambda log=None: {"spotify": "S", "soundcloud": None})
    monkeypatch.setattr(api, "tools", {"spotdl": ["spotdl"], "scdl": ["scdl"]})
    return finished


def test_worker_runs_spotify_job_and_parses_progress(worker_env, monkeypatch):
    seen = {}

    def download_spotify(job, cmd, out, fmt, bitrate, threads, log, split, auth_token):
        seen.update(cmd=cmd, fmt=fmt, token=auth_token, kind=job.kind)
        log("Found 2 songs in Gym Bangers (Playlist)")
        log('Downloaded "A - B": https://...')
        log("Skipping C - D (file already exists)")
        return True

    monkeypatch.setattr(musicdl, "download_spotify", download_spotify)
    _, (jid,) = api.queue_items(["https://open.spotify.com/playlist/P"], fmt="flac")
    run_worker(monkeypatch, jid)

    job = api.jobs[jid]
    assert seen == {"cmd": ["spotdl"], "fmt": "flac", "token": "S", "kind": "collection"}
    assert (job["status"], job["done"], job["total"], job["title"]) == ("done", 2, 2, "Gym Bangers")
    assert job["started"] and job["finished"]
    assert worker_env == [(jid, "done")]
    assert store.load_jobs()[0]["status"] == "done"


def test_worker_soundcloud_failure_and_token_rejection(worker_env, monkeypatch):
    marked = []
    monkeypatch.setattr(accounts, "mark_needs_login", marked.append)

    def download_soundcloud(job, cmd, out, fmt, log, split, auth_token, on_token_rejected):
        on_token_rejected()
        return False

    monkeypatch.setattr(musicdl, "download_soundcloud", download_soundcloud)
    _, (jid,) = api.queue_items(["soundcloud.com/a/b"])
    run_worker(monkeypatch, jid)
    assert api.jobs[jid]["status"] == "failed"
    assert marked == ["soundcloud"]
    assert worker_env == [(jid, "failed")]


def test_worker_missing_tool_and_exceptions(worker_env, monkeypatch):
    monkeypatch.setattr(api, "tools", {"spotdl": None, "scdl": ["scdl"]})
    monkeypatch.setattr(musicdl, "find_cmd", lambda name: None)
    _, (no_tool,) = api.queue_items(["artist - song"])

    def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(musicdl, "download_soundcloud", boom)
    _, (crashes,) = api.queue_items(["soundcloud.com/a/b"])
    run_worker(monkeypatch, no_tool, crashes)

    assert api.jobs[no_tool]["status"] == "failed"
    assert "spotdl is not installed" in api.jobs[no_tool]["log"][-1]
    assert api.jobs[crashes]["status"] == "failed"
    assert api.jobs[crashes]["log"][-1] == "! kaboom"


def test_worker_skips_jobs_no_longer_queued(worker_env, monkeypatch):
    _, (jid,) = api.queue_items(["a"])
    api.jobs[jid]["status"] = "done"
    run_worker(monkeypatch, jid, 99999)
    assert worker_env == []


def test_worker_keeps_only_last_log_lines(worker_env, monkeypatch):
    monkeypatch.setattr(api, "LOG_LIMIT", 5)

    def download_spotify(job, cmd, out, fmt, bitrate, threads, log, split, auth_token):
        for i in range(20):
            log(f"line {i}")
        return True

    monkeypatch.setattr(musicdl, "download_spotify", download_spotify)
    _, (jid,) = api.queue_items(["a"])
    run_worker(monkeypatch, jid)
    assert api.jobs[jid]["log"] == [f"line {i}" for i in range(15, 20)]


# --------------------------------------------------------------------------- #
# folders
# --------------------------------------------------------------------------- #

def test_browse_lists_visible_directories(client, tmp_path):
    for name in ("b", "A", ".hidden", "$RECYCLE"):
        (tmp_path / name).mkdir()
    (tmp_path / "file.txt").write_text("", encoding="utf-8")
    data = client.get("/api/browse", params={"path": str(tmp_path)}).json()
    assert data["dirs"] == ["A", "b"]
    assert data["path"] == str(tmp_path.resolve())
    assert data["parent"] == str(tmp_path.resolve().parent)


def test_browse_walks_up_to_existing_folder(client, tmp_path):
    data = client.get("/api/browse", params={"path": str(tmp_path / "missing" / "deeper")}).json()
    assert data["path"] == str(tmp_path.resolve())


def test_mkdir(client, tmp_path):
    resp = post(client, "/api/mkdir", {"path": str(tmp_path), "name": "New"})
    assert resp.json() == {"ok": True, "path": str((tmp_path / "New").resolve())}
    assert (tmp_path / "New").is_dir()


@pytest.mark.parametrize("name", ["", "  ", "..", ".", "a/b", "a:b", 'x"y'])
def test_mkdir_rejects_bad_names(client, tmp_path, name):
    resp = post(client, "/api/mkdir", {"path": str(tmp_path), "name": name})
    assert resp.status_code == 400
    assert resp.json() == {"error": "That folder name isn't allowed."}


def test_open_output(client, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(api, "open_folder", opened.append)
    assert post(client, "/api/open", {"output": str(tmp_path)}).json() == {"ok": True}
    assert opened == [str(tmp_path)]

    def fail(path):
        raise OSError("no file manager")

    monkeypatch.setattr(api, "open_folder", fail)
    resp = post(client, "/api/open", {})
    assert resp.status_code == 500 and resp.json() == {"error": "no file manager"}


# --------------------------------------------------------------------------- #
# accounts / library
# --------------------------------------------------------------------------- #

def test_accounts_endpoint(client):
    data = client.get("/api/accounts").json()
    assert [a["service"] for a in data["accounts"]] == ["spotify", "soundcloud"]


def test_library_endpoints_validate_and_map_auth_errors(client, monkeypatch):
    assert client.get("/api/library", params={"service": "youtube"}).status_code == 400
    assert client.get("/api/library/tracks", params={"service": "spotify", "kind": "album"}).status_code == 400

    resp = client.get("/api/library", params={"service": "spotify"})
    assert resp.status_code == 400
    assert resp.json() == {"error": "Connect your Spotify account first."}

    monkeypatch.setattr(accounts, "library_tracks", lambda s, k, i: [{"name": "x"}])
    resp = client.get("/api/library/tracks", params={"service": "spotify", "kind": "playlist", "id": "P"})
    assert resp.json() == {"tracks": [{"name": "x"}]}


def test_setup_and_token_endpoints(client, monkeypatch):
    resp = post(client, "/api/accounts/setup", {"service": "spotify", "clientId": "cid"})
    assert resp.json()["ok"] is True
    assert resp.json()["accounts"][0]["loginConfigured"] is True
    assert post(client, "/api/accounts/setup", {"service": "spotify", "clientId": ""}).status_code == 400

    monkeypatch.setattr(accounts, "connect_with_token",
                        lambda service, token: {"display_name": "dj"})
    assert post(client, "/api/accounts/token", {"service": "soundcloud", "token": "t"}).json()["displayName"] == "dj"


def test_disconnect_soundcloud_forgets_browser_profile(client, monkeypatch):
    forgot = []
    monkeypatch.setattr(browser_login, "forget_profile", lambda: forgot.append(1))
    store.save_account("soundcloud", method="browser", access_token="t")
    data = post(client, "/api/accounts/disconnect", {"service": "soundcloud"}).json()
    assert data["ok"] is True and data["accounts"][1]["connected"] is False
    assert forgot == [1]
    post(client, "/api/accounts/disconnect", {"service": "nope"})
    assert forgot == [1]


def test_browser_login_endpoints(client, monkeypatch):
    calls = []
    monkeypatch.setattr(browser_login, "start", lambda: calls.append("start") or {"state": "running"})
    monkeypatch.setattr(browser_login, "cancel", lambda: calls.append("cancel"))
    monkeypatch.setattr(browser_login, "status", lambda: {"state": "idle"})
    assert post(client, "/api/accounts/browser-login").json() == {"state": "running"}
    assert post(client, "/api/accounts/browser-login", {"cancel": True}).json() == {"state": "idle"}
    assert client.get("/api/accounts/browser-login").json() == {"state": "idle"}
    assert calls == ["start", "cancel"]


# --------------------------------------------------------------------------- #
# OAuth redirects
# --------------------------------------------------------------------------- #

def test_auth_unknown_service_or_step(client):
    assert client.get("/auth/youtube/login", follow_redirects=False).status_code == 404
    assert client.get("/auth/spotify/other", follow_redirects=False).status_code == 404


def test_auth_login_redirects_and_remembers_dev_frontend(client, monkeypatch):
    monkeypatch.setattr(accounts, "login_url", lambda service: "https://accounts.example/authorize?x=1")
    resp = client.get("/auth/spotify/login", follow_redirects=False,
                      headers={"x-musicdl-frontend-url": "http://localhost:5173"})
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://accounts.example/authorize?x=1"
    assert "musicdl_frontend=" in resp.headers["set-cookie"]


def test_auth_callback_success_and_error(client, monkeypatch):
    monkeypatch.delenv("MUSICDL_FRONTEND_URL", raising=False)
    monkeypatch.setattr(api, "frontend_dist", Path("/nonexistent-dist"))   # unbuilt: dev server
    monkeypatch.setattr(accounts, "complete_login", lambda service, params: {"display_name": "Me Me"})
    resp = client.get("/auth/spotify/callback?code=c&state=s", follow_redirects=False)
    assert resp.headers["location"] == "http://127.0.0.1:5173/?connected=spotify&as=Me%20Me"

    def fail(service, params):
        raise accounts.AuthError("Login was cancelled.")

    monkeypatch.setattr(accounts, "complete_login", fail)
    monkeypatch.setenv("MUSICDL_FRONTEND_URL", "http://localhost:5173/")
    resp = client.get("/auth/soundcloud/callback?error=access_denied", follow_redirects=False)
    assert resp.headers["location"] == ("http://localhost:5173/?auth_error=Login%20was%20cancelled."
                                        "&service=soundcloud")


def test_auth_callback_returns_to_built_app(client, monkeypatch, tmp_path):
    monkeypatch.delenv("MUSICDL_FRONTEND_URL", raising=False)
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(api, "frontend_dist", tmp_path)
    monkeypatch.setattr(accounts, "complete_login", lambda service, params: {"display_name": None})
    resp = client.get("/auth/spotify/callback", follow_redirects=False)
    assert resp.headers["location"] == "/?connected=spotify&as="


# --------------------------------------------------------------------------- #
# watches / autostart
# --------------------------------------------------------------------------- #

@pytest.fixture
def no_autostart(monkeypatch):
    monkeypatch.setattr(autostart, "status", lambda: {"enabled": False})


def test_watch_endpoints(client, no_autostart, monkeypatch):
    body = {"service": "spotify", "kind": "playlist", "listId": "P", "input": "https://open.spotify.com/playlist/P",
            "name": "Gym", "format": "exe", "split": True}
    data = post(client, "/api/watches", body).json()
    (w,) = data["watches"]
    assert data["autostart"] == {"enabled": False}
    assert (w["name"], w["format"], w["output"], w["split"]) == ("Gym", "mp3", api.DEFAULT_OUT, True)

    assert post(client, "/api/watches", {**body, "kind": "nope"}).status_code == 400

    checked, retried = [], []
    monkeypatch.setattr(watcher, "check_soon", checked.append)
    monkeypatch.setattr(watcher, "retry_failed", retried.append)
    post(client, "/api/watches/check", {"id": str(w["id"])})
    post(client, "/api/watches/retry", {"id": "garbage"})
    assert checked == [w["id"]] and retried == [0]

    assert post(client, "/api/watches/interval", {"hours": 6}).json()["intervalHours"] == 6
    assert post(client, "/api/watches/interval", {"hours": "soon"}).status_code == 400

    assert post(client, "/api/watches/remove", {"id": w["id"]}).json()["watches"] == []
    assert client.get("/api/watches").json()["watches"] == []


def test_autostart_endpoint(client, monkeypatch):
    calls = []
    monkeypatch.setattr(autostart, "enable", lambda: calls.append("on"))
    monkeypatch.setattr(autostart, "disable", lambda: calls.append("off"))
    monkeypatch.setattr(autostart, "status", lambda: {"enabled": bool(calls) and calls[-1] == "on"})
    assert post(client, "/api/autostart", {"enabled": True}).json()["autostart"] == {"enabled": True}
    assert post(client, "/api/autostart", {"enabled": False}).json()["autostart"] == {"enabled": False}

    def fail():
        raise OSError("read-only")

    monkeypatch.setattr(autostart, "enable", fail)
    resp = post(client, "/api/autostart", {"enabled": True})
    assert resp.status_code == 500 and "read-only" in resp.json()["error"]


# --------------------------------------------------------------------------- #
# frontend
# --------------------------------------------------------------------------- #

def test_frontend_not_built(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "frontend_dist", tmp_path / "dist")
    resp = client.get("/")
    assert resp.status_code == 503 and "not built" in resp.json()["error"]


def test_frontend_serves_files_and_spa_fallback(client, monkeypatch, tmp_path):
    (tmp_path / "index.html").write_text("INDEX", encoding="utf-8")
    (tmp_path / "logo.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path.parent / "secret.txt").write_text("SECRET", encoding="utf-8")
    monkeypatch.setattr(api, "frontend_dist", tmp_path)
    assert client.get("/").text == "INDEX"
    assert client.get("/logo.svg").text == "<svg/>"
    assert client.get("/some/route").text == "INDEX"
    assert client.get("/..%2Fsecret.txt").text == "INDEX"     # no escaping the dist folder
    assert client.get("/api/missing").status_code == 404

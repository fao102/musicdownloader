"""FastAPI backend for the local music downloader web app."""
from __future__ import annotations

import os
import platform
import queue
import re
import shutil
import string
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

import accounts
import autostart
import browser_login
import config
import musicdl
import store
import watcher

HOST, PORT = config.HOST, config.PORT
DEFAULT_OUT = config.DEFAULT_OUT
LOG_LIMIT = 500
LOG_SAVE_EVERY = 3.0
DONE_RE = re.compile(r'^(Downloaded "|Skipping |.*already (downloaded|exists))', re.I)
TOTAL_RE = re.compile(r"Found (\d+) songs? in", re.I)
# spotDL: "Found 50 songs in Gym Bangers (Playlist)" -> the list's name, if the job has no title yet
LIST_NAME_RE = re.compile(r"Found \d+ songs? in (.+?) \((?:Playlist|Album|Artist|Saved)\)\s*$", re.I)
BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
FORMATS = {"mp3", "flac", "m4a", "opus", "ogg", "wav"}
SERVICES = set(accounts.SERVICES)
jobs: dict[int, dict[str, Any]] = {}
jobs_lock = threading.Lock()
work: queue.Queue[int] = queue.Queue()
tools: dict[str, list[str] | None] = {}
_worker_started = False


def get_tool(name: str):
    if name not in tools or tools[name] is None:
        tools[name] = musicdl.find_cmd(name)
    return tools[name]


def set_job(job: dict, **fields) -> None:
    job.update(fields)
    store.update_job(job["id"], **fields)


def queue_items(items: list[str], titles: dict | None = None, folder: str = "", fmt: str = "mp3",
                output: str | None = None, split: bool = False) -> tuple[dict[str, int], list[int]]:
    """Add downloads to the queue. Returns ({item: job id}, ids of newly added jobs). Items already
    queued or downloading aren't added twice; they map to their existing job.
    Used by POST /api/jobs and by the playlist watcher."""
    titles = titles or {}
    fmt = fmt if fmt in FORMATS else "mp3"
    output = output or DEFAULT_OUT
    # Songs picked from a playlist go into a folder named after it, like a whole playlist does.
    folder = BAD_NAME.sub("", str(folder or "")).strip(" .")[:120]
    if folder:
        source = musicdl.classify(items[0]).source if items else ""
        subfolder = ("SoundCloud" if source == "soundcloud" else "Spotify") if split else ""
        output = str(Path(output, subfolder, folder)) if subfolder else str(Path(output, folder))
        split = False
    ids: dict[str, int] = {}
    added: list[int] = []
    with jobs_lock:
        active = {job["input"]: job["id"] for job in jobs.values() if job["status"] in {"queued", "running"}}
        for item in dict.fromkeys(items):
            if item in active:
                ids[item] = active[item]
                continue
            classified = musicdl.classify(item)
            title = titles.get(item)
            job = {"input": item, "title": str(title)[:200] if title else None,
                   "source": classified.source, "kind": classified.kind, "format": fmt,
                   "output": str(output), "split": split, "status": "queued", "done": 0,
                   "total": None, "log": [], "added": time.time(), "started": None, "finished": None}
            job["id"] = store.insert_job(job)
            jobs[job["id"]] = job
            ids[item] = job["id"]
            added.append(job["id"])
    for jid in added:
        work.put(jid)
    name_jobs(added)
    return ids, added


def name_jobs(ids: list[int]) -> None:
    """Give pasted / dropped Spotify links a readable title (the playlist / album / song name)
    instead of showing the raw link. Runs in the background so queueing stays instant."""
    todo = []
    with jobs_lock:
        for jid in ids:
            job = jobs.get(jid)
            if job and not job.get("title") and job["source"] == "spotify":
                todo.append((jid, job["input"]))
    if not todo:
        return

    def run() -> None:
        names: dict[str, str | None] = {}
        for jid, link in todo:
            if link not in names:
                names[link] = accounts.spotify_link_name(link)
            name = names[link]
            if not name:
                continue
            with jobs_lock:
                job = jobs.get(jid)
                if job and not job.get("title"):
                    set_job(job, title=name[:200])

    threading.Thread(target=run, daemon=True, name="name-jobs").start()


def load_jobs() -> None:
    with jobs_lock:
        saved = store.load_jobs()
        # Cancelled items are no longer kept in the queue; clear any left from older versions.
        store.delete_jobs([job["id"] for job in saved if job["status"] == "cancelled"])
        for job in saved:
            if job["status"] == "cancelled":
                continue
            jobs[job["id"]] = job
            if job["status"] == "running":
                set_job(job, status="queued", started=None,
                        log=job["log"] + ["(app restarted - resuming this download)"])
        pending = sorted(jid for jid, job in jobs.items() if job["status"] == "queued")
        untitled = [jid for jid, job in jobs.items() if not job.get("title")]
    for jid in pending:
        work.put(jid)
    name_jobs(untitled)       # older items queued before titles were looked up


def worker() -> None:
    while True:
        jid = work.get()
        with jobs_lock:
            job = jobs.get(jid)
            if not job or job["status"] != "queued":
                continue
            set_job(job, status="running", started=time.time())
        last_save = [time.time()]

        def log(line: str, job=job) -> None:
            with jobs_lock:
                job["log"].append(line)
                del job["log"][:-LOG_LIMIT]
                if DONE_RE.search(line.strip()):
                    job["done"] += 1
                match = TOTAL_RE.search(line)
                if match:
                    job["total"] = int(match.group(1))
                named = LIST_NAME_RE.search(line.strip())
                if named and not job.get("title"):
                    set_job(job, title=named.group(1).strip()[:200])
                if time.time() - last_save[0] > LOG_SAVE_EVERY:
                    last_save[0] = time.time()
                    store.update_job(job["id"], log=job["log"], done=job["done"], total=job["total"])

        classified = musicdl.classify(job["input"])
        output = Path(job["output"]).expanduser().resolve()
        try:
            tokens = accounts.tokens_for_downloads(log=log)
            if classified.source in {"spotify", "search"}:
                cmd = get_tool("spotdl")
                ok = bool(cmd) and musicdl.download_spotify(
                    classified, cmd, output, job["format"], "320k", 4, log=log,
                    split=job["split"], auth_token=tokens.get("spotify"))
                if not cmd:
                    log("! spotdl is not installed. Run: pip install spotdl")
            else:
                cmd = get_tool("scdl")
                ok = bool(cmd) and musicdl.download_soundcloud(
                    classified, cmd, output, job["format"], log=log, split=job["split"],
                    auth_token=tokens.get("soundcloud"),
                    on_token_rejected=lambda: accounts.mark_needs_login("soundcloud"))
                if not cmd:
                    log("! scdl is not installed. Run: pip install scdl")
        except Exception as exc:  # noqa: BLE001
            log(f"! {exc}")
            ok = False
        with jobs_lock:
            set_job(job, status="done" if ok else "failed", finished=time.time(),
                    log=job["log"], done=job["done"], total=job["total"])
        watcher.job_finished(job["id"], "done" if ok else "failed")


def allowed_hosts() -> set[str]:
    return config.allowed_hosts()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _worker_started
    store.connect()
    load_jobs()
    if not _worker_started:
        threading.Thread(target=worker, daemon=True, name="musicdl-worker").start()
        # Re-check watched playlists on their schedule and queue new songs (watcher.py).
        watcher.start(lambda items, titles, folder, fmt, output, split:
                      queue_items(items, titles, folder, fmt, output, split)[0])
        _worker_started = True
    yield


app = FastAPI(title="Drop & Download API", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)
frontend_dist = Path(__file__).resolve().parent / "frontend" / "dist"


@app.exception_handler(HTTPException)
async def json_http_error(_: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code,
                        headers=exc.headers)


@app.middleware("http")
async def local_app_security(request: Request, call_next):
    hosts = allowed_hosts()
    if hosts and (request.headers.get("host") or "") not in hosts:
        return Response("forbidden", status_code=403, media_type="text/plain")
    if request.method == "POST" and request.url.path.startswith("/api/"):
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip()
        if content_type != "application/json":
            return JSONResponse({"error": "Expected JSON."}, status_code=415)
    return await call_next(request)


def open_folder(path: str) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)
    if platform.system() == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
    elif platform.system() == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def list_roots() -> list[str]:
    if platform.system() == "Windows":
        return [f"{drive}:\\" for drive in string.ascii_uppercase if os.path.exists(f"{drive}:\\")]
    return ["/"]


def browse(path: str | None) -> dict:
    current = Path(path).expanduser() if path else Path(DEFAULT_OUT)
    while not current.exists() and current != current.parent:
        current = current.parent
    current = current.resolve()
    try:
        dirs = []
        for child in sorted(current.iterdir(), key=lambda item: item.name.lower()):
            if child.name.startswith((".", "$")):
                continue
            try:
                if child.is_dir():
                    dirs.append(child.name)
            except OSError:
                continue
    except OSError as exc:
        return {"path": str(current), "parent": str(current.parent) if current != current.parent else None,
                "dirs": [], "error": str(exc), "home": str(Path.home()), "roots": list_roots(),
                "music": str(Path.home() / "Music")}
    return {"path": str(current), "parent": str(current.parent) if current != current.parent else None,
            "dirs": dirs, "home": str(Path.home()), "roots": list_roots(),
            "music": str(Path.home() / "Music")}


def auth_error(exc: accounts.AuthError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def error_body(exc: HTTPException) -> dict:
    return {"error": exc.detail}


@app.get("/api/state")
def get_state():
    with jobs_lock:
        data = [
            {key: value for key, value in job.items() if key != "log"} | {"log": job["log"][-80:]}
            for job in sorted(jobs.values(), key=lambda item: -item["id"])
        ]
    return {"jobs": data, "defaultOutput": DEFAULT_OUT, "ffmpeg": bool(musicdl.find_ffmpeg()),
            # In Docker there's no file explorer to open the download folder in.
            "canOpenFolder": not config.IN_DOCKER}


@app.get("/api/browse")
def browse_endpoint(path: str | None = Query(default=None)):
    return browse(path)


@app.get("/api/accounts")
def accounts_endpoint():
    return {"accounts": accounts.status()}


@app.get("/api/accounts/browser-login")
def browser_login_status():
    return browser_login.status()


@app.get("/api/library")
def library_endpoint(service: str = Query(default="")):
    if service not in SERVICES:
        raise HTTPException(400, "Unknown service.")
    try:
        return {"items": accounts.library(service)}
    except accounts.AuthError as exc:
        raise auth_error(exc) from exc


@app.get("/api/library/tracks")
def library_tracks_endpoint(service: str = Query(default=""), kind: str = Query(default=""),
                            id: str = Query(default="")):
    if service not in SERVICES or kind not in {"liked", "playlist", "uploads"}:
        raise HTTPException(400, "Unknown library entry.")
    try:
        return {"tracks": accounts.library_tracks(service, kind, id)}
    except accounts.AuthError as exc:
        raise auth_error(exc) from exc


@app.get("/auth/{service}/{step}")
def auth_endpoint(service: str, step: str, request: Request):
    if service not in SERVICES or step not in {"login", "callback"}:
        raise HTTPException(404, "not found")
    dev_frontends = {"http://127.0.0.1:5173", "http://localhost:5173"}
    try:
        if step == "login":
            response = RedirectResponse(accounts.login_url(service), status_code=302)
            if request.headers.get("x-musicdl-frontend-url") in dev_frontends:
                response.set_cookie("musicdl_frontend", request.headers["x-musicdl-frontend-url"],
                                    max_age=600, httponly=True, samesite="lax")
            return response
        acc = accounts.complete_login(service, dict(request.query_params))
        return_to = _auth_return_origin(request, dev_frontends)
        response = RedirectResponse(f"{return_to}/?connected={service}&as={quote(acc['display_name'] or '')}", status_code=302)
    except accounts.AuthError as exc:
        return_to = _auth_return_origin(request, dev_frontends)
        response = RedirectResponse(f"{return_to}/?auth_error={quote(str(exc))}&service={service}", status_code=302)
    response.delete_cookie("musicdl_frontend")
    return response


def _auth_return_origin(request: Request, dev_frontends: set[str]) -> str:
    configured = os.environ.get("MUSICDL_FRONTEND_URL", "").rstrip("/")
    candidate = configured or request.cookies.get("musicdl_frontend", "")
    if candidate in dev_frontends:
        return candidate
    if not (frontend_dist / "index.html").is_file():
        return "http://127.0.0.1:5173"
    return ""


@app.post("/api/accounts/browser-login")
def browser_login_action(body: dict = Body(default={} )):
    if body.get("cancel"):
        browser_login.cancel()
        return browser_login.status()
    return browser_login.start()


@app.post("/api/accounts/disconnect")
def disconnect_account(body: dict = Body(default={} )):
    service = body.get("service")
    if service in SERVICES:
        accounts.disconnect(service)
        if service == "soundcloud":
            browser_login.forget_profile()
    return {"ok": True, "accounts": accounts.status()}


@app.post("/api/accounts/setup")
def setup_account(body: dict = Body(default={} )):
    try:
        accounts.save_client_credentials(str(body.get("service", "")), str(body.get("clientId", "")),
                                         str(body.get("clientSecret", "")))
        return {"ok": True, "accounts": accounts.status()}
    except accounts.AuthError as exc:
        raise auth_error(exc) from exc


@app.post("/api/accounts/token")
def connect_token(body: dict = Body(default={} )):
    try:
        acc = accounts.connect_with_token(str(body.get("service", "")), str(body.get("token", "")))
        return {"ok": True, "displayName": acc["display_name"], "accounts": accounts.status()}
    except accounts.AuthError as exc:
        raise auth_error(exc) from exc


@app.post("/api/jobs")
def add_jobs(body: dict = Body(default={} )):
    raw_items = body.get("items", [])
    items = [str(item).strip() for item in raw_items if str(item).strip()] if isinstance(raw_items, list) else []
    titles = body.get("titles") if isinstance(body.get("titles"), dict) else {}
    _, added = queue_items(items, titles, str(body.get("folder") or ""), body.get("format", "mp3"),
                           body.get("output") or DEFAULT_OUT, bool(body.get("split", False)))
    return {"added": added}


@app.post("/api/cancel")
def cancel_job(body: dict = Body(default={} )):
    try:
        jid = int(body.get("id", 0))
    except (TypeError, ValueError):
        jid = 0
    # A cancelled download is removed from the queue entirely (not kept as "cancelled").
    with jobs_lock:
        job = jobs.get(jid)
        removed = bool(job and job["status"] == "queued")
        if removed:
            del jobs[jid]
            store.delete_jobs([jid])
    if removed:
        # A watched playlist still remembers the song as cancelled, so it isn't re-queued on the
        # next check (it's listed under the playlist with "Retry failed").
        watcher.job_finished(jid, "cancelled")
    return {"ok": True, "removed": removed}


@app.post("/api/retry")
def retry_job(body: dict = Body(default={} )):
    try:
        jid = int(body.get("id", 0))
    except (TypeError, ValueError):
        jid = 0
    with jobs_lock:
        job = jobs.get(jid)
        if job and job["status"] in {"failed", "cancelled"}:
            set_job(job, status="queued", done=0, total=None, log=[], started=None, finished=None)
            watcher.job_finished(job["id"], "queued")
            work.put(job["id"])
    return {"ok": True}


@app.post("/api/clear")
def clear_finished():
    with jobs_lock:
        finished = [jid for jid, job in jobs.items() if job["status"] in {"done", "failed", "cancelled"}]
        for jid in finished:
            del jobs[jid]
        store.delete_jobs(finished)
    return {"ok": True}


@app.post("/api/mkdir")
def make_directory(body: dict = Body(default={} )):
    name = str(body.get("name", "")).strip()
    parent = Path(str(body.get("path") or DEFAULT_OUT)).expanduser()
    if not name or BAD_NAME.search(name) or name in {".", ".."}:
        raise HTTPException(400, "That folder name isn't allowed.")
    try:
        new = parent / name
        new.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "path": str(new.resolve())}
    except OSError as exc:
        raise HTTPException(500, str(exc)) from exc


@app.post("/api/open")
def open_output(body: dict = Body(default={} )):
    try:
        open_folder(str(Path(body.get("output") or DEFAULT_OUT).expanduser()))
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc


# --------------------------------------------------------------------------- #
# Watched playlists (watcher.py) and "start when I log in" (autostart.py)
# --------------------------------------------------------------------------- #

def watch_state() -> dict:
    return watcher.summary() | {"autostart": autostart.status()}


def _watch_id(body: dict) -> int:
    try:
        return int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 0


@app.get("/api/watches")
def list_watches():
    return watch_state()


@app.post("/api/watches")
def add_watch(body: dict = Body(default={} )):
    try:
        watcher.add(str(body.get("service", "")), str(body.get("kind", "")), str(body.get("listId") or ""),
                    str(body.get("input", "")), str(body.get("name") or "Playlist"),
                    body.get("format") if body.get("format") in FORMATS else "mp3",
                    str(body.get("output") or DEFAULT_OUT), bool(body.get("split")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return watch_state()


@app.post("/api/watches/remove")
def remove_watch(body: dict = Body(default={} )):
    watcher.remove(_watch_id(body))
    return watch_state()


@app.post("/api/watches/check")
def check_watch(body: dict = Body(default={} )):
    watcher.check_soon(_watch_id(body))
    return watch_state()


@app.post("/api/watches/retry")
def retry_watch(body: dict = Body(default={} )):
    watcher.retry_failed(_watch_id(body))
    return watch_state()


@app.post("/api/watches/interval")
def watch_interval(body: dict = Body(default={} )):
    try:
        watcher.set_interval_hours(float(body.get("hours") or watcher.DEFAULT_INTERVAL_HOURS))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "That interval isn't valid.") from exc
    return watch_state()


@app.post("/api/autostart")
def set_autostart(body: dict = Body(default={} )):
    try:
        (autostart.enable if body.get("enabled") else autostart.disable)()
    except OSError as exc:
        raise HTTPException(500, f"Couldn't change the startup setting: {exc}") from exc
    return watch_state()


if (frontend_dist / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str):
    if path.startswith(("api/", "auth/")):
        raise HTTPException(404, "not found")
    index = frontend_dist / "index.html"
    if index.is_file():
        requested = (frontend_dist / path).resolve() if path else index
        if path and requested.is_relative_to(frontend_dist.resolve()) and requested.is_file():
            return FileResponse(requested)
        return FileResponse(index)
    return JSONResponse({"error": "React frontend is not built. Run the frontend development server or build frontend/dist."},
                        status_code=503)

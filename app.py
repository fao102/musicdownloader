#!/usr/bin/env python3
"""
app.py - drag-and-drop web UI for musicdl.py

Run:   python app.py            (opens http://127.0.0.1:8765 in your browser)
Needs: musicdl.py in the same folder, plus `pip install spotdl scdl` and ffmpeg.

Drag tracks/playlists from the Spotify app, a browser tab, or SoundCloud onto the page,
drop a .txt file of links, or paste links / "Artist - Title" searches into the box.
Connect your Spotify / SoundCloud accounts to download your own playlists and liked songs.

Connected accounts and the download queue are saved in an SQLite file (see store.py),
so both survive restarts. Unfinished downloads resume when the app starts again.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import string
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import accounts  # noqa: E402
import autostart  # noqa: E402
import browser_login  # noqa: E402
import config  # noqa: E402
import musicdl  # noqa: E402
import store  # noqa: E402
import watcher  # noqa: E402

HOST, PORT = config.HOST, config.PORT
DEFAULT_OUT = config.DEFAULT_OUT
LOG_LIMIT = 500
LOG_SAVE_EVERY = 3.0   # seconds between saving a running job's log to disk

# In-memory view of the jobs table (fast to poll); every change is written through to store.
jobs: dict[int, dict] = {}
jobs_lock = threading.Lock()
work: "queue.Queue[int]" = queue.Queue()
tools: dict[str, list[str] | None] = {}

DONE_RE = re.compile(r'^(Downloaded "|Skipping |.*already (downloaded|exists))', re.I)
TOTAL_RE = re.compile(r"Found (\d+) songs? in", re.I)


# --------------------------------------------------------------------------- #
# Worker
# --------------------------------------------------------------------------- #

def get_tool(name: str):
    if name not in tools or tools[name] is None:
        tools[name] = musicdl.find_cmd(name)
    return tools[name]


def set_job(job: dict, **fields) -> None:
    """Update a job in memory and on disk. Call with jobs_lock held."""
    job.update(fields)
    store.update_job(job["id"], **fields)


FORMATS = {"mp3", "flac", "m4a", "opus", "ogg", "wav"}


def queue_items(items: list[str], titles: dict | None = None, folder: str = "", fmt: str = "mp3",
                output: str | None = None, split: bool = False) -> tuple[dict[str, int], list[int]]:
    """Add downloads to the queue. Returns ({item: job id}, ids of newly added jobs). Items already
    queued or downloading aren't added twice; they map to their existing job.
    Used by the page and by the playlist watcher."""
    titles = titles or {}
    fmt = fmt if fmt in FORMATS else "mp3"
    output = output or DEFAULT_OUT
    # Songs picked from a playlist go into a folder named after it, like a whole playlist does.
    folder = BAD_NAME.sub("", str(folder or "")).strip(" .")[:120]
    if folder:
        source = musicdl.classify(items[0]).source if items else ""
        sub = ("SoundCloud" if source == "soundcloud" else "Spotify") if split else ""
        output = str(Path(output, sub, folder)) if sub else str(Path(output, folder))
        split = False
    ids: dict[str, int] = {}
    added = []
    with jobs_lock:
        active = {j["input"]: j["id"] for j in jobs.values() if j["status"] in {"queued", "running"}}
        for item in dict.fromkeys(items):
            if item in active:
                ids[item] = active[item]
                continue
            c = musicdl.classify(item)
            title = titles.get(item)
            job = {
                "input": item, "title": str(title)[:200] if title else None,
                "source": c.source, "kind": c.kind,
                "format": fmt, "output": output, "split": split, "status": "queued",
                "done": 0, "total": None, "log": [],
                "added": time.time(), "started": None, "finished": None,
            }
            job["id"] = store.insert_job(job)
            jobs[job["id"]] = job
            ids[item] = job["id"]
            added.append(job["id"])
    for jid in added:
        work.put(jid)
    return ids, added


def load_jobs() -> None:
    """Restore the queue from disk. Downloads cut off by a restart are queued again
    (already-finished tracks are skipped thanks to the archive files)."""
    with jobs_lock:
        for job in store.load_jobs():
            jobs[job["id"]] = job
            if job["status"] == "running":
                set_job(job, status="queued", started=None,
                        log=job["log"] + ["(app restarted - resuming this download)"])
        pending = sorted(jid for jid, j in jobs.items() if j["status"] == "queued")
    for jid in pending:
        work.put(jid)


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
                m = TOTAL_RE.search(line)
                if m:
                    job["total"] = int(m.group(1))
                if time.time() - last_save[0] > LOG_SAVE_EVERY:
                    last_save[0] = time.time()
                    store.update_job(job["id"], log=job["log"], done=job["done"], total=job["total"])

        j = musicdl.classify(job["input"])
        out = Path(job["output"]).expanduser().resolve()
        try:
            # Use the connected account for this service (if any); tokens are refreshed as needed.
            tokens = accounts.tokens_for_downloads(log=log)
            if j.source in {"spotify", "search"}:
                cmd = get_tool("spotdl")
                ok = bool(cmd) and musicdl.download_spotify(
                    j, cmd, out, job["format"], "320k", 4, log=log, split=job["split"],
                    auth_token=tokens.get("spotify"))
                if not cmd:
                    log("! spotdl is not installed. Run: pip install spotdl")
            else:
                cmd = get_tool("scdl")
                ok = bool(cmd) and musicdl.download_soundcloud(
                    j, cmd, out, job["format"], log=log, split=job["split"],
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


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def open_folder(path: str) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)
    system = platform.system()
    if system == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def list_roots() -> list[str]:
    if platform.system() == "Windows":
        return [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
    return ["/"]


def browse(path: str | None) -> dict:
    p = Path(path).expanduser() if path else Path(DEFAULT_OUT)
    # walk up to the nearest folder that exists (e.g. default not created yet)
    while not p.exists() and p != p.parent:
        p = p.parent
    p = p.resolve()
    dirs = []
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            if child.name.startswith(".") or child.name.startswith("$"):
                continue
            try:
                if child.is_dir():
                    dirs.append(child.name)
            except OSError:
                pass
    except OSError as exc:
        return {"path": str(p), "parent": str(p.parent) if p != p.parent else None,
                "dirs": [], "error": str(exc), "home": str(Path.home()), "roots": list_roots()}
    return {"path": str(p), "parent": str(p.parent) if p != p.parent else None,
            "dirs": dirs, "home": str(Path.home()), "roots": list_roots(),
            "music": str(Path.home() / "Music")}


BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


SERVICES = set(accounts.SERVICES)


def allowed_hosts() -> set[str]:
    hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"{HOST}:{PORT}"}
    if HOST in {"0.0.0.0", "::"}:
        return set()          # listening on the network on purpose; can't know every name
    return hosts


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # keep the terminal quiet
        pass

    def _host_ok(self) -> bool:
        """Block other websites from reaching this local app (DNS rebinding / CSRF),
        which matters now that it holds your account logins."""
        hosts = allowed_hosts()
        if hosts and (self.headers.get("Host") or "") not in hosts:
            self._send(403, b"forbidden", "text/plain")
            return False
        return True

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return {}

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except Exception as exc:  # noqa: BLE001 - report instead of dropping the connection
            print(f"! {self.command} {self.path} failed: {exc!r}")
            try:
                self._json({"error": f"Server error: {exc}"}, 500)
            except Exception:  # noqa: BLE001
                pass

    def do_GET(self):
        if not self._host_ok():
            return
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "auth" and parts[1] in SERVICES:
            self._auth(parts[1], parts[2], {k: v[0] for k, v in parse_qs(url.query).items()})
        elif url.path == "/api/watches":
            self._json(watcher.summary() | {"autostart": autostart.status()})
        elif url.path == "/api/accounts/browser-login":
            self._json(browser_login.status())
        elif url.path == "/api/accounts":
            self._json({"accounts": accounts.status()})
        elif url.path == "/api/library/tracks":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if q.get("service") not in SERVICES or q.get("kind") not in {"liked", "playlist", "uploads"}:
                self._json({"error": "Unknown library entry."}, 400)
                return
            try:
                self._json({"tracks": accounts.library_tracks(q["service"], q["kind"], q.get("id", ""))})
            except accounts.AuthError as exc:
                self._json({"error": str(exc)}, 400)
        elif url.path == "/api/library":
            service = parse_qs(url.query).get("service", [""])[0]
            if service not in SERVICES:
                self._json({"error": "Unknown service."}, 400)
                return
            try:
                self._json({"items": accounts.library(service)})
            except accounts.AuthError as exc:
                self._json({"error": str(exc)}, 400)
        elif url.path == "/api/browse":
            self._json(browse(parse_qs(url.query).get("path", [None])[0]))
        elif url.path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            with jobs_lock:
                data = [
                    {k: v for k, v in j.items() if k != "log"} | {"log": j["log"][-80:]}
                    for j in sorted(jobs.values(), key=lambda x: -x["id"])
                ]
            self._json({
                "jobs": data,
                "defaultOutput": DEFAULT_OUT,
                "ffmpeg": bool(musicdl.find_ffmpeg()),
            })
        else:
            self._send(404, b"not found", "text/plain")

    def _auth(self, service: str, step: str, params: dict) -> None:
        """/auth/<service>/login sends you to the service; /auth/<service>/callback is where it sends you back."""
        try:
            if step == "login":
                self._redirect(accounts.login_url(service))
                return
            if step == "callback":
                acc = accounts.complete_login(service, params)
                self._redirect(f"/?connected={service}&as={quote(acc['display_name'] or '')}")
                return
            self._send(404, b"not found", "text/plain")
        except accounts.AuthError as exc:
            self._redirect(f"/?auth_error={quote(str(exc))}&service={service}")

    def _watches(self, path: str, body: dict) -> None:
        try:
            wid = int(body.get("id") or 0)
            if path == "/api/watches":
                watcher.add(str(body.get("service", "")), str(body.get("kind", "")), str(body.get("listId") or ""),
                            str(body.get("input", "")), str(body.get("name") or "Playlist"),
                            body.get("format") if body.get("format") in FORMATS else "mp3",
                            str(body.get("output") or DEFAULT_OUT), bool(body.get("split")))
            elif path == "/api/watches/remove":
                watcher.remove(wid)
            elif path == "/api/watches/check":
                watcher.check_soon(wid)
            elif path == "/api/watches/retry":
                watcher.retry_failed(wid)
            elif path == "/api/watches/interval":
                watcher.set_interval_hours(float(body.get("hours") or watcher.DEFAULT_INTERVAL_HOURS))
            elif path == "/api/autostart":
                (autostart.enable if body.get("enabled") else autostart.disable)()
            else:
                self._send(404, b"not found", "text/plain")
                return
        except (ValueError, OSError) as exc:
            self._json({"error": str(exc)}, 400)
            return
        self._json(watcher.summary() | {"autostart": autostart.status()})

    def do_POST(self):
        if not self._host_ok():
            return
        # Browsers can't send a cross-site application/json POST without CORS approval (which we never give).
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            self._json({"error": "Expected JSON."}, 415)
            return
        body = self._body()
        if self.path.startswith("/api/watches") or self.path == "/api/autostart":
            self._watches(self.path, body)
        elif self.path == "/api/accounts/browser-login":
            if body.get("cancel"):
                browser_login.cancel()
                self._json(browser_login.status())
            else:
                self._json(browser_login.start())
        elif self.path == "/api/accounts/disconnect":
            service = body.get("service")
            if service in SERVICES:
                accounts.disconnect(service)
                if service == "soundcloud":
                    browser_login.forget_profile()   # so the next login can be a different account
            self._json({"ok": True, "accounts": accounts.status()})
        elif self.path == "/api/accounts/setup":
            try:
                accounts.save_client_credentials(str(body.get("service", "")), str(body.get("clientId", "")),
                                                 str(body.get("clientSecret", "")))
                self._json({"ok": True, "accounts": accounts.status()})
            except accounts.AuthError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
        elif self.path == "/api/accounts/token":
            try:
                acc = accounts.connect_with_token(str(body.get("service", "")), str(body.get("token", "")))
                self._json({"ok": True, "displayName": acc["display_name"], "accounts": accounts.status()})
            except accounts.AuthError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
        elif self.path == "/api/jobs":
            items = [str(i).strip() for i in body.get("items", []) if str(i).strip()]
            titles = body.get("titles") if isinstance(body.get("titles"), dict) else {}
            _, added = queue_items(items, titles, str(body.get("folder") or ""), body.get("format", "mp3"),
                                   body.get("output") or DEFAULT_OUT, bool(body.get("split", False)))
            self._json({"added": added})
        elif self.path == "/api/cancel":
            with jobs_lock:
                j = jobs.get(int(body.get("id", 0)))
                if j and j["status"] == "queued":
                    set_job(j, status="cancelled")
                    watcher.job_finished(j["id"], "cancelled")
            self._json({"ok": True})
        elif self.path == "/api/retry":
            with jobs_lock:
                j = jobs.get(int(body.get("id", 0)))
                if j and j["status"] in {"failed", "cancelled"}:
                    set_job(j, status="queued", done=0, total=None, log=[], started=None, finished=None)
                    watcher.job_finished(j["id"], "queued")
                    work.put(j["id"])
            self._json({"ok": True})
        elif self.path == "/api/clear":
            with jobs_lock:
                finished = [k for k, v in jobs.items() if v["status"] in {"done", "failed", "cancelled"}]
                for jid in finished:
                    del jobs[jid]
                store.delete_jobs(finished)
            self._json({"ok": True})
        elif self.path == "/api/mkdir":
            name = str(body.get("name", "")).strip()
            parent = Path(str(body.get("path") or DEFAULT_OUT)).expanduser()
            if not name or BAD_NAME.search(name) or name in {".", ".."}:
                self._json({"ok": False, "error": "That folder name isn't allowed."}, 400)
                return
            try:
                new = parent / name
                new.mkdir(parents=True, exist_ok=True)
                self._json({"ok": True, "path": str(new.resolve())})
            except OSError as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
        elif self.path == "/api/open":
            try:
                open_folder(str(Path(body.get("output") or DEFAULT_OUT).expanduser()))
                self._json({"ok": True})
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)}, 500)
        else:
            self._send(404, b"not found", "text/plain")


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Drop & Download</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&family=JetBrains+Mono:wght@400&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#f4f1ea; --panel:#fffdf8; --ink:#16130f; --muted:#7a7168; --line:#e2dccf;
  --accent:#ff5a1f; --accent-ink:#fff; --ok:#1f9d55; --bad:#d93a2b; --run:#2f6fed;
  --sp:#1c8a4a; --sc:#e0601a; --se:#6b5bd6; --drop:rgba(255,90,31,.08);
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#121110; --panel:#1b1a18; --ink:#f2eee6; --muted:#9a9187; --line:#2c2a26;
    --accent:#ff6a33; --ok:#3ccf7a; --bad:#ff6b5b; --run:#6b9bff;
    --sp:#3ccf7a; --sc:#ff8a4c; --se:#a79bff; --drop:rgba(255,106,51,.10);
  }
}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 "Space Grotesk",system-ui,sans-serif;min-height:100vh}
.wrap{max-width:860px;margin:0 auto;padding:32px 16px 80px}
header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:20px}
h1{font-size:30px;margin:0;letter-spacing:-.02em}
h1 span{color:var(--accent)}
.sub{color:var(--muted);font-size:14px}
.warn{background:var(--panel);border:1px solid var(--bad);color:var(--bad);border-radius:12px;padding:10px 14px;margin-bottom:16px;font-size:14px;display:none}
.drop{border:2px dashed var(--line);border-radius:20px;background:var(--panel);padding:36px 20px;text-align:center;transition:.15s;cursor:pointer}
.drop.over,body.dragging .drop{border-color:var(--accent);background:var(--drop);transform:scale(1.01)}
.drop .big{font-size:22px;font-weight:700;margin:8px 0 4px}
.drop .hint{color:var(--muted);font-size:14px}
.disc{width:56px;height:56px;margin:0 auto;border-radius:50%;background:radial-gradient(circle,var(--panel) 0 18%,var(--accent) 19% 26%,var(--ink) 27% 100%);}
body.dragging .disc,.running-spin{animation:spin 1.2s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.bar{display:flex;gap:8px;margin-top:14px;flex-wrap:wrap}
.bar input,.bar select{flex:1;min-width:0;background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:12px;padding:11px 14px;font:inherit}
.bar input:focus,.bar select:focus{outline:2px solid var(--accent);outline-offset:-1px}
.bar select{flex:0 0 auto}
button{font:inherit;border:0;border-radius:12px;padding:11px 18px;cursor:pointer;background:var(--accent);color:var(--accent-ink);font-weight:500}
button.ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
button.small{padding:5px 10px;font-size:13px;border-radius:8px}
.opts{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;align-items:center}
.opts label{font-size:13px;color:var(--muted)}
.opts input{flex:1;min-width:180px;background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:8px 12px;font:13px "JetBrains Mono",monospace}
.qhead{display:flex;justify-content:space-between;align-items:center;margin:28px 0 10px}
.qhead h2{font-size:16px;margin:0}
.stats{color:var(--muted);font-size:13px}
.empty{color:var(--muted);text-align:center;padding:28px;border:1px solid var(--line);border-radius:16px}
.job{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px 16px;margin-bottom:10px}
.row{display:flex;align-items:center;gap:10px}
.badge{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;padding:3px 8px;border-radius:999px;border:1px solid currentColor;flex:0 0 auto}
.b-spotify{color:var(--sp)} .b-soundcloud{color:var(--sc)} .b-search{color:var(--se)}
.title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:14px}
.kind{color:var(--muted);font-size:12px}
.pill{font-size:12px;font-weight:500;padding:3px 10px;border-radius:999px;flex:0 0 auto}
.s-queued{background:var(--line);color:var(--muted)}
.s-running{background:var(--run);color:#fff}
.s-done{background:var(--ok);color:#fff}
.s-failed{background:var(--bad);color:#fff}
.s-cancelled{background:var(--line);color:var(--muted);text-decoration:line-through}
.prog{height:4px;background:var(--line);border-radius:4px;margin-top:10px;overflow:hidden}
.prog i{display:block;height:100%;background:var(--accent);transition:width .4s}
.prog.indet i{width:30%!important;animation:slide 1.2s ease-in-out infinite}
@keyframes slide{0%{transform:translateX(-100%)}100%{transform:translateX(340%)}}
.meta{display:flex;justify-content:space-between;gap:8px;margin-top:8px;font-size:12px;color:var(--muted);align-items:center;flex-wrap:wrap}
details{margin-top:8px}
summary{cursor:pointer;font-size:12px;color:var(--muted)}
pre{font:12px/1.45 "JetBrains Mono",monospace;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px;max-height:220px;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:6px 0 0}
.folder{display:flex;align-items:center;gap:10px;margin-top:10px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:10px 12px;flex-wrap:wrap}
.folder .ico{width:30px;height:24px;flex:0 0 auto;position:relative;border-radius:3px 5px 5px 5px;background:var(--accent)}
.folder .ico:before{content:"";position:absolute;left:0;top:-5px;width:13px;height:7px;border-radius:3px 3px 0 0;background:var(--accent)}
.folder .where{flex:1;min-width:160px}
.folder .where small{display:block;color:var(--muted);font-size:12px}
.folder .where code{font:13px "JetBrains Mono",monospace;word-break:break-all}
.check{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--muted);margin-top:8px;cursor:pointer;width:fit-content}
.check input{accent-color:var(--accent);width:16px;height:16px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;align-items:center;justify-content:center;padding:16px;z-index:10}
.modal.show{display:flex}
.sheet{background:var(--panel);border:1px solid var(--line);border-radius:18px;width:100%;max-width:560px;max-height:86vh;display:flex;flex-direction:column;overflow:hidden}
.sheet h3{margin:0;font-size:17px}
.sheet .top{padding:16px 18px 10px;border-bottom:1px solid var(--line)}
.crumb{font:12px "JetBrains Mono",monospace;color:var(--muted);margin-top:6px;word-break:break-all}
.quick{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.dirs{overflow:auto;flex:1;padding:6px}
.dir{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;cursor:pointer;font-size:14px}
.dir:hover{background:var(--bg)}
.dir .mini{width:18px;height:14px;border-radius:2px 3px 3px 3px;background:var(--muted);opacity:.6;flex:0 0 auto}
.dir.up .mini{background:transparent;opacity:1}
.dirs .none{color:var(--muted);font-size:13px;padding:14px;text-align:center}
.newrow{display:flex;gap:8px;padding:10px 18px;border-top:1px solid var(--line)}
.newrow input{flex:1;min-width:0;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:9px 12px;font:inherit}
.foot{display:flex;justify-content:flex-end;gap:8px;padding:12px 18px;border-top:1px solid var(--line)}
.err{color:var(--bad);font-size:13px;padding:0 18px 6px}
.accounts{display:grid;align-items:start;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;margin-bottom:16px}
.acct{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:12px 14px;display:flex;flex-direction:column;gap:8px;min-width:0}
.acct .row{flex-wrap:wrap}
.acct .who{flex:1;min-width:0;display:flex;align-items:center;gap:10px}
.acct .who b{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acct .who small{display:block;color:var(--muted);font-size:12px}
.avatar{width:32px;height:32px;border-radius:50%;flex:0 0 auto;background:var(--line);object-fit:cover;display:grid;place-items:center;font-weight:700;font-size:13px;color:var(--muted)}
.acct .btns{display:flex;gap:6px;flex-wrap:wrap}
.acct .note{color:var(--muted);font-size:12px;word-break:break-word}
.acct .note code{font:11px "JetBrains Mono",monospace}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:5px;background:var(--line)}
.dot.on{background:var(--ok)} .dot.warn{background:var(--bad)}
a.btn{font:inherit;border-radius:8px;padding:5px 10px;font-size:13px;background:var(--accent);color:var(--accent-ink);text-decoration:none;font-weight:500}
.libfilter{width:100%;margin-top:10px;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:9px 12px;font:inherit}
.lib{display:flex;align-items:center;gap:10px;padding:8px 12px;border-radius:10px}
.lib:hover{background:var(--bg)}
.lib .thumb{width:40px;height:40px;border-radius:6px;background:var(--line);flex:0 0 auto;object-fit:cover}
.lib .thumb.liked{background:linear-gradient(135deg,var(--accent),var(--se))}
.lib .txt{flex:1;min-width:0}
.lib .txt b{display:block;font-size:14px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lib .txt small{color:var(--muted);font-size:12px}
.sheet p{margin:8px 0 0;font-size:13px;color:var(--muted)}
.lib.open{cursor:pointer}
.foot.picks{align-items:center;flex-wrap:wrap}
.mini-select{background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:3px 6px;font:inherit;font-size:13px}
.watch{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:12px 16px;margin-bottom:10px}
.watch .meta{margin-top:6px}
.watch .werr{color:var(--bad);font-size:12px;margin-top:6px}
.watch ul{margin:6px 0 0;padding-left:18px;font-size:12px;color:var(--muted)}
.watch .btns{display:flex;gap:6px;flex-wrap:wrap}
button.watching{background:var(--ok);color:#fff}
.bw{display:flex;align-items:center;gap:14px;padding:18px;font-size:14px}
.bw .disc{width:40px;height:40px;margin:0;flex:0 0 auto}
.grow{flex:1}
.trk{display:flex;align-items:center;gap:10px;padding:6px 12px;border-radius:10px;cursor:pointer;user-select:none}
.trk:hover{background:var(--bg)}
.trk.sel{background:var(--drop)}
.trk input{accent-color:var(--accent);width:16px;height:16px;flex:0 0 auto;pointer-events:none}
.trk .num{color:var(--muted);font-size:12px;width:28px;text-align:right;flex:0 0 auto}
.trk .thumb{width:34px;height:34px;border-radius:5px;background:var(--line);flex:0 0 auto;object-fit:cover}
.trk .txt{flex:1;min-width:0}
.trk .txt b{display:block;font-size:14px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.trk .txt small{display:block;color:var(--muted);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.trk .dur{color:var(--muted);font-size:12px;flex:0 0 auto;font-variant-numeric:tabular-nums}
.setup ol{margin:4px 0;padding:0 14px 0 32px;font-size:14px;line-height:1.6}
.setup li{margin:6px 0}
.setup a{color:var(--accent)}
.copy{display:flex;gap:6px;align-items:center;margin-top:4px;flex-wrap:wrap}
.copy code{font:12px "JetBrains Mono",monospace;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:5px 8px;word-break:break-all}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(80px);background:var(--ink);color:var(--bg);padding:10px 18px;border-radius:12px;font-size:14px;transition:.25s;opacity:0}
.toast.show{transform:translateX(-50%);opacity:1}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Drop<span>&amp;</span>Download</h1>
    <div class="sub">Spotify &middot; SoundCloud &middot; songs or playlists</div>
  </header>

  <div class="accounts" id="accounts"><div class="acct"><div class="note">Loading your accounts...</div></div></div>

  <div class="warn" id="warn">ffmpeg wasn't found, and downloads need it. Open a terminal, run <b>spotdl --download-ffmpeg</b>, then refresh this page.</div>

  <div class="drop" id="drop" tabindex="0">
    <div class="disc"></div>
    <div class="big">Drop songs or playlists here</div>
    <div class="hint">Drag from the Spotify app, a browser tab or SoundCloud. A .txt file of links works too.</div>
  </div>

  <form class="bar" id="form">
    <input id="text" placeholder="Paste links, or type Artist - Title" autocomplete="off">
    <select id="format" title="Format">
      <option>mp3</option><option>flac</option><option>m4a</option><option>opus</option><option>wav</option>
    </select>
    <button type="submit">Add</button>
  </form>
  <div class="folder">
    <div class="ico"></div>
    <div class="where"><small>Downloading to</small><code id="outLabel"></code></div>
    <button class="small" id="chooseBtn" type="button">Change folder</button>
    <button class="ghost small" id="openBtn" type="button">Open</button>
  </div>
  <label class="check"><input type="checkbox" id="split"> Sort into Spotify / SoundCloud subfolders</label>

  <section id="watchBox" hidden>
    <div class="qhead">
      <h2>Watching</h2>
      <label class="stats">Check for new songs every <select id="watchEvery" class="mini-select"></select></label>
    </div>
    <div id="watchList"></div>
    <label class="check"><input type="checkbox" id="autoStart"> <span id="autoStartLabel">Start this app in the background when I log in, so new songs download even when this page is closed</span></label>
  </section>

  <div class="qhead">
    <h2>Queue</h2>
    <div class="row"><span class="stats" id="stats"></span><button class="ghost small" id="clearBtn">Clear finished</button></div>
  </div>
  <div id="list"><div class="empty">Nothing yet. Drop something above.</div></div>
</div>
<div class="modal" id="modal">
  <div class="sheet" role="dialog" aria-label="Choose download folder">
    <div class="top">
      <h3>Choose where to save</h3>
      <div class="crumb" id="crumb"></div>
      <div class="quick" id="quick"></div>
    </div>
    <div class="dirs" id="dirs"></div>
    <div class="err" id="perr"></div>
    <div class="newrow">
      <input id="newName" placeholder="New folder name, e.g. Gym Playlist" autocomplete="off">
      <button class="ghost small" id="mkBtn" type="button">Create folder</button>
    </div>
    <div class="foot">
      <button class="ghost" id="cancelPick" type="button">Cancel</button>
      <button id="usePick" type="button">Use this folder</button>
    </div>
  </div>
</div>
<div class="modal" id="libModal">
  <div class="sheet" role="dialog" aria-label="Your library">
    <div class="top">
      <div class="row"><button class="ghost small" type="button" id="libBack" hidden>&larr; Back</button><h3 id="libTitle">Your library</h3></div>
      <div class="crumb" id="libSub"></div>
      <input class="libfilter" id="libFilter" placeholder="Filter playlists" autocomplete="off">
    </div>
    <div class="dirs" id="libList"></div>
    <div class="err" id="libErr"></div>
    <div class="foot" id="libFoot"><button class="ghost" type="button" data-close>Close</button></div>
    <div class="foot picks" id="pickFoot" hidden>
      <label class="check" style="margin:0"><input type="checkbox" id="pickAll"> <span id="pickAllLabel">Select all</span></label>
      <span class="grow"></span>
      <button class="ghost" type="button" id="pickWhole">Download all</button>
      <button type="button" id="pickGo" disabled>Download selected</button>
    </div>
  </div>
</div>
<div class="modal" id="setupModal">
  <div class="sheet" role="dialog" aria-label="Set up login">
    <div class="top">
      <h3 id="setupTitle">Set up login</h3>
      <p>One-time setup. The service needs to know this app before you can log in.</p>
    </div>
    <div class="dirs setup" id="setupSteps"></div>
    <div class="newrow"><input id="setupId" placeholder="Client ID" autocomplete="off" spellcheck="false"></div>
    <div class="newrow" id="setupSecretRow"><input id="setupSecret" placeholder="Client Secret" autocomplete="off" spellcheck="false" type="password"></div>
    <div class="err" id="setupErr"></div>
    <div class="foot">
      <button class="ghost" type="button" id="setupAlt">Use a token instead</button>
      <button class="ghost" type="button" data-close>Cancel</button>
      <button type="button" id="setupSave">Save and log in</button>
    </div>
  </div>
</div>
<div class="modal" id="bwModal">
  <div class="sheet" role="dialog" aria-label="Log in with SoundCloud">
    <div class="top">
      <h3>Log in with SoundCloud</h3>
      <p>A separate browser window opens on soundcloud.com. Sign in there as usual; it closes by itself once you're in. Your normal browser isn't touched.</p>
    </div>
    <div class="bw"><div class="disc" id="bwDisc"></div><div id="bwMsg">Opening a login window...</div></div>
    <div class="err" id="bwErr"></div>
    <div class="foot">
      <button class="ghost" type="button" id="bwOther">Other ways</button>
      <span class="grow"></span>
      <button class="ghost" type="button" id="bwCancel">Cancel</button>
      <button type="button" id="bwRetry" hidden>Try again</button>
    </div>
  </div>
</div>
<div class="modal" id="tokModal">
  <div class="sheet" role="dialog" aria-label="Connect SoundCloud with a token">
    <div class="top">
      <h3>Connect SoundCloud with a token</h3>
      <p>Log in at soundcloud.com in your browser, open developer tools (F12) &rarr; Application / Storage &rarr; Cookies &rarr; soundcloud.com, and copy the value of <b>oauth_token</b>. It stays on this computer.</p>
    </div>
    <div class="newrow"><input id="tokInput" placeholder="2-123456-..." autocomplete="off" spellcheck="false"></div>
    <div class="err" id="tokErr"></div>
    <div class="foot">
      <button class="ghost" type="button" id="tokApp" title="For developers with a SoundCloud API app">Use an API app</button>
      <span class="grow"></span>
      <button class="ghost" type="button" data-close>Cancel</button>
      <button type="button" id="tokSave">Connect</button>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
const $ = s => document.querySelector(s);
const LINK_RE = /(https?:\/\/(?:open\.spotify\.com|(?:www\.|m\.|on\.)?soundcloud\.com)\/[^\s"'<>]+|spotify:(?:track|album|playlist|artist):[A-Za-z0-9]+)/gi;
const openLogs = new Set();
let firstState = true;

function toast(msg, ms = 2200){
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), ms);
}
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

function extract(text, allowSearch){
  const links = [...new Set((text.match(LINK_RE) || []).map(s => s.replace(/[),.]+$/, "")))];
  if (links.length || !allowSearch) return links;
  return text.split(/\n|;/).map(s => s.trim()).filter(Boolean);
}

async function add(items, titles, folder){
  if (!items.length){ toast("No Spotify or SoundCloud links found"); return; }
  const r = await fetch("/api/jobs", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({items, titles: titles || {}, folder: folder || "", format: $("#format").value, output: outDir, split: $("#split").checked})});
  const d = await r.json();
  toast(d.added.length ? `Added ${d.added.length} to the queue` : "Already in the queue");
  refresh();
}
const post = (path, body={}) => fetch(path, {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)}).then(refresh);

/* drag & drop anywhere on the page */
let depth = 0;
document.addEventListener("dragenter", e => { e.preventDefault(); depth++; document.body.classList.add("dragging"); });
document.addEventListener("dragleave", () => { if (--depth <= 0){ depth = 0; document.body.classList.remove("dragging"); }});
document.addEventListener("dragover", e => e.preventDefault());
document.addEventListener("drop", async e => {
  e.preventDefault(); depth = 0; document.body.classList.remove("dragging");
  if (document.querySelector(".modal.show")) return;
  const dt = e.dataTransfer; let text = "";
  for (const f of dt.files || []) if (/\.(txt|csv|m3u8?)$/i.test(f.name) || f.type.startsWith("text")) text += "\n" + await f.text();
  text += "\n" + (dt.getData("text/uri-list") || "") + "\n" + (dt.getData("text/plain") || "") + "\n" + (dt.getData("text/html") || "");
  add(extract(text, false));
});
$("#drop").addEventListener("click", () => $("#text").focus());
document.addEventListener("paste", e => {
  if (document.activeElement === $("#text") || document.querySelector(".modal.show")) return;
  const items = extract(e.clipboardData.getData("text"), false);
  if (items.length){ e.preventDefault(); add(items); }
});
$("#form").addEventListener("submit", e => {
  e.preventDefault(); const v = $("#text").value; if (!v.trim()) return;
  add(extract(v, true)); $("#text").value = "";
});
$("#openBtn").onclick = () => post("/api/open", {output: outDir});
$("#clearBtn").onclick = () => post("/api/clear");

/* saved preferences for this browser */
try { $("#format").value = localStorage.getItem("fmt") || "mp3"; } catch {}
$("#format").onchange = () => { try { localStorage.setItem("fmt", $("#format").value); } catch {} };
try { $("#split").checked = localStorage.getItem("split") === "1"; } catch {}
$("#split").onchange = () => { try { localStorage.setItem("split", $("#split").checked ? "1" : "0"); } catch {} };

/* folder picker */
let outDir = "", pickPath = "";
function setOut(p){ outDir = p; $("#outLabel").textContent = p; try { localStorage.setItem("out", p); } catch {} }
async function browseTo(path){
  $("#perr").textContent = "";
  const d = await (await fetch("/api/browse" + (path ? "?path=" + encodeURIComponent(path) : ""))).json();
  pickPath = d.path;
  $("#crumb").textContent = d.path;
  const q = [["Home", d.home], ["Music", d.music], ...d.roots.map(r => [r, r])];
  $("#quick").innerHTML = q.map(([n, p]) => `<button class="ghost small" data-p="${esc(p)}">${esc(n)}</button>`).join("");
  $("#quick").querySelectorAll("button").forEach(b => b.onclick = () => browseTo(b.dataset.p));
  let html = d.parent ? `<div class="dir up" data-p="${esc(d.parent)}"><span class="mini">&uarr;</span>Up one level</div>` : "";
  html += d.dirs.map(n => `<div class="dir" data-n="${esc(n)}"><span class="mini"></span>${esc(n)}</div>`).join("");
  if (!d.dirs.length) html += `<div class="none">No folders in here. You can use this one or create a new folder below.</div>`;
  if (d.error) $("#perr").textContent = "Can't open this folder: " + d.error;
  $("#dirs").innerHTML = html;
  $("#dirs").querySelectorAll(".dir").forEach(el => el.onclick = () => {
    if (el.dataset.p) browseTo(el.dataset.p);
    else browseTo(d.path.replace(/[\\/]+$/, "") + (d.path.includes("\\") ? "\\" : "/") + el.dataset.n);
  });
  $("#dirs").scrollTop = 0;
}
$("#chooseBtn").onclick = () => { $("#modal").classList.add("show"); browseTo(outDir); };
$("#cancelPick").onclick = () => $("#modal").classList.remove("show");
$("#modal").onclick = e => { if (e.target.id === "modal") $("#modal").classList.remove("show"); };
document.addEventListener("keydown", e => { if (e.key === "Escape") document.querySelectorAll(".modal").forEach(m => m.classList.remove("show")); });
document.querySelectorAll(".modal").forEach(m => {
  m.addEventListener("click", e => { if (e.target === m || e.target.hasAttribute("data-close")) m.classList.remove("show"); });
});
$("#usePick").onclick = () => { setOut(pickPath); $("#modal").classList.remove("show"); toast("Saving to " + pickPath); };
async function makeFolder(){
  const name = $("#newName").value.trim(); if (!name) { $("#newName").focus(); return; }
  const r = await fetch("/api/mkdir", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({path: pickPath, name})});
  const d = await r.json();
  if (!d.ok){ $("#perr").textContent = d.error; return; }
  $("#newName").value = ""; await browseTo(d.path); toast("Created " + name);
}
$("#mkBtn").onclick = makeFolder;
$("#newName").addEventListener("keydown", e => { if (e.key === "Enter"){ e.preventDefault(); makeFolder(); } });

function label(j){
  if (j.title) return j.title;
  if (/^spotify:(saved|liked)$/i.test(j.input)) return "Spotify Liked Songs";
  if (j.source === "search") return j.input;
  return j.input.replace(/^https?:\/\/(www\.)?/, "").replace(/\?.*$/, "");
}

function render(state){
  if (firstState){
    let saved = null; try { saved = localStorage.getItem("out"); } catch {}
    setOut(saved || state.defaultOutput); firstState = false;
  }
  $("#warn").style.display = state.ffmpeg ? "none" : "block";
  const jobs = state.jobs;
  const c = s => jobs.filter(j => j.status === s).length;
  $("#stats").textContent = jobs.length ? `${c("running")} running · ${c("queued")} queued · ${c("done")} done${c("failed") ? " · " + c("failed") + " failed" : ""}` : "";
  if (!jobs.length){ $("#list").innerHTML = '<div class="empty">Nothing yet. Drop something above.</div>'; return; }

  // keep log scroll position for open logs
  const scrolls = {}; document.querySelectorAll("pre[data-id]").forEach(p => {
    scrolls[p.dataset.id] = p.scrollHeight - p.scrollTop - p.clientHeight < 10 ? "bottom" : p.scrollTop; });

  $("#list").innerHTML = jobs.map(j => {
    const pct = j.total ? Math.min(100, Math.round(j.done / j.total * 100)) : (j.status === "done" ? 100 : 0);
    const indet = j.status === "running" && !j.total;
    const count = j.total ? `${j.done} / ${j.total} tracks` : (j.done ? `${j.done} track${j.done > 1 ? "s" : ""}` : "");
    const action = j.status === "queued" ? `<button class="ghost small" onclick="post('/api/cancel',{id:${j.id}})">Cancel</button>`
                 : (j.status === "failed" || j.status === "cancelled") ? `<button class="ghost small" onclick="post('/api/retry',{id:${j.id}})">Retry</button>` : "";
    return `<div class="job">
      <div class="row">
        <span class="badge b-${j.source}">${j.source}</span>
        <span class="title" title="${esc(j.input)}">${esc(label(j))}</span>
        <span class="kind">${j.kind === "collection" ? "playlist" : "song"} · ${j.format}</span>
        <span class="pill s-${j.status}">${j.status}</span>
      </div>
      ${j.status === "running" || j.status === "done" ? `<div class="prog ${indet ? "indet" : ""}"><i style="width:${pct}%"></i></div>` : ""}
      <div class="meta"><span>${count}${count ? " · " : ""}<span title="${esc(j.output)}">${esc(j.output.split(/[\\/]/).filter(Boolean).pop() || j.output)}</span></span>${action}</div>
      ${j.log.length ? `<details data-id="${j.id}" ${openLogs.has(j.id) ? "open" : ""}><summary>Log</summary><pre data-id="${j.id}">${esc(j.log.join("\n"))}</pre></details>` : ""}
    </div>`;
  }).join("");

  document.querySelectorAll("details[data-id]").forEach(d => d.addEventListener("toggle", () => {
    const id = +d.dataset.id; d.open ? openLogs.add(id) : openLogs.delete(id); }));
  document.querySelectorAll("pre[data-id]").forEach(p => {
    const s = scrolls[p.dataset.id]; p.scrollTop = (s === undefined || s === "bottom") ? p.scrollHeight : s; });
}

/* connected accounts */
let accts = [];
const SVC_CLASS = {spotify: "b-spotify", soundcloud: "b-soundcloud"};
function renderAccounts(){
  $("#accounts").innerHTML = accts.map(a => {
    const initial = esc((a.displayName || a.name || "?").trim().charAt(0).toUpperCase());
    if (a.connected){
      const avatar = a.avatarUrl ? `<img class="avatar" src="${esc(a.avatarUrl)}" alt="">` : `<span class="avatar">${initial}</span>`;
      const state = a.needsReconnect ? `<span class="dot warn"></span>Login needs renewing` : `<span class="dot on"></span>Connected${a.method === "token" ? " with token" : ""}`;
      const fix = !a.needsReconnect ? "" : a.browserLogin ? `<button class="small" data-browser="${a.service}">Log in again</button>`
        : a.method === "token" ? `<button class="small" data-token="${a.service}">Paste new token</button>`
        : a.loginConfigured ? `<a class="btn" href="/auth/${a.service}/login">Reconnect</a>` : `<button class="small" data-setup="${a.service}">Reconnect</button>`;
      return `<div class="acct">
        <div class="row"><span class="badge ${SVC_CLASS[a.service]}">${esc(a.name)}</span>
          <div class="who">${avatar}<div style="min-width:0"><b>${a.profileUrl ? `<a href="${esc(a.profileUrl)}" target="_blank" rel="noopener" style="color:inherit">${esc(a.displayName)}</a>` : esc(a.displayName)}</b><small>${state}</small></div></div></div>
        <div class="btns">${fix}${a.needsReconnect ? "" : `<button class="small" data-lib="${a.service}">Your library</button>`}
          <button class="ghost small" data-disc="${a.service}">Disconnect</button></div>
      </div>`;
    }
    // SoundCloud: log in through a browser window (works for downloads); token / API app are under "Other ways".
    const connect = a.browserLogin ? `<button class="small" data-browser="${a.service}">Log in with ${esc(a.name)}</button>`
      : a.loginConfigured ? `<a class="btn" href="/auth/${a.service}/login">Log in with ${esc(a.name)}</a>`
      : `<button class="small" data-setup="${a.service}">Log in with ${esc(a.name)}</button>`;
    const paste = a.tokenPaste ? `<button class="ghost small" data-token="${a.service}">Other ways</button>` : "";
    const change = a.loginConfigured && !a.browserLogin ? `<button class="ghost small" data-setup="${a.service}" title="Change the Client ID used to log in">Setup</button>` : "";
    const note = "Log in to download your private playlists and liked songs.";
    return `<div class="acct">
      <div class="row"><span class="badge ${SVC_CLASS[a.service]}">${esc(a.name)}</span>
        <div class="who"><span class="avatar">${initial}</span><div><b>Not connected</b><small><span class="dot"></span>Public links still work</small></div></div></div>
      <div class="note">${note}</div>
      <div class="btns">${connect}${paste}${change}</div>
    </div>`;
  }).join("");
  $("#accounts").querySelectorAll("[data-disc]").forEach(b => b.onclick = async () => {
    const a = accts.find(x => x.service === b.dataset.disc);
    if (!confirm(`Disconnect ${a.name}? The saved login is deleted from this computer.`)) return;
    const d = await (await fetch("/api/accounts/disconnect", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({service: a.service})})).json();
    accts = d.accounts; renderAccounts(); toast(a.name + " disconnected");
  });
  $("#accounts").querySelectorAll("[data-lib]").forEach(b => b.onclick = () => openLibrary(b.dataset.lib));
  $("#accounts").querySelectorAll("[data-token]").forEach(b => b.onclick = openToken);
  $("#accounts").querySelectorAll("[data-setup]").forEach(b => b.onclick = () => openSetup(b.dataset.setup));
  $("#accounts").querySelectorAll("[data-browser]").forEach(b => b.onclick = startBrowserLogin);
}

/* SoundCloud login through a real browser window (browser_login.py) */
let bwTimer = null;
function showBw(st){
  const running = st.state === "running";
  $("#bwMsg").textContent = st.message || "";
  $("#bwDisc").classList.toggle("running-spin", running);
  $("#bwErr").textContent = st.state === "error" ? "Couldn't log in." : "";
  $("#bwRetry").hidden = running || !st.available;
  $("#bwCancel").textContent = running ? "Cancel" : "Close";
}
async function startBrowserLogin(){
  $("#bwModal").classList.add("show");
  showBw({state: "running", message: "Opening a login window...", available: true});
  let st;
  try { st = await (await fetch("/api/accounts/browser-login", {method:"POST", headers:{"Content-Type":"application/json"}, body: "{}"})).json(); }
  catch { st = {state: "error", message: "The app isn't responding.", available: true}; }
  showBw(st); pollBrowserLogin(st);
}
function pollBrowserLogin(st){
  clearTimeout(bwTimer);
  if (st.state === "done"){
    $("#bwModal").classList.remove("show"); loadAccounts();
    toast("Connected SoundCloud" + (st.displayName ? " as " + st.displayName : "")); return;
  }
  if (st.state !== "running") return;   // keeps polling if the dialog is dismissed, so the card still updates
  bwTimer = setTimeout(async () => {
    try { const s = await (await fetch("/api/accounts/browser-login")).json(); showBw(s); pollBrowserLogin(s); }
    catch { pollBrowserLogin(st); }
  }, 1000);
}
$("#bwCancel").onclick = async () => {
  clearTimeout(bwTimer); $("#bwModal").classList.remove("show");
  await fetch("/api/accounts/browser-login", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({cancel: true})});
};
$("#bwRetry").onclick = startBrowserLogin;
$("#bwOther").onclick = () => { $("#bwCancel").onclick(); openToken(); };
$("#tokApp").onclick = () => { $("#tokModal").classList.remove("show"); openSetup("soundcloud"); };
function openToken(){
  $("#tokErr").textContent = ""; $("#tokInput").value = ""; $("#tokModal").classList.add("show"); $("#tokInput").focus();
}
async function loadAccounts(){
  try {
    const r = await fetch("/api/accounts"); const d = await r.json();
    if (!d.accounts) throw new Error(d.error || r.status);
    accts = d.accounts; renderAccounts();
  } catch (e) {
    $("#accounts").innerHTML = `<div class="acct"><div class="note">Couldn't load your Spotify / SoundCloud accounts (${esc(e.message || e)}). Restart the app with <code>python app.py</code> and refresh; the terminal shows the details.</div></div>`;
  }
}

/* one-time login setup, done in the app instead of editing .env */
let setupSvc = "";
const SETUP_STEPS = {
  spotify: uri => `<ol>
    <li>Open the <a href="https://developer.spotify.com/dashboard" target="_blank" rel="noopener">Spotify developer dashboard</a>, log in and click <b>Create app</b> (any name and description).</li>
    <li>Under <b>Redirect URIs</b> add this address exactly, and tick <b>Web API</b>:
      <div class="copy"><code>${esc(uri)}</code><button class="ghost small" type="button" data-copy="${esc(uri)}">Copy</button></div></li>
    <li>Save, open the app's <b>Settings</b> and paste its <b>Client ID</b> below.</li></ol>`,
  soundcloud: uri => `<ol>
    <li>Open <a href="https://soundcloud.com/you/apps" target="_blank" rel="noopener">soundcloud.com/you/apps</a> and register an app. (SoundCloud doesn't always approve new apps; if you can't get one, use a token instead.)</li>
    <li>Set its <b>Redirect URI</b> to:
      <div class="copy"><code>${esc(uri)}</code><button class="ghost small" type="button" data-copy="${esc(uri)}">Copy</button></div></li>
    <li>Paste the app's <b>Client ID</b> and <b>Client Secret</b> below.</li></ol>`,
};
function openSetup(service){
  const a = accts.find(x => x.service === service); setupSvc = service;
  $("#setupTitle").textContent = `Set up ${a.name} login`;
  $("#setupSteps").innerHTML = SETUP_STEPS[service](a.redirectUri);
  $("#setupSteps").querySelectorAll("[data-copy]").forEach(b => b.onclick = async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; } catch { toast("Select the address and copy it"); }
  });
  $("#setupSecretRow").style.display = a.needsSecret ? "" : "none";
  $("#setupAlt").style.display = a.tokenPaste ? "" : "none";
  $("#setupId").value = ""; $("#setupSecret").value = ""; $("#setupErr").textContent = "";
  $("#setupModal").classList.add("show"); $("#setupId").focus();
}
async function saveSetup(){
  const clientId = $("#setupId").value.trim(), clientSecret = $("#setupSecret").value.trim();
  if (!clientId){ $("#setupId").focus(); return; }
  const d = await (await fetch("/api/accounts/setup", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({service: setupSvc, clientId, clientSecret})})).json();
  if (!d.ok){ $("#setupErr").textContent = d.error; return; }
  location.href = `/auth/${setupSvc}/login`;
}
$("#setupSave").onclick = saveSetup;
[$("#setupId"), $("#setupSecret")].forEach(i => i.addEventListener("keydown", e => { if (e.key === "Enter"){ e.preventDefault(); saveSetup(); } }));
$("#setupAlt").onclick = () => { $("#setupModal").classList.remove("show"); openToken(); };
async function saveToken(){
  const token = $("#tokInput").value.trim(); if (!token){ $("#tokInput").focus(); return; }
  $("#tokSave").disabled = true; $("#tokErr").textContent = "Checking...";
  try {
    const d = await (await fetch("/api/accounts/token", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({service: "soundcloud", token})})).json();
    if (!d.ok){ $("#tokErr").textContent = d.error; return; }
    accts = d.accounts; renderAccounts(); $("#tokModal").classList.remove("show"); toast("Connected SoundCloud as " + d.displayName);
  } finally { $("#tokSave").disabled = false; }
}
$("#tokSave").onclick = saveToken;
$("#tokInput").addEventListener("keydown", e => { if (e.key === "Enter"){ e.preventDefault(); saveToken(); } });

/* library: playlists -> songs in a playlist */
let libItems = [], libSvc = "", libAcct = null;
let openList = null, tracks = [], picked = new Set(), lastClick = -1, trackReq = 0;
const fmtDur = sec => sec ? `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}` : "";
const filterText = () => $("#libFilter").value.trim().toLowerCase();

function showLists(){
  openList = null; trackReq++;
  $("#libBack").hidden = true; $("#pickFoot").hidden = true; $("#libFoot").hidden = false;
  $("#libTitle").textContent = `Your ${libAcct.name} library`; $("#libSub").textContent = libAcct.displayName;
  $("#libFilter").placeholder = "Filter playlists"; $("#libFilter").value = ""; $("#libErr").textContent = "";
  renderLibrary();
}
function renderLibrary(){
  if (openList) return renderTracks();
  const q = filterText();
  const shown = libItems.map((it, i) => [it, i]).filter(([it]) => !q || it.name.toLowerCase().includes(q) || (it.owner || "").toLowerCase().includes(q));
  $("#libList").innerHTML = shown.map(([it, i]) => {
    const thumb = it.image ? `<img class="thumb" src="${esc(it.image)}" alt="" loading="lazy">` : `<span class="thumb ${it.kind === "liked" ? "liked" : ""}"></span>`;
    const bits = [it.count != null ? `${it.count} track${it.count === 1 ? "" : "s"}` : "", it.owner ? "by " + esc(it.owner) : ""].filter(Boolean).join(" · ");
    return `<div class="lib open" data-open="${i}" title="Choose songs">${thumb}<div class="txt"><b>${esc(it.name)}</b><small>${bits}</small></div>
      <button class="ghost small" data-open="${i}">Choose songs</button>
      <button class="small ${watchedKey(it) ? "watching" : "ghost"}" data-watch="${i}" title="Check this playlist every ${watchState.intervalHours || 12} hours and download new songs automatically">${watchedKey(it) ? "Watching" : "Watch"}</button>
      <button class="small" data-all="${i}">Download all</button></div>`;
  }).join("") || `<div class="none">${libItems.length ? "No matches." : "Nothing here yet."}</div>`;
  $("#libList").querySelectorAll("[data-all]").forEach(b => b.onclick = e => {
    e.stopPropagation();
    const it = libItems[+b.dataset.all]; add([it.input], {[it.input]: it.name});
    b.textContent = "Added"; b.disabled = true;
  });
  $("#libList").querySelectorAll("[data-watch]").forEach(b => b.onclick = e => {
    e.stopPropagation(); toggleWatch(libItems[+b.dataset.watch]);
  });
  $("#libList").querySelectorAll(".lib[data-open], button[data-open]").forEach(el => el.onclick = e => {
    e.stopPropagation(); openTracks(libItems[+el.dataset.open]);
  });
}

async function openTracks(it){
  openList = it; tracks = []; picked = new Set(); lastClick = -1;
  const req = ++trackReq;
  $("#libBack").hidden = false; $("#libFoot").hidden = true; $("#pickFoot").hidden = false;
  $("#libTitle").textContent = it.name; $("#libSub").textContent = "Loading songs...";
  $("#libFilter").placeholder = "Filter songs"; $("#libFilter").value = ""; $("#libErr").textContent = "";
  $("#libList").innerHTML = `<div class="none">Loading songs...</div>`; updatePicks();
  try {
    const qs = new URLSearchParams({service: libSvc, kind: it.kind === "uploads" ? "uploads" : it.kind === "liked" ? "liked" : "playlist", id: it.id || ""});
    const d = await (await fetch("/api/library/tracks?" + qs)).json();
    if (req !== trackReq) return;              // user went back / opened another list meanwhile
    if (d.error){ $("#libErr").textContent = d.error; $("#libList").innerHTML = ""; $("#libSub").textContent = ""; return; }
    tracks = d.tracks;
    $("#libSub").textContent = `${tracks.length} song${tracks.length === 1 ? "" : "s"} · click to select, shift-click for a range`;
    renderTracks();
  } catch {
    if (req === trackReq){ $("#libErr").textContent = "Couldn't load the songs."; $("#libList").innerHTML = ""; }
  }
}
function visibleTracks(){
  const q = filterText();
  return tracks.map((t, i) => [t, i]).filter(([t]) => !q || t.name.toLowerCase().includes(q) || (t.artist || "").toLowerCase().includes(q));
}
function renderTracks(){
  const shown = visibleTracks();
  $("#libList").innerHTML = shown.map(([t, i]) => {
    const thumb = t.image ? `<img class="thumb" src="${esc(t.image)}" alt="" loading="lazy">` : `<span class="thumb"></span>`;
    return `<div class="trk ${picked.has(i) ? "sel" : ""}" data-t="${i}"><input type="checkbox" tabindex="-1" ${picked.has(i) ? "checked" : ""}>
      <span class="num">${i + 1}</span>${thumb}<div class="txt"><b>${esc(t.name)}</b><small>${esc(t.artist || "")}</small></div><span class="dur">${fmtDur(t.duration)}</span></div>`;
  }).join("") || `<div class="none">${tracks.length ? "No matches." : "No songs in here."}</div>`;
  $("#libList").querySelectorAll(".trk").forEach(el => el.onclick = e => {
    const i = +el.dataset.t, on = !picked.has(i);
    if (e.shiftKey && lastClick >= 0){
      // select / unselect everything between the last click and this one (among visible songs)
      const order = shown.map(([, j]) => j), a = order.indexOf(lastClick), b = order.indexOf(i);
      if (a >= 0 && b >= 0) order.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(j => on ? picked.add(j) : picked.delete(j));
    } else on ? picked.add(i) : picked.delete(i);
    lastClick = i; renderTracks();
  });
  updatePicks();
}
function updatePicks(){
  const shown = visibleTracks(), n = picked.size;
  const allOn = shown.length > 0 && shown.every(([, i]) => picked.has(i));
  $("#pickAll").checked = allOn; $("#pickAll").indeterminate = !allOn && shown.some(([, i]) => picked.has(i));
  $("#pickAllLabel").textContent = filterText() ? `Select ${shown.length} shown` : "Select all";
  $("#pickGo").disabled = !n;
  $("#pickGo").textContent = n ? `Download ${n} selected` : "Download selected";
}
$("#pickAll").onchange = () => {
  const shown = visibleTracks(), on = $("#pickAll").checked;
  shown.forEach(([, i]) => on ? picked.add(i) : picked.delete(i)); renderTracks();
};
$("#pickGo").onclick = async () => {
  const chosen = [...picked].sort((a, b) => a - b).map(i => tracks[i]);
  const titles = Object.fromEntries(chosen.map(t => [t.input, t.artist ? `${t.artist} - ${t.name}` : t.name]));
  await add(chosen.map(t => t.input), titles, openList.name);
  picked = new Set(); renderTracks();
};
$("#pickWhole").onclick = () => { add([openList.input], {[openList.input]: openList.name}); };
$("#libBack").onclick = showLists;

async function openLibrary(service){
  libSvc = service; libAcct = accts.find(x => x.service === service); libItems = [];
  loadWatches();
  showLists();
  $("#libList").innerHTML = `<div class="none">Loading...</div>`;
  $("#libModal").classList.add("show");
  try {
    const d = await (await fetch("/api/library?service=" + service)).json();
    if (d.error){ $("#libErr").textContent = d.error; $("#libList").innerHTML = ""; loadAccounts(); return; }
    libItems = d.items; if (!openList) renderLibrary();
  } catch { $("#libErr").textContent = "Couldn't load your library."; $("#libList").innerHTML = ""; }
}
$("#libFilter").addEventListener("input", renderLibrary);

/* coming back from a login page */
(() => {
  const p = new URLSearchParams(location.search);
  if (p.has("connected")) toast(`Connected ${p.get("connected") === "spotify" ? "Spotify" : "SoundCloud"}${p.get("as") ? " as " + p.get("as") : ""}`);
  if (p.has("auth_error")) toast("Couldn't connect: " + p.get("auth_error"), 7000);
  if (p.has("connected") || p.has("auth_error")) history.replaceState(null, "", "/");
})();
loadAccounts();

/* watched playlists: checked on a schedule, new songs queued automatically (watcher.py) */
let watchState = {watches: [], intervalHours: 12, choices: [], autostart: {}}, watchSig = "";
const openFails = new Set();
const watchedKey = it => watchState.watches.find(w => w.service === libSvc && w.input === it.input);
function ago(t){
  if (!t) return "never";
  const s = Math.round(Date.now() / 1000 - t), a = Math.abs(s);
  const txt = a < 90 ? "a minute" : a < 5400 ? Math.round(a / 60) + " min" : a < 129600 ? Math.round(a / 3600) + " h" : Math.round(a / 86400) + " days";
  return s >= 0 ? txt + " ago" : "in " + txt;
}
async function watchPost(path, body){
  const d = await (await fetch(path, {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json();
  if (d.error){ toast(d.error, 5000); return; }
  watchState = d; renderWatches(true); if ($("#libModal").classList.contains("show") && !openList) renderLibrary();
}
async function toggleWatch(it){
  const w = watchedKey(it);
  if (w){
    if (!confirm(`Stop watching "${it.name}"? Songs already downloaded stay where they are.`)) return;
    await watchPost("/api/watches/remove", {id: w.id}); toast(`Stopped watching ${it.name}`); return;
  }
  await watchPost("/api/watches", {service: libSvc, kind: it.kind, listId: it.id || "", input: it.input, name: it.name,
    format: $("#format").value, output: outDir, split: $("#split").checked});
  toast(`Watching ${it.name}: songs you don't have yet will download now, then new ones every ${watchState.intervalHours} h`, 5000);
  setTimeout(() => { loadWatches(); refresh(); }, 1500);   // show the first check's result straight away
}
async function loadWatches(){
  try { watchState = await (await fetch("/api/watches")).json(); renderWatches(false); } catch {}
}
function renderWatches(force){
  const sig = JSON.stringify(watchState) + Math.floor(Date.now() / 60000);   // re-render at least each minute for "x min ago"
  if (!force && sig === watchSig) return; watchSig = sig;
  const ws = watchState.watches || [];
  $("#watchBox").hidden = !ws.length;
  const sel = $("#watchEvery");
  if (document.activeElement !== sel){
    sel.innerHTML = (watchState.choices || []).map(h => `<option value="${h}">${h === 168 ? "week" : h + (h === 1 ? " hour" : " hours")}</option>`).join("");
    sel.value = String(watchState.intervalHours);
  }
  const auto = watchState.autostart || {};
  $("#autoStart").checked = !!auto.enabled;
  $("#autoStartLabel").textContent = `Start this app in the background when I log in${auto.system === "Windows" ? " to Windows" : ""}, so new songs download even when this page is closed`;
  $("#watchList").innerHTML = ws.map(w => {
    const bits = [`${w.songs} song${w.songs === 1 ? "" : "s"} seen`, w.downloaded ? `${w.downloaded} downloaded` : "",
      w.pending ? `${w.pending} waiting` : "", w.failed.length ? `${w.failed.length} failed` : "",
      w.checking ? "checking now..." : w.last_checked ? `checked ${ago(w.last_checked)}` : "",
      w.checking ? "" : (w.next_check || 0) * 1000 <= Date.now() ? "checking soon" : `next ${ago(w.next_check)}`].filter(Boolean).join(" · ");
    const fails = w.failed.length ? `<details data-w="${w.id}" ${openFails.has(w.id) ? "open" : ""}><summary>${w.failed.length} song${w.failed.length === 1 ? "" : "s"} didn't download. These aren't retried automatically.</summary>
      <ul>${w.failed.map(f => `<li>${esc(f.title || f.song)}${f.status === "cancelled" ? " (cancelled)" : ""}</li>`).join("")}</ul></details>` : "";
    return `<div class="watch">
      <div class="row"><span class="badge b-${w.service}">${w.service}</span><span class="title" title="Saving to ${esc(w.output)}">${esc(w.name)}</span>
        <div class="btns"><button class="ghost small" data-wcheck="${w.id}" ${w.checking ? "disabled" : ""}>Check now</button>
        ${w.failed.length ? `<button class="ghost small" data-wretry="${w.id}">Retry failed (${w.failed.length})</button>` : ""}
        <button class="ghost small" data-wstop="${w.id}">Stop</button></div></div>
      <div class="meta"><span>${bits}${w.last_new ? ` · last check found ${w.last_new} new` : ""}</span></div>
      ${w.last_error ? `<div class="werr">Last check failed: ${esc(w.last_error)}. Trying again ${ago(w.next_check)}.</div>` : ""}
      ${fails}</div>`;
  }).join("");
  $("#watchList").querySelectorAll("details[data-w]").forEach(d => d.addEventListener("toggle", () => {
    d.open ? openFails.add(+d.dataset.w) : openFails.delete(+d.dataset.w); }));
  $("#watchList").querySelectorAll("[data-wcheck]").forEach(b => b.onclick = () => {
    watchPost("/api/watches/check", {id: +b.dataset.wcheck}); toast("Checking for new songs...");
    setTimeout(() => { loadWatches(); refresh(); }, 1500);
  });
  $("#watchList").querySelectorAll("[data-wretry]").forEach(b => b.onclick = () => { watchPost("/api/watches/retry", {id: +b.dataset.wretry}); toast("Trying the failed songs again"); });
  $("#watchList").querySelectorAll("[data-wstop]").forEach(b => b.onclick = () => {
    const w = ws.find(x => x.id === +b.dataset.wstop);
    if (confirm(`Stop watching "${w.name}"? Songs already downloaded stay where they are.`)) watchPost("/api/watches/remove", {id: w.id});
  });
}
$("#watchEvery").onchange = () => { watchPost("/api/watches/interval", {hours: +$("#watchEvery").value}); toast("Saved"); };
$("#autoStart").onchange = () => watchPost("/api/autostart", {enabled: $("#autoStart").checked});
loadWatches(); setInterval(loadWatches, 5000);

async function refresh(){
  try { render(await (await fetch("/api/state")).json()); }
  catch { $("#stats").textContent = "App not running. Start it with: python app.py"; }
}
refresh(); setInterval(refresh, 1000);
</script>
</body>
</html>
"""


class Server(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second copy share the port with an old one that's still
    # running, so the browser keeps talking to the old version. Fail loudly instead.
    allow_reuse_address = platform.system() != "Windows"


def already_running(url: str) -> bool:
    """Is a copy of this app already answering at `url`?"""
    from urllib.request import urlopen  # noqa: PLC0415
    try:
        with urlopen(url + "/api/watches", timeout=3) as resp:
            return "watches" in json.loads(resp.read() or b"{}")
    except Exception:  # noqa: BLE001
        return False


def main() -> None:
    # --background: started at login (see autostart.py). No browser tab; output goes to a log file.
    background = "--background" in sys.argv[1:]
    if background or sys.stdout is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        logf = open(config.DATA_DIR / "app.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stderr = logf
        print(f"\n=== started {time.strftime('%Y-%m-%d %H:%M:%S')} (background) ===")
    store.connect()
    url = config.base_url()
    try:
        server = Server((HOST, PORT), Handler)
    except OSError as exc:
        if already_running(url):
            # Typically: it was started in the background at login. Just show it.
            print(f"Drop & Download is already running at {url}")
            if not background:
                webbrowser.open(url)
            return
        print(f"! Can't start on port {PORT}: {exc}")
        print(f"  Another program is using port {PORT}. Close it, or set MUSICDL_PORT in .env")
        print("  to use a different port.")
        sys.exit(1)
    load_jobs()
    threading.Thread(target=worker, daemon=True).start()
    watcher.start(lambda items, titles, folder, fmt, output, split:
                  queue_items(items, titles, folder, fmt, output, split)[0])
    print(f"Drop & Download running at {url}  (Ctrl+C to stop)")
    print(f"Saved data: {config.DB_PATH}")
    for a in accounts.status():
        state = (f"connected as {a['displayName']}" if a["connected"]
                 else "ready to log in" if a["loginConfigured"] or a.get("browserLogin")
                 else "login needs a one-time setup (see the app)")
        print(f"{a['name']}: {state}")
    watching = len(store.list_watches())
    if watching:
        print(f"Watching {watching} playlist{'s' if watching != 1 else ''} for new songs "
              f"(every {watcher.interval_hours():g} hours)")
    if not background:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        store.close()


if __name__ == "__main__":
    main()

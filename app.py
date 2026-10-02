#!/usr/bin/env python3
"""
app.py - drag-and-drop web UI for musicdl.py

Run:   python app.py            (opens http://127.0.0.1:8765 in your browser)
Needs: musicdl.py in the same folder, plus `pip install spotdl scdl` and ffmpeg.

Drag tracks/playlists from the Spotify app, a browser tab, or SoundCloud onto the page,
drop a .txt file of links, or paste links / "Artist - Title" searches into the box.
"""

from __future__ import annotations

import itertools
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
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import musicdl  # noqa: E402

HOST, PORT = "127.0.0.1", 8765
DEFAULT_OUT = str(Path.home() / "Music" / "musicdl")
LOG_LIMIT = 500

jobs: dict[int, dict] = {}
jobs_lock = threading.Lock()
work: "queue.Queue[int]" = queue.Queue()
ids = itertools.count(1)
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


def worker() -> None:
    while True:
        jid = work.get()
        with jobs_lock:
            job = jobs.get(jid)
            if not job or job["status"] == "cancelled":
                continue
            job["status"] = "running"
            job["started"] = time.time()

        def log(line: str, job=job) -> None:
            with jobs_lock:
                job["log"].append(line)
                del job["log"][:-LOG_LIMIT]
                if DONE_RE.search(line.strip()):
                    job["done"] += 1
                m = TOTAL_RE.search(line)
                if m:
                    job["total"] = int(m.group(1))

        j = musicdl.classify(job["input"])
        out = Path(job["output"]).expanduser().resolve()
        try:
            if j.source in {"spotify", "search"}:
                cmd = get_tool("spotdl")
                ok = bool(cmd) and musicdl.download_spotify(
                    j, cmd, out, job["format"], "320k", 4, log=log, split=job["split"])
                if not cmd:
                    log("! spotdl is not installed. Run: pip install spotdl")
            else:
                cmd = get_tool("scdl")
                ok = bool(cmd) and musicdl.download_soundcloud(
                    j, cmd, out, job["format"], log=log, split=job["split"])
                if not cmd:
                    log("! scdl is not installed. Run: pip install scdl")
        except Exception as exc:  # noqa: BLE001
            log(f"! {exc}")
            ok = False

        with jobs_lock:
            job["status"] = "done" if ok else "failed"
            job["finished"] = time.time()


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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # keep the terminal quiet
        pass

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

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/browse":
            self._json(browse(parse_qs(url.query).get("path", [None])[0]))
        elif self.path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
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

    def do_POST(self):
        body = self._body()
        if self.path == "/api/jobs":
            items = [str(i).strip() for i in body.get("items", []) if str(i).strip()]
            fmt = body.get("format", "mp3")
            if fmt not in {"mp3", "flac", "m4a", "opus", "ogg", "wav"}:
                fmt = "mp3"
            output = body.get("output") or DEFAULT_OUT
            split = bool(body.get("split", False))
            added = []
            with jobs_lock:
                active = {j["input"] for j in jobs.values() if j["status"] in {"queued", "running"}}
                for item in dict.fromkeys(items):
                    if item in active:
                        continue
                    c = musicdl.classify(item)
                    jid = next(ids)
                    jobs[jid] = {
                        "id": jid, "input": item, "source": c.source, "kind": c.kind,
                        "format": fmt, "output": output, "split": split, "status": "queued",
                        "done": 0, "total": None, "log": [],
                        "added": time.time(), "started": None, "finished": None,
                    }
                    added.append(jid)
            for jid in added:
                work.put(jid)
            self._json({"added": added})
        elif self.path == "/api/cancel":
            with jobs_lock:
                j = jobs.get(int(body.get("id", 0)))
                if j and j["status"] == "queued":
                    j["status"] = "cancelled"
            self._json({"ok": True})
        elif self.path == "/api/retry":
            with jobs_lock:
                j = jobs.get(int(body.get("id", 0)))
                if j and j["status"] in {"failed", "cancelled"}:
                    j.update(status="queued", done=0, total=None, log=[], started=None, finished=None)
                    work.put(j["id"])
            self._json({"ok": True})
        elif self.path == "/api/clear":
            with jobs_lock:
                for jid in [k for k, v in jobs.items() if v["status"] in {"done", "failed", "cancelled"}]:
                    del jobs[jid]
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
<div class="toast" id="toast"></div>

<script>
const $ = s => document.querySelector(s);
const LINK_RE = /(https?:\/\/(?:open\.spotify\.com|(?:www\.|m\.|on\.)?soundcloud\.com)\/[^\s"'<>]+|spotify:(?:track|album|playlist|artist):[A-Za-z0-9]+)/gi;
const openLogs = new Set();
let firstState = true;

function toast(msg){
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2200);
}
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

function extract(text, allowSearch){
  const links = [...new Set((text.match(LINK_RE) || []).map(s => s.replace(/[),.]+$/, "")))];
  if (links.length || !allowSearch) return links;
  return text.split(/\n|;/).map(s => s.trim()).filter(Boolean);
}

async function add(items){
  if (!items.length){ toast("No Spotify or SoundCloud links found"); return; }
  const r = await fetch("/api/jobs", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({items, format: $("#format").value, output: outDir, split: $("#split").checked})});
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
  if ($("#modal").classList.contains("show")) return;
  const dt = e.dataTransfer; let text = "";
  for (const f of dt.files || []) if (/\.(txt|csv|m3u8?)$/i.test(f.name) || f.type.startsWith("text")) text += "\n" + await f.text();
  text += "\n" + (dt.getData("text/uri-list") || "") + "\n" + (dt.getData("text/plain") || "") + "\n" + (dt.getData("text/html") || "");
  add(extract(text, false));
});
$("#drop").addEventListener("click", () => $("#text").focus());
document.addEventListener("paste", e => {
  if (document.activeElement === $("#text") || document.activeElement === $("#newName")) return;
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
document.addEventListener("keydown", e => { if (e.key === "Escape") $("#modal").classList.remove("show"); });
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

async function refresh(){
  try { render(await (await fetch("/api/state")).json()); }
  catch { $("#stats").textContent = "App not running. Start it with: python app.py"; }
}
refresh(); setInterval(refresh, 1000);
</script>
</body>
</html>
"""


def main() -> None:
    threading.Thread(target=worker, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    print(f"Drop & Download running at {url}  (Ctrl+C to stop)")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()

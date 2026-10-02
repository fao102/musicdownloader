#!/usr/bin/env python3
"""
musicdl.py - one command for Spotify and SoundCloud downloads.

Routes each input to the right engine:
  * Spotify links (track / album / playlist / artist) and plain search terms -> spotDL
    (spotDL reads Spotify metadata, finds the matching audio on YouTube Music,
     downloads it and tags it with the Spotify metadata + cover art)
  * SoundCloud links (track / set / user) -> scdl

Works the same whether you give it a single song or a whole playlist.

Setup:
  pip install spotdl scdl
  spotdl --download-ffmpeg        # or install ffmpeg yourself and put it on PATH

Usage:
  python musicdl.py <url-or-search> [<url-or-search> ...]
  python musicdl.py -i links.txt            # one link/search per line, # for comments
  python musicdl.py "Artist - Song name"    # search (via spotDL)
  python musicdl.py URL -o ~/Music -f flac
  python musicdl.py spotify:saved           # your Liked Songs (connect Spotify in the app first)

Already-downloaded songs are skipped on re-runs (archive files kept in the output folder).
Accounts connected in the web app (app.py) are used automatically; pass --no-account to skip.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# --------------------------------------------------------------------------- #
# Link classification
# --------------------------------------------------------------------------- #

SPOTIFY_URL = re.compile(
    r"(?:https?://)?open\.spotify\.com/(?:intl-[a-z]{2}/)?"
    r"(track|album|playlist|artist)/([A-Za-z0-9]+)"
)
SPOTIFY_URI = re.compile(r"spotify:(track|album|playlist|artist):([A-Za-z0-9]+)")
SPOTIFY_SAVED = re.compile(r"^spotify:(?:saved|liked)$", re.I)   # your Liked Songs (needs login)
SOUNDCLOUD_URL = re.compile(
    r"(?:https?://)?(?:www\.|m\.|on\.)?soundcloud\.com/[^\s]+", re.I
)


@dataclass
class Job:
    raw: str
    source: str        # "spotify" | "soundcloud" | "search"
    kind: str          # "track" | "collection"
    clean: str         # normalised URL / query passed to the engine


def classify(item: str) -> Job:
    item = item.strip()

    if SPOTIFY_SAVED.match(item):
        return Job(item, "spotify", "collection", "saved")

    m = SPOTIFY_URL.search(item) or SPOTIFY_URI.search(item)
    if m:
        typ, sid = m.group(1), m.group(2)
        url = f"https://open.spotify.com/{typ}/{sid}"
        return Job(item, "spotify", "track" if typ == "track" else "collection", url)

    if SOUNDCLOUD_URL.search(item):
        url = item.split("?")[0].rstrip("/")
        if not url.startswith("http"):
            url = "https://" + url
        path = re.sub(r"^https?://[^/]+/", "", url)
        parts = [p for p in path.split("/") if p]
        # soundcloud.com/user/sets/name -> playlist; soundcloud.com/user -> whole profile;
        # soundcloud.com/user/track -> single track; on.soundcloud.com/xyz -> short link (let scdl resolve)
        if "on.soundcloud.com" in url:
            kind = "track"
        elif "sets" in parts or len(parts) == 1 or (len(parts) == 2 and parts[1] in
                                                    {"tracks", "likes", "reposts", "albums", "sets"}):
            kind = "collection"
        else:
            kind = "track"
        return Job(item, "soundcloud", kind, url)

    # Anything else is treated as a song search ("Artist - Title")
    return Job(item, "search", "track", item)


# --------------------------------------------------------------------------- #
# Engine helpers
# --------------------------------------------------------------------------- #

def find_cmd(name: str) -> list[str] | None:
    """Return a runnable command for a CLI tool, via PATH or `python -m`."""
    exe = shutil.which(name)
    if exe:
        return [exe]
    probe = subprocess.run([sys.executable, "-m", name, "--help"],
                           capture_output=True, text=True)
    if probe.returncode == 0:
        return [sys.executable, "-m", name]
    return None


def find_ffmpeg() -> str | None:
    """Find ffmpeg on PATH or in spotDL's own folder (where `spotdl --download-ffmpeg` puts it).
    If it's only in spotDL's folder, add that folder to PATH so scdl can use it too."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    spot_dir = Path.home() / ".spotdl"
    for name in ("ffmpeg.exe", "ffmpeg"):
        candidate = spot_dir / name
        if candidate.is_file():
            os.environ["PATH"] = str(spot_dir) + os.pathsep + os.environ.get("PATH", "")
            return str(candidate)
    return None


SECRET_FLAGS = {"--auth-token", "--client-secret"}


def redact(cmd: list[str]) -> list[str]:
    """Hide tokens/secrets so they never show up in logs."""
    return [("***" if i and cmd[i - 1] in SECRET_FLAGS else c) for i, c in enumerate(cmd)]


def run(cmd: list[str], log=None) -> bool:
    """Run a command. With `log`, stream its output line by line to that callback."""
    shown = "  $ " + " ".join(f'"{c}"' if " " in c else c for c in redact(cmd))
    (log or print)(shown)
    try:
        if log is None:
            return subprocess.run(cmd).returncode == 0
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                log(line)
        return proc.wait() == 0
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001
        (log or print)(f"  ! failed to start: {exc}")
        return False


def download_spotify(job: Job, spotdl: list[str], out: Path, fmt: str,
                     bitrate: str, threads: int, log=None, split: bool = True,
                     auth_token: str | None = None) -> bool:
    folder = out / "Spotify" if split else out
    folder.mkdir(parents=True, exist_ok=True)

    # Playlists/albums get their own sub-folder; single tracks go straight in.
    if job.kind == "collection":
        template = str(folder / "{list-name}" / "{artists} - {title}.{output-ext}")
    else:
        template = str(folder / "{artists} - {title}.{output-ext}")

    cmd = spotdl + [
        "download", job.clean,
        "--output", template,
        "--format", fmt,
        "--overwrite", "skip",
        "--threads", str(threads),
        "--archive", str(folder / ".spotdl-archive.txt"),
    ]
    if fmt in {"mp3", "m4a", "opus", "ogg"} and bitrate:
        cmd += ["--bitrate", bitrate]
    client_id, client_secret = os.environ.get("SPOTIFY_CLIENT_ID"), os.environ.get("SPOTIFY_CLIENT_SECRET")
    if client_id and client_secret:
        cmd += ["--client-id", client_id, "--client-secret", client_secret]
    if auth_token:
        # A connected account: private playlists and Liked Songs ("saved") become available.
        cmd += ["--user-auth", "--auth-token", auth_token]
    elif job.clean == "saved":
        (log or print)("! Liked Songs needs your Spotify account. Connect it in the app first.")
        return False
    return run(cmd, log)


def download_soundcloud(job: Job, scdl: list[str], out: Path, fmt: str, log=None, split: bool = True,
                        auth_token: str | None = None) -> bool:
    folder = out / "SoundCloud" if split else out
    folder.mkdir(parents=True, exist_ok=True)

    cmd = scdl + [
        "-l", job.clean,
        "--path", str(folder),
        "-c",                                            # skip files that already exist
        "--download-archive", str(folder / ".scdl-archive.txt"),
    ]
    # A bare profile URL needs a mode, otherwise scdl doesn't know what to grab.
    path = re.sub(r"^https?://[^/]+/", "", job.clean)
    parts = [p for p in path.split("/") if p]
    if len(parts) == 1:
        cmd.append("-t")                                 # the user's uploaded tracks
    if fmt == "mp3":
        cmd.append("--onlymp3")
    elif fmt == "flac":
        cmd.append("--flac")
    if auth_token:
        cmd += ["--auth-token", auth_token]              # your private tracks / likes
    return run(cmd, log)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def account_tokens() -> dict[str, str | None]:
    """Tokens for the accounts connected in the web app (refreshed if needed). Empty if none."""
    try:
        import accounts  # noqa: PLC0415 - optional; keeps this file usable on its own
    except ImportError:
        return {}
    return accounts.tokens_for_downloads(log=print)


def read_inputs(args: argparse.Namespace) -> list[str]:
    items = list(args.items)
    if args.input:
        for line in Path(args.input).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                items.append(line)
    # de-duplicate, keep order
    seen, unique = set(), []
    for i in items:
        if i not in seen:
            seen.add(i)
            unique.append(i)
    return unique


def main() -> int:
    p = argparse.ArgumentParser(description="Download songs or playlists from Spotify and SoundCloud.")
    p.add_argument("items", nargs="*", help="Spotify/SoundCloud URLs or 'Artist - Title' searches")
    p.add_argument("-i", "--input", help="text file with one URL/search per line")
    p.add_argument("-o", "--output", default="downloads", help="output folder (default: ./downloads)")
    p.add_argument("-f", "--format", default="mp3",
                   choices=["mp3", "flac", "m4a", "opus", "ogg", "wav"], help="audio format (default: mp3)")
    p.add_argument("-b", "--bitrate", default="320k", help="bitrate for lossy formats (default: 320k)")
    p.add_argument("-t", "--threads", type=int, default=4, help="parallel downloads for spotDL (default: 4)")
    p.add_argument("--no-account", action="store_true",
                   help="don't use the Spotify/SoundCloud accounts connected in the web app")
    args = p.parse_args()

    try:
        import config  # noqa: F401, PLC0415 - loads .env (Spotify API keys etc.) when present
    except ImportError:
        pass

    items = read_inputs(args)
    if not items:
        p.print_help()
        return 1

    if not find_ffmpeg():
        print("! ffmpeg not found on PATH. Run `spotdl --download-ffmpeg` or install ffmpeg.\n")

    jobs = [classify(i) for i in items]
    need_spotdl = any(j.source in {"spotify", "search"} for j in jobs)
    need_scdl = any(j.source == "soundcloud" for j in jobs)

    spotdl = find_cmd("spotdl") if need_spotdl else None
    scdl = find_cmd("scdl") if need_scdl else None
    if need_spotdl and not spotdl:
        print("! spotdl is not installed: pip install spotdl")
    if need_scdl and not scdl:
        print("! scdl is not installed: pip install scdl")

    tokens = {} if args.no_account else account_tokens()
    out = Path(args.output).expanduser().resolve()
    results: list[tuple[Job, bool]] = []

    for n, job in enumerate(jobs, 1):
        label = f"{job.source} {job.kind}"
        print(f"\n[{n}/{len(jobs)}] {label}: {job.raw}")
        if job.source in {"spotify", "search"}:
            ok = bool(spotdl) and download_spotify(job, spotdl, out, args.format, args.bitrate, args.threads,
                                                   auth_token=tokens.get("spotify"))
        else:
            ok = bool(scdl) and download_soundcloud(job, scdl, out, args.format,
                                                    auth_token=tokens.get("soundcloud"))
        results.append((job, ok))

    print("\n" + "=" * 60)
    done = sum(ok for _, ok in results)
    print(f"Finished: {done}/{len(results)} succeeded  ->  {out}")
    for job, ok in results:
        if not ok:
            print(f"  FAILED: {job.raw}")
    return 0 if done == len(results) else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(130)

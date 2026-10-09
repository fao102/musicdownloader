# Drop & Download

A local drag-and-drop app for downloading songs and playlists from Spotify and SoundCloud.
Drop a single track or a whole playlist, pick a folder, and watch it download.

Built on top of [spotDL](https://github.com/spotDL/spotify-downloader) (Spotify links and searches)
and [scdl](https://github.com/scdl-org/scdl) (SoundCloud links).

## Quick start with Docker (easiest)

All you need is [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Windows / macOS)
or Docker Engine (Linux). Python, Node, ffmpeg and everything else are inside the container.

```bash
git clone <your-repo-url>
cd <repo-folder>
docker compose up -d
```

Open **http://127.0.0.1:8765**. The first start builds the image (a few minutes); later starts are instant.

- **Your music** is saved in the `music` folder next to `docker-compose.yml`. To use another folder,
  create a `.env` file there with `MUSIC_DIR=/path/to/your/Music` (Windows: `MUSIC_DIR=C:/Users/you/Music`).
- **Logins, the queue and watched playlists** live in a Docker volume, so they survive restarts,
  rebuilds and updates.
- **It keeps running**: the container starts again whenever Docker starts, so watched playlists keep
  getting checked without the page open (no "start when I log in" needed).
- **SoundCloud**: there's no login window inside a container, so **Log in with SoundCloud** asks for your
  browser's `oauth_token` cookie instead (the dialog explains where to find it).
- **Spotify login** works as described below; the redirect URI is the same
  (`http://127.0.0.1:8765/auth/spotify/callback`). Keys can go in the same `.env` file.
- The **Open** folder button is hidden: open your `music` folder on your computer instead.

Settings you can put in `.env` (all optional):

| Setting | Default | What it does |
|---------|---------|--------------|
| `MUSIC_DIR` | `./music` | Where songs are saved on your computer |
| `MUSICDL_PORT` | `8765` | The port in the address you open |
| `PUID` / `PGID` | `1000` | Linux/macOS: the user that owns downloaded files (`id -u` / `id -g`) |
| `SPOTIFY_CLIENT_ID` etc. | | Same keys as in `.env.example` |

Useful commands: `docker compose logs -f` (see what it's doing), `docker compose down` (stop),
`git pull && docker compose up -d --build` (update).

By default the app is only reachable from the computer it runs on. To use it from other devices
on your network (e.g. on a home server), change the `ports` line in `docker-compose.yml` to
`"8765:8765"` and add `MUSICDL_ALLOWED_HOSTS=<server-ip>:8765` to `.env`. Anyone on your network
can then use it, so only do this on a network you trust.

## Setup (without Docker)

Requires Python 3.9+ and Node.js 18+ (for building the React frontend).

```bash
git clone <your-repo-url>
cd <repo-folder>
python -m venv .venv
# Windows: .venv\Scripts\activate    Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
npm --prefix frontend install
npm --prefix frontend run build
spotdl --download-ffmpeg
spotdl --download-deno
```

Optional: copy `.env.example` to `.env` and add your own Spotify API keys
(recommended for large playlists, and needed to log in with Spotify).

## Use it

**Web app**

```bash
python app.py
```

Opens at http://127.0.0.1:8765. The FastAPI backend serves the built React app from the same origin.
Drag links in from the Spotify app, a browser tab or SoundCloud,
drop a `.txt` file of links, or paste links / "Artist - Title" searches.
Use **Change folder** to pick an existing folder or create a new one.

**Frontend development**

Run `python app.py` from the project root, then in a second terminal run:

```bash
npm --prefix frontend run dev
```

Open http://127.0.0.1:5173. Vite proxies API and OAuth requests to FastAPI. For normal use,
build the frontend once with `npm --prefix frontend run build`, then `python app.py` serves everything.

**Command line**

```bash
python musicdl.py <link-or-search> [<link-or-search> ...]
python musicdl.py -i links.txt -o ~/Music -f flac
```

Re-running the same playlist only downloads tracks you don't already have.

## Connect your accounts

Connecting lets you download **your own** private playlists and liked songs, and browse them
from **Your library** instead of copying links. Public links work without connecting.

In **Your library**, each playlist (and Liked Songs / Likes) has **Download all**, or
**Choose songs** to open it and tick just the tracks you want (shift-click selects a range,
the filter box narrows long lists). Picked songs are saved into a folder named after the playlist.

Click **Log in with Spotify** (or SoundCloud) at the top of the page. The first time, the app
walks you through a one-time setup, because each service needs to know about your copy of the app:

**Spotify**

1. Create a free app at https://developer.spotify.com/dashboard (tick **Web API**).
2. Add the Redirect URI the setup box shows, normally `http://127.0.0.1:8765/auth/spotify/callback`.
3. Paste the app's Client ID into the setup box and click **Save and log in**. It's saved, so this
   is only needed once. (Setting `SPOTIFY_CLIENT_ID` in `.env` works too and takes priority.)

Spotify apps start in development mode, so only you (and up to a few users you add in the
dashboard) can log in. That's fine for a personal app.

**SoundCloud**

Click **Log in with SoundCloud**. A separate browser window (your installed Edge or Chrome)
opens on soundcloud.com; sign in as usual and it closes by itself. No API app or token needed.

- The window uses its own profile in the app's data folder, so your normal browser isn't touched.
  It remembers you, so logging in again later is usually instant.
- If SoundCloud stops accepting the login, the card shows **Login needs renewing** with a
  **Log in again** button. Until then, public tracks still download without it.
- Google sign-in may refuse to work in a window opened by another program. Use email/password,
  Apple or Facebook, or add a password to your SoundCloud account.
- Needs `pip install playwright` (included in `requirements.txt`).
- **Other ways** on the card: paste the `oauth_token` cookie yourself, or use a SoundCloud API app
  (`SOUNDCLOUD_CLIENT_ID` / `SOUNDCLOUD_CLIENT_SECRET`), although scdl often rejects API-app logins.

Logins stay connected across restarts; tokens are refreshed automatically. **Disconnect** deletes
the saved login. The command line uses connected accounts too (`--no-account` to skip), and
`python musicdl.py spotify:saved` downloads your Spotify Liked Songs.

## Watch playlists (automatic downloads)

In **Your library**, click **Watch** on a playlist (or Liked Songs / Likes). The app then:

1. Downloads every song in it you don't have yet, into a folder named after the playlist.
2. Checks it again every 12 hours (change it under **Watching** on the main page) and downloads
   only the songs that were added since.

Songs whose download **failed** are remembered and **not retried automatically**, so a song that
can't be found doesn't get attempted every 12 hours. They're listed under the playlist in
**Watching**; press **Retry failed** (or Retry on the download) when you want another go.
Songs you already have on disk are skipped by the downloaders, so nothing downloads twice.

Checks only happen while the app is running. Tick **Start this app in the background when I log
in** and it starts quietly at login (no window or browser tab; output goes to `~/.musicdl/app.log`),
so new songs download while you're away from the desk, as long as the computer is on. If it was
off at check time, the check runs as soon as the app starts. Opening `python app.py` while the
background copy is running just opens the page of the running one.

Private playlists need the account to stay connected; if a login needs renewing, the playlist
shows the error and is checked again hourly until you log in again.

## How it works

```
React UI ──HTTP──> FastAPI (`api.py`) ──> musicdl.py ──> spotDL / scdl (download + tag)
                         │   └──> accounts.py ──> Spotify / SoundCloud (OAuth login, your library)
                         └──────> store.py ────> ~/.musicdl/musicdl.db (SQLite)
```

| File          | Role                                                                    |
|---------------|-------------------------------------------------------------------------|
| `app.py`      | Backwards-compatible launcher for the local FastAPI server               |
| `api.py`      | FastAPI routes, download queue/worker, OAuth callbacks, and built UI host |
| `frontend/`   | React + Vite user interface                                              |
| `musicdl.py`  | Classifies links and runs spotDL / scdl (also the CLI)                  |
| `accounts.py` | OAuth 2 + PKCE login, token refresh, listing your playlists / likes     |
| `browser_login.py` | SoundCloud login window (Playwright) that captures the website login |
| `watcher.py`  | Re-checks watched playlists on a schedule and queues their new songs    |
| `autostart.py`| "Start in the background when I log in" (Windows / macOS / Linux)       |
| `Dockerfile`, `docker-compose.yml` | The container: app + ffmpeg + Deno, data volume, music folder |
| `store.py`    | SQLite persistence: `accounts` (logins), `jobs` (queue + history), `settings`, `watches` + `watch_songs` (watched playlists and every song seen, with its outcome) |
| `config.py`   | Reads settings from the environment / `.env`                            |

**Persistent data.** Everything the app needs to remember lives in one SQLite file,
`~/.musicdl/musicdl.db` (move it with `MUSICDL_DATA`). It's outside the project folder so it never
gets committed, and it's readable only by your user on Mac/Linux because it holds login tokens.
The download queue and history are kept there too, so they survive restarts, and downloads that
were cut off resume when the app starts again (tracks already downloaded are skipped). Your folder,
format and subfolder choices are remembered by the browser.

**Security.** The server only listens on `127.0.0.1`, rejects requests addressed to any other host
name, and only accepts JSON POSTs, so other websites can't drive it or read your library. Tokens are
never written to the job logs.

## Supported links

| Source     | Works with                                        |
|------------|---------------------------------------------------|
| Spotify    | tracks, albums, playlists, artists                |
| SoundCloud | tracks, sets (playlists), user profiles           |
| Search     | plain text like `Artist - Title` (via spotDL)     |
| Your likes | `spotify:saved`, `soundcloud.com/<you>/likes` (connect your account) |

## Notes

- Spotify audio is matched and downloaded from YouTube Music, then tagged with Spotify metadata.
- Private SoundCloud tracks need a connected account; Go+ tracks may still be unavailable.
- For personal use. Respect artists' rights and the terms of the services you download from.

## Troubleshooting

- **SoundCloud: "Error while reading config file ... scdl.cfg"** - scdl expects a settings file at
  `~/.config/scdl/scdl.cfg`. The app now creates it automatically before every SoundCloud download.
- **HTTP Error 403 / Forbidden** - on SoundCloud, the app automatically fetches a fresh SoundCloud
  client ID and retries once. If it still fails, update the downloaders
  (`pip install -U scdl spotdl yt-dlp curl_cffi`) and press **Retry**. If SoundCloud rejects your connected
  login (a 403 from `is_auth_token_valid` in the log), the app downloads without it instead; tokens
  from **Log in with SoundCloud** (the official API) often aren't accepted by scdl, so for private
  tracks connect with **Use a token** (your browser's `oauth_token` cookie). A SoundCloud token that has
  expired also causes 403s: disconnect and reconnect it. For Spotify songs (downloaded from YouTube),
  recent YouTube changes also need [Deno](https://deno.com) installed so yt-dlp can run YouTube's player code.

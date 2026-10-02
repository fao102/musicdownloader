# Drop & Download

A local drag-and-drop app for downloading songs and playlists from Spotify and SoundCloud.
Drop a single track or a whole playlist, pick a folder, and watch it download.

Built on top of [spotDL](https://github.com/spotDL/spotify-downloader) (Spotify links and searches)
and [scdl](https://github.com/scdl-org/scdl) (SoundCloud links).

## Setup

Requires Python 3.9+.

```bash
git clone <your-repo-url>
cd <repo-folder>
python -m venv .venv
# Windows: .venv\Scripts\activate    Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
spotdl --download-ffmpeg
```

Optional: copy `.env.example` to `.env` and add your own Spotify API keys
(recommended for large playlists, and needed to log in with Spotify).

## Use it

**Web app**

```bash
python app.py
```

Opens at http://127.0.0.1:8765. Drag links in from the Spotify app, a browser tab or SoundCloud,
drop a `.txt` file of links, or paste links / "Artist - Title" searches.
Use **Change folder** to pick an existing folder or create a new one.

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

- With a SoundCloud API app: register the Redirect URI `http://127.0.0.1:8765/auth/soundcloud/callback`,
  then click **Log in with SoundCloud** and paste its Client ID and Secret (or set them in `.env`).
- Without one (SoundCloud rarely approves new apps): click **Use a token** and paste the
  `oauth_token` cookie from soundcloud.com while logged in in your browser.

Logins stay connected across restarts; tokens are refreshed automatically. **Disconnect** deletes
the saved login. The command line uses connected accounts too (`--no-account` to skip), and
`python musicdl.py spotify:saved` downloads your Spotify Liked Songs.

## How it works

```
browser UI ──HTTP──> app.py ──> musicdl.py ──> spotDL / scdl (download + tag)
                       │   └──> accounts.py ──> Spotify / SoundCloud (OAuth login, your library)
                       └──────> store.py ────> ~/.musicdl/musicdl.db (SQLite)
```

| File          | Role                                                                    |
|---------------|-------------------------------------------------------------------------|
| `app.py`      | Local web server + page, download queue and worker                      |
| `musicdl.py`  | Classifies links and runs spotDL / scdl (also the CLI)                  |
| `accounts.py` | OAuth 2 + PKCE login, token refresh, listing your playlists / likes     |
| `store.py`    | SQLite persistence: `accounts` (logins), `jobs` (queue + history), `settings` (setup entered in the app) |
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

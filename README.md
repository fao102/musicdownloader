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
(recommended for large playlists).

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

## Supported links

| Source     | Works with                                        |
|------------|---------------------------------------------------|
| Spotify    | tracks, albums, playlists, artists                |
| SoundCloud | tracks, sets (playlists), user profiles           |
| Search     | plain text like `Artist - Title` (via spotDL)     |

## Notes

- Spotify audio is matched and downloaded from YouTube Music, then tagged with Spotify metadata.
- Some SoundCloud tracks (private or Go+) can't be downloaded without an auth token.
- For personal use. Respect artists' rights and the terms of the services you download from.

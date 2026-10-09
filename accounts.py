"""
accounts.py - connect Spotify and SoundCloud accounts by logging in (OAuth 2 + PKCE).

Flow (the app runs on your own computer, so the "redirect URI" points back at it):
  1. The browser opens /auth/<service>/login and gets sent to the service's login page.
  2. You log in and approve; the service redirects to /auth/<service>/callback?code=...
  3. We swap the code for an access token + refresh token and store them (store.py).
  4. Downloads and the "Your library" view use the token; it is refreshed automatically.

Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import config
import store

SERVICES = ("spotify", "soundcloud")

PROVIDERS = {
    "spotify": {
        "name": "Spotify",
        "authorize": "https://accounts.spotify.com/authorize",
        "token": "https://accounts.spotify.com/api/token",
        "api": "https://api.spotify.com/v1",
        "scope": "user-read-private playlist-read-private playlist-read-collaborative user-library-read",
        "auth_header": "Bearer",
        "setup": "Add SPOTIFY_CLIENT_ID to .env (free app at developer.spotify.com/dashboard) "
                 "and register this redirect URI in the app's settings: {redirect}",
    },
    "soundcloud": {
        "name": "SoundCloud",
        "authorize": "https://secure.soundcloud.com/authorize",
        "token": "https://secure.soundcloud.com/oauth/token",
        "api": "https://api.soundcloud.com",
        "scope": "",
        "auth_header": "OAuth",
        "setup": "Add SOUNDCLOUD_CLIENT_ID and SOUNDCLOUD_CLIENT_SECRET to .env "
                 "(soundcloud.com/you/apps) with this redirect URI: {redirect}. "
                 "No app? Paste your browser login token instead.",
    },
}

LOGIN_TIMEOUT = 600          # seconds a login attempt stays valid
REFRESH_MARGIN = 60          # refresh this many seconds before the token expires
LIBRARY_LIMIT = 1000         # max playlists listed per service
TRACK_LIMIT = 5000           # max songs listed when opening one playlist

_pending: dict[str, tuple[str, str, float]] = {}   # state -> (service, code_verifier, created)
_pending_lock = threading.Lock()
_refresh_lock = threading.Lock()


class AuthError(Exception):
    """Something the user should see (login failed, token expired, setup missing...)."""


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def _http(method: str, url: str, *, form: dict | None = None, token: str | None = None,
          scheme: str = "Bearer", headers: dict | None = None) -> dict:
    hdrs = {"Accept": "application/json", **(headers or {})}
    data = None
    if form is not None:
        data = urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        hdrs["Authorization"] = f"{scheme} {token}"
    req = Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            body = resp.read()
    except HTTPError as exc:
        detail = ""
        try:
            err = json.loads(exc.read() or b"{}")
            e = err.get("error")
            # OAuth errors: {"error": "...", "error_description": "..."}; Spotify API: {"error": {"message": ...}}
            detail = e.get("message", "") if isinstance(e, dict) else (err.get("error_description") or e or "")
        except (ValueError, AttributeError):
            pass
        raise AuthError(f"{exc.code} {exc.reason}{': ' + detail if detail else ''}") from exc
    except URLError as exc:
        raise AuthError(f"Couldn't reach {url.split('/')[2]}: {exc.reason}") from exc
    return json.loads(body or b"{}")


def _api(service: str, path: str, token: str, base: str | None = None) -> dict:
    p = PROVIDERS[service]
    url = path if path.startswith("http") else (base or p["api"]) + path
    return _http("GET", url, token=token, scheme=p["auth_header"])


# --------------------------------------------------------------------------- #
# Configuration / status
# --------------------------------------------------------------------------- #

def client_credentials(service: str) -> tuple[str, str]:
    """App credentials from .env / the environment, else the ones entered in the app's setup box."""
    if service == "spotify":
        cid, secret = config.SPOTIFY_CLIENT_ID, config.SPOTIFY_CLIENT_SECRET
    else:
        cid, secret = config.SOUNDCLOUD_CLIENT_ID, config.SOUNDCLOUD_CLIENT_SECRET
    return (cid or store.get_setting(f"{service}_client_id"),
            secret or store.get_setting(f"{service}_client_secret"))


def save_client_credentials(service: str, client_id: str, client_secret: str = "") -> None:
    """Save app credentials typed into the setup box (used when .env doesn't set them)."""
    if service not in PROVIDERS:
        raise AuthError("Unknown service.")
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id or any(c.isspace() for c in client_id + client_secret):
        raise AuthError("Please paste a valid Client ID.")
    if service == "soundcloud" and not client_secret:
        raise AuthError("SoundCloud also needs the Client Secret.")
    store.set_setting(f"{service}_client_id", client_id)
    store.set_setting(f"{service}_client_secret", client_secret)


def login_configured(service: str) -> bool:
    cid, secret = client_credentials(service)
    # Spotify's PKCE flow only needs the client ID; SoundCloud also requires the secret.
    return bool(cid) and (service == "spotify" or bool(secret))


def _public(service: str, acc: dict | None) -> dict:
    p = PROVIDERS[service]
    info = {
        "service": service,
        "name": p["name"],
        "loginConfigured": login_configured(service),
        "needsSecret": service == "soundcloud",
        "tokenPaste": service == "soundcloud",
        # The login window needs a desktop; in Docker, SoundCloud connects with a token instead.
        "browserLogin": service == "soundcloud" and not config.IN_DOCKER,
        "redirectUri": config.redirect_uri(service),
        "setup": p["setup"].format(redirect=config.redirect_uri(service)),
        "connected": acc is not None,
    }
    if acc:
        info.update(
            method=acc["method"],
            displayName=acc["display_name"] or acc["user_id"] or p["name"] + " user",
            profileUrl=acc["profile_url"],
            avatarUrl=acc["avatar_url"],
            connectedAt=acc["connected_at"],
            needsReconnect=bool(acc["extra"].get("needs_reconnect")),
        )
    return info


def status() -> list[dict]:
    accs = store.list_accounts()
    return [_public(s, accs.get(s)) for s in SERVICES]


# --------------------------------------------------------------------------- #
# Login (OAuth authorization code + PKCE)
# --------------------------------------------------------------------------- #

def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def login_url(service: str) -> str:
    if service not in PROVIDERS:
        raise AuthError("Unknown service.")
    if not login_configured(service):
        raise AuthError(PROVIDERS[service]["setup"].format(redirect=config.redirect_uri(service)))
    p = PROVIDERS[service]
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _pending_lock:
        for k in [k for k, v in _pending.items() if now - v[2] > LOGIN_TIMEOUT]:
            del _pending[k]
        _pending[state] = (service, verifier, now)
    params = {
        "client_id": client_credentials(service)[0],
        "response_type": "code",
        "redirect_uri": config.redirect_uri(service),
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
    }
    if p["scope"]:
        params["scope"] = p["scope"]
    if service == "spotify":
        params["show_dialog"] = "true"   # lets you pick a different account after disconnecting
    return p["authorize"] + "?" + urlencode(params)


def complete_login(service: str, params: dict[str, str]) -> dict:
    """Handle the redirect back from the service. Returns the stored account."""
    if params.get("error"):
        reason = params.get("error_description") or params["error"]
        raise AuthError("Login was cancelled." if params["error"] == "access_denied" else reason)
    state, code = params.get("state", ""), params.get("code", "")
    with _pending_lock:
        pending = _pending.pop(state, None)
    if not pending or pending[0] != service or time.time() - pending[2] > LOGIN_TIMEOUT or not code:
        raise AuthError("This login link has expired. Please try connecting again.")
    verifier = pending[1]
    cid, secret = client_credentials(service)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config.redirect_uri(service),
        "client_id": cid,
        "code_verifier": verifier,
    }
    if service == "soundcloud":
        form["client_secret"] = secret
    tok = _http("POST", PROVIDERS[service]["token"], form=form)
    if not tok.get("access_token"):
        raise AuthError("The service didn't return a login token.")
    profile = _profile(service, tok["access_token"])
    return store.save_account(
        service,
        method="oauth",
        access_token=tok["access_token"],
        refresh_token=tok.get("refresh_token"),
        expires_at=_expires_at(tok),
        scope=tok.get("scope") or PROVIDERS[service]["scope"],
        **profile,
    )


def connect_with_token(service: str, token: str, method: str = "token") -> dict:
    """SoundCloud fallback when you have no API app: use the `oauth_token` cookie from your browser."""
    if service != "soundcloud":
        raise AuthError("Only SoundCloud supports connecting with a pasted token.")
    token = token.strip()
    if token.lower().startswith("oauth "):
        token = token[6:].strip()
    if not token or any(c.isspace() for c in token):
        raise AuthError("That doesn't look like a SoundCloud token.")
    last: AuthError | None = None
    for base in ("https://api.soundcloud.com", "https://api-v2.soundcloud.com"):
        try:
            profile = _profile(service, token, base)
        except AuthError as exc:
            last = exc
            continue
        profile["extra"]["api_base"] = base
        return store.save_account(service, method=method, access_token=token, refresh_token=None,
                                  expires_at=None, scope=None, **profile)
    raise AuthError(f"SoundCloud didn't accept that token ({last}).")


def disconnect(service: str) -> None:
    store.delete_account(service)


def _expires_at(tok: dict) -> float | None:
    try:
        return time.time() + float(tok["expires_in"])
    except (KeyError, TypeError, ValueError):
        return None


def _profile(service: str, token: str, base: str | None = None) -> dict:
    me = _api(service, "/me", token, base)
    if service == "spotify":
        images = me.get("images") or []
        return {
            "user_id": me.get("id"),
            "display_name": me.get("display_name") or me.get("id"),
            "profile_url": (me.get("external_urls") or {}).get("spotify"),
            "avatar_url": images[0].get("url") if images else None,
            "extra": {"product": me.get("product")},
        }
    return {
        "user_id": str(me.get("urn") or me.get("id") or ""),
        "display_name": me.get("username") or me.get("full_name") or me.get("permalink"),
        "profile_url": me.get("permalink_url"),
        "avatar_url": me.get("avatar_url"),
        "extra": {"id": me.get("id"), "permalink": me.get("permalink")},
    }


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #

def access_token(service: str) -> str | None:
    """A valid access token for a connected account (refreshed if needed), or None if not connected."""
    acc = store.get_account(service)
    if not acc:
        return None
    if not acc["expires_at"] or acc["expires_at"] - REFRESH_MARGIN > time.time():
        return acc["access_token"]
    with _refresh_lock:
        acc = store.get_account(service)   # another thread may have refreshed already
        if not acc:
            return None
        if acc["expires_at"] and acc["expires_at"] - REFRESH_MARGIN > time.time():
            return acc["access_token"]
        if not acc["refresh_token"]:
            _flag_reconnect(acc)
            raise AuthError(f"Your {PROVIDERS[service]['name']} login has expired. Please reconnect.")
        cid, secret = client_credentials(service)
        form = {"grant_type": "refresh_token", "refresh_token": acc["refresh_token"], "client_id": cid}
        if service == "soundcloud":
            form["client_secret"] = secret
        try:
            tok = _http("POST", PROVIDERS[service]["token"], form=form)
        except AuthError as exc:
            if str(exc).startswith(("400", "401")):
                _flag_reconnect(acc)
                raise AuthError(f"Your {PROVIDERS[service]['name']} login has expired. Please reconnect.") from exc
            raise
        store.update_tokens(service, tok["access_token"], tok.get("refresh_token"), _expires_at(tok))
        return tok["access_token"]


def mark_needs_login(service: str) -> None:
    """The downloader refused this account's login; show 'Log in again' on its card."""
    acc = store.get_account(service)
    if acc and not acc["extra"].get("needs_reconnect"):
        _flag_reconnect(acc)


def _flag_reconnect(acc: dict) -> None:
    extra = {**acc["extra"], "needs_reconnect": True}
    store.save_account(acc["service"], **{k: acc[k] for k in store.ACCOUNT_FIELDS if k != "extra"},
                       extra=extra)


def tokens_for_downloads(log=None) -> dict[str, str | None]:
    """Tokens to hand to spotDL / scdl. Problems are logged, never fatal: public links still work."""
    out: dict[str, str | None] = {}
    for service in SERVICES:
        acc = store.get_account(service)
        if acc and acc["extra"].get("needs_reconnect"):
            out[service] = None
            if log:
                log(f"! Your {PROVIDERS[service]['name']} login needs renewing (Log in again on its card). "
                    "Downloading without your account.")
            continue
        try:
            out[service] = access_token(service)
        except AuthError as exc:
            out[service] = None
            if log:
                log(f"! {exc} Downloading without your account.")
    if not out.get("soundcloud") and config.SOUNDCLOUD_AUTH_TOKEN:
        out["soundcloud"] = config.SOUNDCLOUD_AUTH_TOKEN
    return out


# --------------------------------------------------------------------------- #
# Library: your playlists and liked songs
# --------------------------------------------------------------------------- #

def library(service: str) -> list[dict]:
    """Things you can queue from your account: liked songs + playlists (and SoundCloud uploads)."""
    token = access_token(service)
    if not token:
        raise AuthError(f"Connect your {PROVIDERS[service]['name']} account first.")
    return _spotify_library(token) if service == "spotify" else _soundcloud_library(token)


def _spotify_library(token: str) -> list[dict]:
    items: list[dict] = []
    liked = _api("spotify", "/me/tracks?limit=1", token)
    items.append({"name": "Liked Songs", "input": "spotify:saved", "count": liked.get("total"),
                  "kind": "liked", "image": None, "owner": None})
    url: str | None = "/me/playlists?limit=50"
    while url and len(items) <= LIBRARY_LIMIT:
        page = _api("spotify", url, token)
        for pl in page.get("items") or []:
            if not pl or not (pl.get("external_urls") or {}).get("spotify"):
                continue
            images = pl.get("images") or []
            # The track count moved from `tracks` to `items` in newer API versions; accept either.
            counts = pl.get("tracks") or pl.get("items") or {}
            items.append({
                "name": pl.get("name") or "Untitled playlist",
                "id": pl.get("id"),
                "input": pl["external_urls"]["spotify"],
                "count": counts.get("total") if isinstance(counts, dict) else None,
                "kind": "playlist",
                "image": images[0].get("url") if images else None,
                "owner": (pl.get("owner") or {}).get("display_name"),
            })
        url = page.get("next")
    return items


def _soundcloud_library(token: str) -> list[dict]:
    acc = store.get_account("soundcloud") or {}
    base = (acc.get("extra") or {}).get("api_base") or PROVIDERS["soundcloud"]["api"]
    me = _api("soundcloud", "/me", token, base)
    profile = (me.get("permalink_url") or "").rstrip("/")
    items: list[dict] = []
    if profile:
        likes = me.get("public_favorites_count", me.get("likes_count"))
        items.append({"name": "Likes", "input": profile + "/likes", "count": likes,
                      "kind": "liked", "image": None, "owner": None})
        if me.get("track_count"):
            items.append({"name": "Your uploads", "input": profile, "count": me.get("track_count"),
                          "kind": "uploads", "image": me.get("avatar_url"), "owner": None})
    if "api-v2" in base:
        url: str | None = f"/users/{me.get('id')}/playlists?limit=50&linked_partitioning=1"
    else:
        url = "/me/playlists?limit=50&linked_partitioning=true&show_tracks=false"
    try:
        while url and len(items) <= LIBRARY_LIMIT:
            page = _api("soundcloud", url, token, base)
            rows = page.get("collection") if isinstance(page, dict) else page
            for pl in rows or []:
                if not pl.get("permalink_url"):
                    continue
                items.append({
                    "name": pl.get("title") or "Untitled playlist",
                    "id": str(pl.get("urn") or pl.get("id") or ""),
                    "input": pl["permalink_url"],
                    "count": pl.get("track_count"),
                    "kind": "playlist",
                    "image": pl.get("artwork_url"),
                    "owner": (pl.get("user") or {}).get("username"),
                })
            url = page.get("next_href") if isinstance(page, dict) else None
    except AuthError:
        if not items:
            raise
        # Likes / uploads still work even if the playlist listing doesn't for this token type.
    return items


# --------------------------------------------------------------------------- #
# Songs inside one playlist / liked songs / uploads (to pick individual tracks)
# --------------------------------------------------------------------------- #

def library_tracks(service: str, kind: str, list_id: str = "") -> list[dict]:
    """The songs in one library entry. kind: 'liked' | 'playlist' | 'uploads'.
    Each song: {name, artist, duration (seconds), input (its own link), image}."""
    token = access_token(service)
    if not token:
        raise AuthError(f"Connect your {PROVIDERS[service]['name']} account first.")
    if kind == "playlist" and not list_id:
        raise AuthError("Missing playlist id.")
    if service == "spotify":
        return _spotify_tracks(token, kind, list_id)
    return _soundcloud_tracks(token, kind, list_id)


def _paged(service: str, url: str | None, token: str, rows_key: str, next_key: str,
           base: str | None = None) -> list:
    rows: list = []
    while url and len(rows) < TRACK_LIMIT:
        page = _api(service, url, token, base)
        if isinstance(page, list):           # some SoundCloud endpoints return a bare list
            return rows + page
        rows.extend(page.get(rows_key) or [])
        url = page.get(next_key)
    return rows[:TRACK_LIMIT]


def _spotify_track(t: dict | None) -> dict | None:
    if not t or t.get("is_local") or t.get("type", "track") != "track":
        return None
    url = (t.get("external_urls") or {}).get("spotify")
    if not url:
        return None
    images = (t.get("album") or {}).get("images") or []
    return {
        "name": t.get("name") or "Untitled",
        "artist": ", ".join(a.get("name", "") for a in t.get("artists") or [] if a.get("name")),
        "duration": round((t.get("duration_ms") or 0) / 1000) or None,
        "input": url,
        "image": images[-1].get("url") if images else None,   # smallest cover
    }


def _spotify_tracks(token: str, kind: str, list_id: str) -> list[dict]:
    if kind == "liked":
        rows = _paged("spotify", "/me/tracks?limit=50", token, "items", "next")
    else:
        try:   # newer API: /items (each row has "item"); older: /tracks (each row has "track")
            rows = _paged("spotify", f"/playlists/{list_id}/items?limit=100", token, "items", "next")
        except AuthError as exc:
            if not str(exc).startswith("404"):
                raise
            rows = _paged("spotify", f"/playlists/{list_id}/tracks?limit=100", token, "items", "next")
    tracks = [_spotify_track(r.get("track") or r.get("item")) for r in rows if r]
    return [t for t in tracks if t]


def _soundcloud_track(t: dict | None) -> dict | None:
    if not t or not t.get("permalink_url"):
        return None
    return {
        "name": t.get("title") or "Untitled",
        "artist": (t.get("user") or {}).get("username") or "",
        "duration": round((t.get("duration") or 0) / 1000) or None,
        "input": t["permalink_url"],
        "image": t.get("artwork_url") or (t.get("user") or {}).get("avatar_url"),
    }


def _sc_client_id() -> str:
    """api-v2 (used with browser tokens) wants a client_id; reuse the one scdl keeps in its config."""
    try:
        import configparser  # noqa: PLC0415
        import musicdl  # noqa: PLC0415
        parser = configparser.RawConfigParser()
        parser.read(musicdl.scdl_config_path(), encoding="utf-8")
        return parser.get("scdl", "client_id", fallback="").strip()
    except Exception:  # noqa: BLE001
        return ""


def _soundcloud_tracks(token: str, kind: str, list_id: str) -> list[dict]:
    acc = store.get_account("soundcloud") or {}
    base = (acc.get("extra") or {}).get("api_base") or PROVIDERS["soundcloud"]["api"]
    if "api-v2" not in base:
        # Official API
        path = {"liked": "/me/likes/tracks", "uploads": "/me/tracks"}.get(kind, f"/playlists/{list_id}/tracks")
        rows = _paged("soundcloud", path + "?limit=200&linked_partitioning=true", token,
                      "collection", "next_href", base)
    else:
        cid = _sc_client_id()
        q = f"&client_id={cid}" if cid else ""
        user_id = (acc.get("extra") or {}).get("id")
        if kind == "liked":
            rows = _paged("soundcloud", f"/users/{user_id}/track_likes?limit=200&linked_partitioning=1{q}",
                          token, "collection", "next_href", base)
            rows = [r.get("track") for r in rows]
        elif kind == "uploads":
            rows = _paged("soundcloud", f"/users/{user_id}/tracks?limit=200&linked_partitioning=1{q}",
                          token, "collection", "next_href", base)
        else:
            rows = _api("soundcloud", f"/playlists/{list_id}?representation=full{q.replace('&', '?', 1)}",
                        token, base).get("tracks") or []
            # api-v2 only sends full details for the first few songs; fetch the rest by id.
            stubs = [str(r["id"]) for r in rows if r.get("id") and not r.get("permalink_url")]
            full: dict[str, dict] = {}
            for i in range(0, len(stubs), 50):
                for t in _api("soundcloud", f"/tracks?ids={','.join(stubs[i:i + 50])}{q}", token, base) or []:
                    full[str(t.get("id"))] = t
            rows = [r if r.get("permalink_url") else full.get(str(r.get("id"))) for r in rows]
    tracks = [_soundcloud_track(r) for r in rows]
    return [t for t in tracks if t]


# --------------------------------------------------------------------------- #
# Names for pasted / dropped Spotify links (shown as the queue item's title)
# --------------------------------------------------------------------------- #

SPOTIFY_LINK = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?|spotify:)"
                          r"(track|album|playlist|artist)[/:]([A-Za-z0-9]+)")


def spotify_link_name(link: str) -> str | None:
    """The name of a Spotify playlist / album / artist ("Artist - Title" for a track), or None.
    Uses your connected account first (so private playlists work), then Spotify's public
    link preview (oEmbed), which needs no login."""
    m = SPOTIFY_LINK.search(link or "")
    if not m:
        return None
    kind, item_id = m.group(1), m.group(2)
    try:
        token = access_token("spotify")
    except AuthError:
        token = None
    if token:
        path = {"playlist": f"/playlists/{item_id}?fields=name", "album": f"/albums/{item_id}",
                "artist": f"/artists/{item_id}", "track": f"/tracks/{item_id}"}[kind]
        try:
            data = _api("spotify", path, token)
            name = (data.get("name") or "").strip()
            if kind == "track" and name:
                artists = ", ".join(a.get("name", "") for a in data.get("artists") or [] if a.get("name"))
                return f"{artists} - {name}" if artists else name
            if name:
                return name
        except Exception:  # noqa: BLE001 - fall back to the public preview
            pass
    url = f"https://open.spotify.com/{kind}/{item_id}"
    try:
        title = (_http("GET", "https://open.spotify.com/oembed?url=" + quote(url, safe="")).get("title") or "").strip()
        return title or None
    except Exception:  # noqa: BLE001 - offline / not found: keep showing the link
        return None

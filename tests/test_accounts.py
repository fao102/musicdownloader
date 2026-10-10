import io
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pytest

import accounts
import config
import store
from accounts import AuthError


class FakeHttp:
    """Stands in for accounts._http. `routes` maps a URL substring to a response dict,
    an exception to raise, or a callable(method, url, form) returning either."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def __call__(self, method, url, *, form=None, token=None, scheme="Bearer", headers=None):
        self.calls.append({"method": method, "url": url, "form": form, "token": token, "scheme": scheme})
        for key, value in self.routes.items():
            if key in url:
                if callable(value) and not isinstance(value, type):
                    value = value(method, url, form)
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unexpected request: {method} {url}")


@pytest.fixture
def http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(accounts, "_http", fake)
    return fake


@pytest.fixture(autouse=True)
def clear_pending():
    accounts._pending.clear()
    yield
    accounts._pending.clear()


# --------------------------------------------------------------------------- #
# _http error handling
# --------------------------------------------------------------------------- #

def _http_error(code, body):
    return HTTPError("https://x", code, "Bad", {}, io.BytesIO(json.dumps(body).encode()))


@pytest.mark.parametrize("body, expected", [
    ({"error": "invalid_grant", "error_description": "Refresh token revoked"}, "400 Bad: Refresh token revoked"),
    ({"error": {"status": 400, "message": "Invalid id"}}, "400 Bad: Invalid id"),
    ({"error": "invalid_client"}, "400 Bad: invalid_client"),
    ({}, "400 Bad"),
])
def test_http_turns_http_errors_into_auth_errors(monkeypatch, body, expected):
    def urlopen(req, timeout):
        raise _http_error(400, body)
    monkeypatch.setattr(accounts, "urlopen", urlopen)
    with pytest.raises(AuthError) as err:
        accounts._http("GET", "https://api.example.com/me")
    assert str(err.value) == expected


def test_http_network_error(monkeypatch):
    def urlopen(req, timeout):
        raise URLError("offline")
    monkeypatch.setattr(accounts, "urlopen", urlopen)
    with pytest.raises(AuthError, match="Couldn't reach api.example.com: offline"):
        accounts._http("GET", "https://api.example.com/me")


def test_http_sends_form_and_auth_header(monkeypatch):
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(req, timeout):
        seen["req"] = req
        return Resp(b'{"ok": true}')

    monkeypatch.setattr(accounts, "urlopen", urlopen)
    assert accounts._http("POST", "https://x/token", form={"a": "1 2"}, token="t", scheme="OAuth") == {"ok": True}
    req = seen["req"]
    assert req.get_method() == "POST"
    assert req.data == b"a=1+2"
    assert req.get_header("Authorization") == "OAuth t"
    assert req.get_header("Content-type") == "application/x-www-form-urlencoded"


# --------------------------------------------------------------------------- #
# credentials / status
# --------------------------------------------------------------------------- #

def test_client_credentials_prefers_env_then_settings(monkeypatch):
    store.set_setting("spotify_client_id", "from-app")
    assert accounts.client_credentials("spotify") == ("from-app", "")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "from-env")
    assert accounts.client_credentials("spotify")[0] == "from-env"


@pytest.mark.parametrize("service, cid, secret, message", [
    ("youtube", "id", "", "Unknown service"),
    ("spotify", "  ", "", "valid Client ID"),
    ("spotify", "has space", "", "valid Client ID"),
    ("soundcloud", "id", "", "Client Secret"),
])
def test_save_client_credentials_validation(service, cid, secret, message):
    with pytest.raises(AuthError, match=message):
        accounts.save_client_credentials(service, cid, secret)


def test_save_client_credentials_and_login_configured():
    assert not accounts.login_configured("spotify")
    accounts.save_client_credentials("spotify", " cid ")
    assert accounts.client_credentials("spotify") == ("cid", "")
    assert accounts.login_configured("spotify")      # Spotify PKCE needs no secret

    store.set_setting("soundcloud_client_id", "scid")
    assert not accounts.login_configured("soundcloud")
    accounts.save_client_credentials("soundcloud", "scid", "secret")
    assert accounts.login_configured("soundcloud")


def test_status_reports_connected_accounts():
    store.save_account("soundcloud", method="token", access_token="t", user_id="u9",
                       extra={"needs_reconnect": True})
    spotify, soundcloud = accounts.status()
    assert spotify["service"] == "spotify" and spotify["connected"] is False
    assert "displayName" not in spotify
    assert soundcloud["connected"] is True
    assert soundcloud["displayName"] == "u9"
    assert soundcloud["needsReconnect"] is True
    assert soundcloud["redirectUri"].endswith("/auth/soundcloud/callback")


# --------------------------------------------------------------------------- #
# OAuth login
# --------------------------------------------------------------------------- #

def test_login_url_requires_setup():
    with pytest.raises(AuthError, match="SPOTIFY_CLIENT_ID"):
        accounts.login_url("spotify")
    with pytest.raises(AuthError, match="Unknown service"):
        accounts.login_url("youtube")


def test_login_url_builds_pkce_request():
    accounts.save_client_credentials("spotify", "cid")
    url = accounts.login_url("spotify")
    parsed = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert url.startswith(accounts.PROVIDERS["spotify"]["authorize"] + "?")
    assert q["client_id"] == "cid"
    assert q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == config.redirect_uri("spotify")
    assert q["show_dialog"] == "true"
    assert q["scope"] == accounts.PROVIDERS["spotify"]["scope"]
    assert accounts._pending[q["state"]][0] == "spotify"


def test_pkce_challenge_matches_verifier():
    import base64
    import hashlib
    verifier, challenge = accounts._pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected
    assert 43 <= len(verifier) <= 128


def test_complete_login_exchanges_code_and_saves_account(http):
    accounts.save_client_credentials("spotify", "cid")
    state = parse_qs(urlparse(accounts.login_url("spotify")).query)["state"][0]
    verifier = accounts._pending[state][1]
    http.routes = {
        "/api/token": {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600},
        "/me": {"id": "me1", "display_name": "Me", "external_urls": {"spotify": "https://open.spotify.com/user/me1"},
                "images": [{"url": "https://img/1"}], "product": "premium"},
    }
    acc = accounts.complete_login("spotify", {"state": state, "code": "CODE"})
    form = http.calls[0]["form"]
    assert form["code"] == "CODE" and form["code_verifier"] == verifier and "client_secret" not in form
    assert acc["access_token"] == "AT" and acc["refresh_token"] == "RT"
    assert acc["display_name"] == "Me" and acc["avatar_url"] == "https://img/1"
    assert acc["extra"] == {"product": "premium"}
    assert acc["expires_at"] == pytest.approx(time.time() + 3600, abs=5)
    assert state not in accounts._pending   # one use only


def test_complete_login_errors(http):
    with pytest.raises(AuthError, match="cancelled"):
        accounts.complete_login("spotify", {"error": "access_denied"})
    with pytest.raises(AuthError, match="nope"):
        accounts.complete_login("spotify", {"error": "server_error", "error_description": "nope"})
    with pytest.raises(AuthError, match="expired"):
        accounts.complete_login("spotify", {"state": "unknown", "code": "c"})

    accounts._pending["s1"] = ("soundcloud", "v", time.time())
    with pytest.raises(AuthError, match="expired"):         # state belongs to another service
        accounts.complete_login("spotify", {"state": "s1", "code": "c"})

    accounts._pending["s2"] = ("spotify", "v", time.time() - accounts.LOGIN_TIMEOUT - 1)
    with pytest.raises(AuthError, match="expired"):
        accounts.complete_login("spotify", {"state": "s2", "code": "c"})

    accounts._pending["s3"] = ("spotify", "v", time.time())
    http.routes = {"/api/token": {}}
    with pytest.raises(AuthError, match="didn't return a login token"):
        accounts.complete_login("spotify", {"state": "s3", "code": "c"})


# --------------------------------------------------------------------------- #
# pasted SoundCloud tokens
# --------------------------------------------------------------------------- #

def test_connect_with_token_only_for_soundcloud():
    with pytest.raises(AuthError, match="Only SoundCloud"):
        accounts.connect_with_token("spotify", "tok")


@pytest.mark.parametrize("token", ["", "   ", "has space"])
def test_connect_with_token_rejects_bad_tokens(token):
    with pytest.raises(AuthError, match="doesn't look like"):
        accounts.connect_with_token("soundcloud", token)


def test_connect_with_token_falls_back_to_api_v2(http):
    http.routes = {
        "api.soundcloud.com/me": AuthError("401 Unauthorized"),
        "api-v2.soundcloud.com/me": {"id": 42, "username": "dj", "permalink": "dj",
                                     "permalink_url": "https://soundcloud.com/dj"},
    }
    acc = accounts.connect_with_token("soundcloud", "OAuth abc123")
    assert acc["access_token"] == "abc123"
    assert acc["method"] == "token"
    assert acc["display_name"] == "dj"
    assert acc["extra"]["api_base"] == "https://api-v2.soundcloud.com"
    assert http.calls[0]["scheme"] == "OAuth"


def test_connect_with_token_all_bases_fail(http):
    http.routes = {"/me": AuthError("401 Unauthorized")}
    with pytest.raises(AuthError, match="didn't accept that token"):
        accounts.connect_with_token("soundcloud", "abc")


# --------------------------------------------------------------------------- #
# tokens
# --------------------------------------------------------------------------- #

def test_access_token_not_connected():
    assert accounts.access_token("spotify") is None


def test_access_token_still_valid_or_no_expiry(http):
    store.save_account("spotify", method="oauth", access_token="A", expires_at=time.time() + 3600)
    assert accounts.access_token("spotify") == "A"
    store.save_account("soundcloud", method="token", access_token="B", expires_at=None)
    assert accounts.access_token("soundcloud") == "B"
    assert http.calls == []


def test_access_token_refreshes_when_expiring(http):
    accounts.save_client_credentials("soundcloud", "cid", "sec")
    store.save_account("soundcloud", method="oauth", access_token="old", refresh_token="R",
                       expires_at=time.time() + 10)
    http.routes = {"/oauth/token": {"access_token": "new", "expires_in": 3600}}
    assert accounts.access_token("soundcloud") == "new"
    form = http.calls[0]["form"]
    assert form == {"grant_type": "refresh_token", "refresh_token": "R", "client_id": "cid",
                    "client_secret": "sec"}
    acc = store.get_account("soundcloud")
    assert acc["access_token"] == "new" and acc["refresh_token"] == "R"


def test_access_token_without_refresh_token_flags_reconnect(http):
    store.save_account("spotify", method="oauth", access_token="old", expires_at=1.0)
    with pytest.raises(AuthError, match="login has expired"):
        accounts.access_token("spotify")
    assert store.get_account("spotify")["extra"]["needs_reconnect"] is True


def test_access_token_revoked_refresh_flags_reconnect(http):
    store.save_account("spotify", method="oauth", access_token="old", refresh_token="R", expires_at=1.0)
    http.routes = {"/api/token": AuthError("400 Bad Request: invalid_grant")}
    with pytest.raises(AuthError, match="login has expired"):
        accounts.access_token("spotify")
    assert store.get_account("spotify")["extra"]["needs_reconnect"] is True


def test_access_token_network_error_does_not_flag(http):
    store.save_account("spotify", method="oauth", access_token="old", refresh_token="R", expires_at=1.0)
    http.routes = {"/api/token": AuthError("Couldn't reach accounts.spotify.com: offline")}
    with pytest.raises(AuthError, match="Couldn't reach"):
        accounts.access_token("spotify")
    assert "needs_reconnect" not in store.get_account("spotify")["extra"]


def test_mark_needs_login():
    accounts.mark_needs_login("soundcloud")   # not connected: no-op
    store.save_account("soundcloud", method="token", access_token="t", extra={"id": 1})
    accounts.mark_needs_login("soundcloud")
    acc = store.get_account("soundcloud")
    assert acc["extra"] == {"id": 1, "needs_reconnect": True}
    assert acc["access_token"] == "t"


def test_tokens_for_downloads(http, monkeypatch):
    store.save_account("spotify", method="oauth", access_token="S", expires_at=None,
                       extra={"needs_reconnect": True})
    store.save_account("soundcloud", method="token", access_token="C", expires_at=None)
    logged = []
    assert accounts.tokens_for_downloads(logged.append) == {"spotify": None, "soundcloud": "C"}
    assert "Spotify login needs renewing" in logged[0]


def test_tokens_for_downloads_logs_errors_and_uses_env_soundcloud_token(http, monkeypatch):
    store.save_account("spotify", method="oauth", access_token="S", expires_at=1.0)   # no refresh token
    monkeypatch.setattr(config, "SOUNDCLOUD_AUTH_TOKEN", "envtok")
    logged = []
    assert accounts.tokens_for_downloads(logged.append) == {"spotify": None, "soundcloud": "envtok"}
    assert any("Downloading without your account" in line for line in logged)


# --------------------------------------------------------------------------- #
# library
# --------------------------------------------------------------------------- #

def test_library_requires_connection():
    with pytest.raises(AuthError, match="Connect your Spotify"):
        accounts.library("spotify")
    with pytest.raises(AuthError, match="Connect your SoundCloud"):
        accounts.library_tracks("soundcloud", "liked")


def test_library_tracks_playlist_needs_id():
    store.save_account("spotify", method="oauth", access_token="S")
    with pytest.raises(AuthError, match="Missing playlist id"):
        accounts.library_tracks("spotify", "playlist", "")


def test_spotify_library_pages_through_playlists(http):
    store.save_account("spotify", method="oauth", access_token="S")
    page2 = "https://api.spotify.com/v1/me/playlists?offset=50"
    http.routes = {
        "/me/tracks": {"total": 123},
        "offset=50": {"items": [{"id": "p2", "name": "Two", "external_urls": {"spotify": "u2"},
                                 "items": {"total": 7}}], "next": None},
        "/me/playlists": {"items": [
            {"id": "p1", "name": "One", "external_urls": {"spotify": "u1"}, "tracks": {"total": 3},
             "images": [{"url": "img"}], "owner": {"display_name": "me"}},
            None,
            {"id": "local", "name": "No link"},
        ], "next": page2},
    }
    items = accounts.library("spotify")
    assert items[0] == {"name": "Liked Songs", "input": "spotify:saved", "count": 123, "kind": "liked",
                        "image": None, "owner": None}
    assert [(i["id"], i["input"], i["count"]) for i in items[1:]] == [("p1", "u1", 3), ("p2", "u2", 7)]
    assert items[1]["image"] == "img" and items[1]["owner"] == "me"


def test_soundcloud_library(http):
    store.save_account("soundcloud", method="oauth", access_token="C")
    http.routes = {
        "/me/playlists": {"collection": [{"urn": "soundcloud:playlists:1", "title": "Mix",
                                          "permalink_url": "https://soundcloud.com/dj/sets/mix",
                                          "track_count": 4, "user": {"username": "dj"}},
                                         {"title": "no link"}], "next_href": None},
        "/me": {"permalink_url": "https://soundcloud.com/dj/", "public_favorites_count": 9,
                "track_count": 2, "avatar_url": "av"},
    }
    items = accounts.library("soundcloud")
    assert [(i["kind"], i["input"], i["count"]) for i in items] == [
        ("liked", "https://soundcloud.com/dj/likes", 9),
        ("uploads", "https://soundcloud.com/dj", 2),
        ("playlist", "https://soundcloud.com/dj/sets/mix", 4),
    ]
    assert items[2]["id"] == "soundcloud:playlists:1"


def test_soundcloud_library_keeps_likes_when_playlists_fail(http):
    store.save_account("soundcloud", method="token", access_token="C",
                       extra={"api_base": "https://api-v2.soundcloud.com"})
    http.routes = {
        "/playlists": AuthError("403 Forbidden"),
        "/me": {"id": 5, "permalink_url": "https://soundcloud.com/dj", "likes_count": 1},
    }
    items = accounts.library("soundcloud")
    assert [i["kind"] for i in items] == ["liked"]
    assert "/users/5/playlists" in http.calls[1]["url"]


# --------------------------------------------------------------------------- #
# tracks
# --------------------------------------------------------------------------- #

def _sp_track(i, **extra):
    t = {"name": f"Song {i}", "artists": [{"name": "A"}, {"name": "B"}], "duration_ms": 61500,
         "external_urls": {"spotify": f"https://open.spotify.com/track/{i}"},
         "album": {"images": [{"url": "big"}, {"url": "small"}]}}
    t.update(extra)
    return t


def test_spotify_track_parsing():
    assert accounts._spotify_track(_sp_track(1)) == {
        "name": "Song 1", "artist": "A, B", "duration": 62,
        "input": "https://open.spotify.com/track/1", "image": "small"}
    assert accounts._spotify_track(None) is None
    assert accounts._spotify_track(_sp_track(1, is_local=True)) is None
    assert accounts._spotify_track(_sp_track(1, type="episode")) is None
    assert accounts._spotify_track(_sp_track(1, external_urls={})) is None


def test_spotify_playlist_tracks_falls_back_to_old_endpoint(http):
    store.save_account("spotify", method="oauth", access_token="S")
    http.routes = {
        "/playlists/PL/items": AuthError("404 Not Found"),
        "/playlists/PL/tracks": {"items": [{"track": _sp_track(1)}, None, {"track": None}], "next": None},
    }
    tracks = accounts.library_tracks("spotify", "playlist", "PL")
    assert [t["input"] for t in tracks] == ["https://open.spotify.com/track/1"]


def test_spotify_playlist_tracks_other_errors_propagate(http):
    store.save_account("spotify", method="oauth", access_token="S")
    http.routes = {"/playlists/PL/items": AuthError("500 Server Error")}
    with pytest.raises(AuthError, match="500"):
        accounts.library_tracks("spotify", "playlist", "PL")


def test_spotify_liked_tracks_new_item_shape(http):
    store.save_account("spotify", method="oauth", access_token="S")
    http.routes = {"/me/tracks": {"items": [{"item": _sp_track(7)}], "next": None}}
    assert accounts.library_tracks("spotify", "liked")[0]["name"] == "Song 7"


def test_paged_respects_track_limit_and_bare_lists(http, monkeypatch):
    monkeypatch.setattr(accounts, "TRACK_LIMIT", 3)
    http.routes = {"page": lambda m, url, f: {"items": [1, 2], "next": "https://x/page"}}
    assert accounts._paged("spotify", "https://x/page", "t", "items", "next") == [1, 2, 1]
    http.routes = {"bare": [9, 8]}
    assert accounts._paged("soundcloud", "https://x/bare", "t", "collection", "next_href") == [9, 8]


def _sc_track(i, **extra):
    t = {"id": i, "title": f"T{i}", "user": {"username": "dj", "avatar_url": "av"}, "duration": 2000,
         "permalink_url": f"https://soundcloud.com/dj/t{i}"}
    t.update(extra)
    return t


def test_soundcloud_track_parsing():
    assert accounts._soundcloud_track(_sc_track(1)) == {
        "name": "T1", "artist": "dj", "duration": 2, "input": "https://soundcloud.com/dj/t1", "image": "av"}
    assert accounts._soundcloud_track({"title": "no link"}) is None


def test_soundcloud_official_api_tracks(http):
    store.save_account("soundcloud", method="oauth", access_token="C")
    http.routes = {"/me/likes/tracks": {"collection": [_sc_track(1)], "next_href": None}}
    assert [t["name"] for t in accounts.library_tracks("soundcloud", "liked")] == ["T1"]


def test_soundcloud_api_v2_playlist_fills_in_stub_tracks(http, monkeypatch):
    store.save_account("soundcloud", method="token", access_token="C",
                       extra={"api_base": "https://api-v2.soundcloud.com", "id": 5})
    monkeypatch.setattr(accounts, "_sc_client_id", lambda: "CID")
    http.routes = {
        "/playlists/PL": {"tracks": [_sc_track(1), {"id": 2}, {"id": 3}]},
        "/tracks?ids=2,3": [_sc_track(2)],   # 3 is gone
    }
    tracks = accounts.library_tracks("soundcloud", "playlist", "PL")
    assert [t["name"] for t in tracks] == ["T1", "T2"]
    assert http.calls[1]["url"].endswith("/tracks?ids=2,3&client_id=CID")


@pytest.mark.xfail(strict=True, reason="bug: playlist URL gets a second '?' "
                                       "('?representation=full?client_id=...'), so client_id isn't sent")
def test_soundcloud_api_v2_playlist_sends_client_id(http, monkeypatch):
    store.save_account("soundcloud", method="token", access_token="C",
                       extra={"api_base": "https://api-v2.soundcloud.com", "id": 5})
    monkeypatch.setattr(accounts, "_sc_client_id", lambda: "CID")
    http.routes = {"/playlists/PL": {"tracks": []}}
    accounts.library_tracks("soundcloud", "playlist", "PL")
    query = parse_qs(urlparse(http.calls[0]["url"]).query)
    assert query == {"representation": ["full"], "client_id": ["CID"]}


def test_soundcloud_api_v2_likes_unwrap_track(http, monkeypatch):
    store.save_account("soundcloud", method="token", access_token="C",
                       extra={"api_base": "https://api-v2.soundcloud.com", "id": 5})
    monkeypatch.setattr(accounts, "_sc_client_id", lambda: "")
    http.routes = {"/users/5/track_likes": {"collection": [{"track": _sc_track(1)}, {"track": None}],
                                            "next_href": None}}
    assert [t["name"] for t in accounts.library_tracks("soundcloud", "liked")] == ["T1"]


# --------------------------------------------------------------------------- #
# spotify_link_name
# --------------------------------------------------------------------------- #

def test_spotify_link_name_not_a_spotify_link(http):
    assert accounts.spotify_link_name("https://soundcloud.com/x") is None
    assert accounts.spotify_link_name("") is None


def test_spotify_link_name_uses_account_for_tracks(http):
    store.save_account("spotify", method="oauth", access_token="S")
    http.routes = {"/tracks/T1": {"name": "Song", "artists": [{"name": "A"}, {"name": "B"}]}}
    assert accounts.spotify_link_name("https://open.spotify.com/track/T1?si=1") == "A, B - Song"


def test_spotify_link_name_falls_back_to_oembed(http):
    store.save_account("spotify", method="oauth", access_token="S")
    http.routes = {
        "oembed": {"title": "Public Name"},
        "/playlists/P1": AuthError("404 Not Found"),
    }
    assert accounts.spotify_link_name("spotify:playlist:P1") == "Public Name"
    assert "open.spotify.com%2Fplaylist%2FP1" in http.calls[-1]["url"]


def test_spotify_link_name_offline_returns_none(http):
    http.routes = {"oembed": AuthError("Couldn't reach open.spotify.com")}
    assert accounts.spotify_link_name("https://open.spotify.com/album/A1") is None

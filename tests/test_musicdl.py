import argparse
import configparser
import sys
from pathlib import Path

import pytest

import musicdl
from musicdl import classify


# --------------------------------------------------------------------------- #
# classify
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("item, source, kind, clean", [
    ("https://open.spotify.com/track/abc123?si=xyz", "spotify", "track", "https://open.spotify.com/track/abc123"),
    ("https://open.spotify.com/intl-de/album/AL1", "spotify", "collection", "https://open.spotify.com/album/AL1"),
    ("open.spotify.com/playlist/PL1", "spotify", "collection", "https://open.spotify.com/playlist/PL1"),
    ("spotify:artist:AR1", "spotify", "collection", "https://open.spotify.com/artist/AR1"),
    ("spotify:track:TR1", "spotify", "track", "https://open.spotify.com/track/TR1"),
    ("spotify:saved", "spotify", "collection", "saved"),
    ("Spotify:Liked", "spotify", "collection", "saved"),
    ("https://soundcloud.com/artist/song-name?in=x", "soundcloud", "track", "https://soundcloud.com/artist/song-name"),
    ("soundcloud.com/artist/sets/mix/", "soundcloud", "collection", "https://soundcloud.com/artist/sets/mix"),
    ("https://soundcloud.com/artist", "soundcloud", "collection", "https://soundcloud.com/artist"),
    ("https://soundcloud.com/artist/likes", "soundcloud", "collection", "https://soundcloud.com/artist/likes"),
    ("https://m.soundcloud.com/artist/tracks", "soundcloud", "collection", "https://m.soundcloud.com/artist/tracks"),
    ("https://on.soundcloud.com/AbCd", "soundcloud", "track", "https://on.soundcloud.com/AbCd"),
    ("  Artist - Song  ", "search", "track", "Artist - Song"),
])
def test_classify(item, source, kind, clean):
    job = classify(item)
    assert (job.source, job.kind, job.clean) == (source, kind, clean)


def test_redact_hides_secret_values():
    cmd = ["spotdl", "--auth-token", "SECRET", "--client-id", "id", "--client-secret", "S2", "x"]
    assert musicdl.redact(cmd) == ["spotdl", "--auth-token", "***", "--client-id", "id",
                                   "--client-secret", "***", "x"]


def test_read_inputs_merges_file_and_dedupes(tmp_path):
    links = tmp_path / "links.txt"
    links.write_text("# comment\nb\n\n  c  \na\n", encoding="utf-8")
    args = argparse.Namespace(items=["a", "b"], input=str(links))
    assert musicdl.read_inputs(args) == ["a", "b", "c"]


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #

def test_run_streams_output_to_log():
    logged, seen = [], []
    ok = musicdl.run([sys.executable, "-c", "print('one'); print(); print('two')"], logged.append, seen)
    assert ok is True
    assert logged[0].startswith("  $ ")
    assert seen == ["one", "two"]


def test_run_reports_failure_exit_code():
    assert musicdl.run([sys.executable, "-c", "raise SystemExit(3)"], lambda _: None) is False


def test_run_handles_missing_executable():
    logged = []
    assert musicdl.run(["definitely-not-a-real-command-xyz"], logged.append) is False
    assert any("failed to start" in line for line in logged)


def test_run_quotes_args_with_spaces_and_redacts():
    logged = []
    musicdl.run(["definitely-not-a-real-command-xyz", "a b", "--auth-token", "tok"], logged.append)
    assert logged[0] == '  $ definitely-not-a-real-command-xyz "a b" --auth-token ***'


# --------------------------------------------------------------------------- #
# download_spotify
# --------------------------------------------------------------------------- #

class FakeRun(list):
    """Stands in for musicdl.run: records each command; `outputs` holds (ok, lines) per call."""

    def __init__(self):
        super().__init__()
        self.outputs: list[tuple[bool, list[str]]] = []

    def __call__(self, cmd, log=None, seen=None):
        self.append(cmd)
        ok, lines = self.outputs.pop(0) if self.outputs else (True, [])
        if seen is not None:
            seen.extend(lines)
        return ok


@pytest.fixture
def fake_run(monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(musicdl, "run", fake)
    return fake


def test_download_spotify_collection_command(tmp_path, fake_run, monkeypatch):
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    job = classify("https://open.spotify.com/playlist/PL1")
    assert musicdl.download_spotify(job, ["spotdl"], tmp_path, "mp3", "320k", 4, log=lambda _: None)
    cmd = fake_run[0]
    folder = tmp_path / "Spotify"
    assert folder.is_dir()
    assert cmd[:3] == ["spotdl", "download", job.clean]
    assert cmd[cmd.index("--output") + 1] == str(folder / "{list-name}" / "{artists} - {title}.{output-ext}")
    assert cmd[cmd.index("--bitrate") + 1] == "320k"
    assert cmd[cmd.index("--archive") + 1] == str(folder / ".spotdl-archive.txt")
    assert "--client-id" not in cmd and "--user-auth" not in cmd


def test_download_spotify_track_no_split_flac_with_credentials_and_token(tmp_path, fake_run, monkeypatch):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "csec")
    job = classify("spotify:track:T1")
    musicdl.download_spotify(job, ["spotdl"], tmp_path, "flac", "320k", 2, log=lambda _: None,
                             split=False, auth_token="tok")
    cmd = fake_run[0]
    assert cmd[cmd.index("--output") + 1] == str(tmp_path / "{artists} - {title}.{output-ext}")
    assert "--bitrate" not in cmd   # lossless
    assert cmd[cmd.index("--client-id") + 1] == "cid"
    assert cmd[-3:] == ["--user-auth", "--auth-token", "tok"]


def test_download_spotify_liked_songs_needs_account(tmp_path, fake_run):
    logged = []
    assert musicdl.download_spotify(classify("spotify:saved"), ["spotdl"], tmp_path, "mp3", "320k", 4,
                                    log=logged.append) is False
    assert fake_run == []
    assert "Connect it in the app" in logged[0]


def test_download_spotify_403_prints_hint(tmp_path, fake_run):
    fake_run.outputs = [(False, ["ERROR: HTTP Error 403: Forbidden"])]
    logged = []
    assert musicdl.download_spotify(classify("a - b"), ["spotdl"], tmp_path, "mp3", "320k", 4,
                                    log=logged.append) is False
    assert logged == musicdl.YOUTUBE_403_HINT


# --------------------------------------------------------------------------- #
# SoundCloud
# --------------------------------------------------------------------------- #

@pytest.fixture
def scdl_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(musicdl, "_rejected_sc_tokens", set())
    return tmp_path


def test_scdl_config_path_respects_xdg(scdl_home):
    assert musicdl.scdl_config_path() == scdl_home / "cfg" / "scdl" / "scdl.cfg"


def test_ensure_scdl_config_creates_and_keeps_valid_file(scdl_home):
    logged = []
    path = musicdl.ensure_scdl_config(logged.append)
    assert path.is_file()
    parser = configparser.RawConfigParser()
    parser.read(path, encoding="utf-8")
    assert parser.has_section("scdl")
    assert logged and "Created" in logged[0]

    logged.clear()
    musicdl.ensure_scdl_config(logged.append)
    assert logged == []   # left alone the second time


def test_ensure_scdl_config_replaces_broken_file(scdl_home):
    path = musicdl.scdl_config_path()
    path.parent.mkdir(parents=True)
    path.write_text("not an ini file", encoding="utf-8")
    musicdl.ensure_scdl_config(lambda _: None)
    assert path.with_name("scdl.cfg.broken").read_text(encoding="utf-8") == "not an ini file"
    assert "[scdl]" in path.read_text(encoding="utf-8")


def test_reset_soundcloud_client_id(scdl_home):
    path = musicdl.ensure_scdl_config(lambda _: None)
    parser = configparser.RawConfigParser()
    parser.read(path, encoding="utf-8")
    parser.set("scdl", "client_id", "stale")
    with open(path, "w", encoding="utf-8") as f:
        parser.write(f)
    cache = scdl_home / "cache" / "yt-dlp" / "soundcloud" / "client_id.json"
    cache.parent.mkdir(parents=True)
    cache.write_text("{}", encoding="utf-8")

    musicdl.reset_soundcloud_client_id(lambda _: None)

    parser = configparser.RawConfigParser()
    parser.read(path, encoding="utf-8")
    assert parser.get("scdl", "client_id") == ""
    assert not cache.exists()


def test_download_soundcloud_profile_mp3_command(scdl_home, fake_run):
    out = scdl_home / "out"
    job = classify("https://soundcloud.com/artist")
    assert musicdl.download_soundcloud(job, ["scdl"], out, "mp3", log=lambda _: None)
    cmd = fake_run[0]
    assert cmd[:3] == ["scdl", "-l", job.clean]
    assert cmd[cmd.index("--path") + 1] == str(out / "SoundCloud")
    assert "-t" in cmd and "--onlymp3" not in cmd
    assert cmd[cmd.index("--yt-dlp-args") + 1] == "-x --audio-format mp3 --audio-quality 0"
    assert "--auth-token" not in cmd


def test_download_soundcloud_flac_track_with_token(scdl_home, fake_run):
    job = classify("https://soundcloud.com/artist/song")
    musicdl.download_soundcloud(job, ["scdl"], scdl_home, "flac", log=lambda _: None, split=False,
                                auth_token="tok")
    cmd = fake_run[0]
    assert "-t" not in cmd and "--flac" in cmd
    assert cmd[-2:] == ["--auth-token", "tok"]


def test_download_soundcloud_rejected_token_retries_without_it(scdl_home, fake_run):
    fake_run.outputs = [(False, ["Invalid auth_token"]), (True, [])]
    rejected = []
    job = classify("https://soundcloud.com/artist/song")
    ok = musicdl.download_soundcloud(job, ["scdl"], scdl_home, "mp3", log=lambda _: None,
                                     auth_token="bad", on_token_rejected=lambda: rejected.append(1))
    assert ok is True
    assert "--auth-token" in fake_run[0] and "--auth-token" not in fake_run[1]
    assert rejected == [1]
    assert "bad" in musicdl._rejected_sc_tokens

    # Next time the rejected token isn't even tried.
    fake_run.clear()
    musicdl.download_soundcloud(job, ["scdl"], scdl_home, "mp3", log=lambda _: None, auth_token="bad")
    assert len(fake_run) == 1 and "--auth-token" not in fake_run[0]


def test_download_soundcloud_403_resets_client_id_and_retries(scdl_home, fake_run, monkeypatch):
    resets = []
    monkeypatch.setattr(musicdl, "reset_soundcloud_client_id", lambda log=None: resets.append(1))
    fake_run.outputs = [(False, ["403 Client Error: Forbidden"]), (True, [])]
    assert musicdl.download_soundcloud(classify("soundcloud.com/a/b"), ["scdl"], scdl_home, "mp3",
                                       log=lambda _: None) is True
    assert resets == [1] and len(fake_run) == 2


def test_download_soundcloud_persistent_403_logs_hints(scdl_home, fake_run, monkeypatch):
    monkeypatch.setattr(musicdl, "reset_soundcloud_client_id", lambda log=None: None)
    fake_run.outputs = [(False, ["HTTP Error 403"]), (False, ["HTTP Error 403"])]
    logged = []
    assert musicdl.download_soundcloud(classify("soundcloud.com/a/b"), ["scdl"], scdl_home, "mp3",
                                       log=logged.append) is False
    assert logged[-len(musicdl.SOUNDCLOUD_403_HINT):] == musicdl.SOUNDCLOUD_403_HINT


def test_download_soundcloud_other_failure_does_not_retry(scdl_home, fake_run):
    fake_run.outputs = [(False, ["some other error"])]
    assert musicdl.download_soundcloud(classify("soundcloud.com/a/b"), ["scdl"], scdl_home, "mp3",
                                       log=lambda _: None) is False
    assert len(fake_run) == 1


# --------------------------------------------------------------------------- #
# tool discovery
# --------------------------------------------------------------------------- #

def test_find_cmd_prefers_path(monkeypatch):
    monkeypatch.setattr(musicdl.shutil, "which", lambda name: f"/bin/{name}")
    assert musicdl.find_cmd("spotdl") == ["/bin/spotdl"]


def test_find_cmd_missing(monkeypatch):
    monkeypatch.setattr(musicdl.shutil, "which", lambda name: None)
    assert musicdl.find_cmd("definitely_not_a_module_xyz") is None


def test_find_ffmpeg_in_spotdl_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(musicdl.shutil, "which", lambda name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("PATH", "orig")
    assert musicdl.find_ffmpeg() is None
    (tmp_path / ".spotdl").mkdir()
    (tmp_path / ".spotdl" / "ffmpeg").write_text("", encoding="utf-8")
    assert musicdl.find_ffmpeg() == str(tmp_path / ".spotdl" / "ffmpeg")
    assert musicdl.os.environ["PATH"].startswith(str(tmp_path / ".spotdl"))

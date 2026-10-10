import os

import config


def test_load_env_parses_values_comments_and_quotes(tmp_path, monkeypatch):
    for key in ("T_PLAIN", "T_DOUBLE", "T_SINGLE", "T_EQUALS", "T_SPACES"):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# a comment\n"
        "\n"
        "T_PLAIN=hello\n"
        'T_DOUBLE="quoted value"\n'
        "T_SINGLE='single'\n"
        "T_EQUALS=a=b=c\n"
        "  T_SPACES  =  padded  \n"
        "not a setting\n",
        encoding="utf-8",
    )
    config.load_env(env_file)
    assert os.environ["T_PLAIN"] == "hello"
    assert os.environ["T_DOUBLE"] == "quoted value"
    assert os.environ["T_SINGLE"] == "single"
    assert os.environ["T_EQUALS"] == "a=b=c"
    assert os.environ["T_SPACES"] == "padded"


def test_load_env_does_not_override_real_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("T_EXISTING", "from-env")
    env_file = tmp_path / ".env"
    env_file.write_text("T_EXISTING=from-file\n", encoding="utf-8")
    config.load_env(env_file)
    assert os.environ["T_EXISTING"] == "from-env"


def test_load_env_missing_file_is_ignored(tmp_path):
    config.load_env(tmp_path / "does-not-exist")


def test_env_strips_and_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("T_BLANK", "   ")
    monkeypatch.setenv("T_SET", "  value ")
    monkeypatch.delenv("T_UNSET", raising=False)
    assert config.env("T_BLANK", "dflt") == "dflt"
    assert config.env("T_SET", "dflt") == "value"
    assert config.env("T_UNSET") == ""


def test_base_url_maps_wildcard_hosts_to_loopback(monkeypatch):
    monkeypatch.setattr(config, "PORT", 9999)
    for host in ("0.0.0.0", "::", ""):
        monkeypatch.setattr(config, "HOST", host)
        assert config.base_url() == "http://127.0.0.1:9999"
    monkeypatch.setattr(config, "HOST", "localhost")
    assert config.base_url() == "http://localhost:9999"


def test_redirect_uri(monkeypatch):
    monkeypatch.setattr(config, "HOST", "127.0.0.1")
    monkeypatch.setattr(config, "PORT", 8765)
    assert config.redirect_uri("spotify") == "http://127.0.0.1:8765/auth/spotify/callback"

from pathlib import Path

import pytest

import autostart


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


def _system(monkeypatch, name):
    monkeypatch.setattr(autostart.platform, "system", lambda: name)


def test_windows_startup_script(home, monkeypatch):
    _system(monkeypatch, "Windows")
    assert autostart.status()["enabled"] is False
    status = autostart.enable()
    entry = home / "AppData" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "DropAndDownload.vbs"
    assert status == {"enabled": True, "system": "Windows", "path": str(entry)}
    script = entry.read_text(encoding="utf-8")
    assert script.startswith('CreateObject("WScript.Shell").Run "')
    assert f'""{autostart.APP}"" --background' in script
    assert script.rstrip().endswith(", 0, False")
    assert autostart.disable()["enabled"] is False
    assert not entry.exists()


def test_macos_launch_agent(home, monkeypatch):
    _system(monkeypatch, "Darwin")
    autostart.enable()
    entry = home / "Library" / "LaunchAgents" / "com.dropanddownload.app.plist"
    text = entry.read_text(encoding="utf-8")
    assert "<key>RunAtLoad</key><true/>" in text
    assert "<string>--background</string>" in text


def test_linux_desktop_entry(home, monkeypatch):
    _system(monkeypatch, "Linux")
    autostart.enable()
    entry = home / ".config" / "autostart" / "drop-and-download.desktop"
    text = entry.read_text(encoding="utf-8")
    assert text.startswith("[Desktop Entry]\n")
    assert f'"{autostart.APP}" --background' in text.replace("\\\\", "\\")
    assert "Terminal=false" in text


def test_linux_respects_xdg_config_home(home, monkeypatch):
    _system(monkeypatch, "Linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    assert autostart.status()["path"] == str(home / "xdg" / "autostart" / "drop-and-download.desktop")


def test_disable_when_not_enabled(home, monkeypatch):
    _system(monkeypatch, "Linux")
    assert autostart.disable()["enabled"] is False


def test_xml_escaping():
    assert autostart._xml("a & <b>") == "a &amp; &lt;b&gt;"

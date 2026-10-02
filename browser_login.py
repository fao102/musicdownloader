"""
browser_login.py - "Log in with SoundCloud" without an API app or copying tokens.

scdl (and yt-dlp underneath it) only accept one kind of SoundCloud login: the `oauth_token`
cookie soundcloud.com sets when you sign in on the website. So instead of SoundCloud's API
login, we open a real browser window on soundcloud.com's sign-in page, wait for that cookie
to appear, save it as your SoundCloud login and close the window.

* Uses Playwright (pip install playwright) to drive the Edge or Chrome already installed on
  this computer, so no separate browser download is needed. If neither is found it falls back
  to Playwright's own Chromium (`playwright install chromium`).
* The window has its own profile under the app's data folder, so your normal browser's
  cookies, history and logins are never read or changed. It also means SoundCloud remembers
  you there, so logging in again later is usually instant.
"""

from __future__ import annotations

import os
import platform
import shutil
import threading
import time

import accounts
import config

SIGNIN_URL = "https://soundcloud.com/signin"
LOGIN_TIMEOUT = 15 * 60      # seconds the login window stays open waiting for you
POLL_EVERY = 1.0
PROFILE_DIR = config.DATA_DIR / "browser-profile"

_lock = threading.Lock()
_state: dict = {"state": "idle", "message": "", "displayName": None, "started": None}
_cancel = threading.Event()


def available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401, PLC0415
        return True
    except ImportError:
        return False


def status() -> dict:
    with _lock:
        return {**_state, "available": available()}


def _set(**fields) -> None:
    with _lock:
        _state.update(fields)


def start() -> dict:
    """Open the login window in the background. Returns the new status."""
    if not available():
        _set(state="error", message="The login window needs Playwright. In a terminal run: "
                                    "pip install playwright   then restart the app.")
        return status()
    with _lock:
        if _state["state"] == "running":
            return {**_state, "available": True}
        _state.update(state="running", message="Opening a login window...", displayName=None,
                      started=time.time())
    _cancel.clear()
    threading.Thread(target=_run, daemon=True, name="soundcloud-login").start()
    return status()


def cancel() -> None:
    _cancel.set()


def _launch(pw):
    """Edge, then Chrome, then Playwright's own Chromium. A real, visible window."""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    common = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": os.environ.get("MUSICDL_LOGIN_HEADLESS") == "1",   # only for automated tests
        "no_viewport": True,
        # Without these, sites see "Chrome is being controlled by automated software" and some
        # sign-in providers refuse to continue.
        "ignore_default_args": ["--enable-automation"],
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    custom = os.environ.get("MUSICDL_BROWSER")          # optional: path to a Chromium-based browser
    attempts: list[dict] = [{"executable_path": custom}] if custom else []
    order = ["msedge", "chrome"] if platform.system() == "Windows" else ["chrome", "msedge"]
    attempts += [{"channel": c} for c in order] + [{}]
    errors = []
    for extra in attempts:
        try:
            return pw.chromium.launch_persistent_context(**common, **extra)
        except Exception as exc:  # noqa: BLE001 - try the next browser
            errors.append(str(exc).splitlines()[0])
    raise RuntimeError("Couldn't open Edge or Chrome for the login window. Install Google Chrome, "
                       "or run: playwright install chromium   (" + "; ".join(errors[-2:]) + ")")


def _token(ctx) -> str | None:
    for c in ctx.cookies("https://soundcloud.com"):
        if c.get("name") == "oauth_token" and c.get("value"):
            return c["value"]
    return None


def _run() -> None:
    from playwright.sync_api import sync_playwright  # noqa: PLC0415
    try:
        with sync_playwright() as pw:
            ctx = _launch(pw)
            try:
                _wait_for_login(ctx)
            finally:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001 - already closed by the user
                    pass
    except Exception as exc:  # noqa: BLE001
        _set(state="error", message=str(exc))


def _wait_for_login(ctx) -> None:
    rejected: set[str] = set()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(SIGNIN_URL, wait_until="domcontentloaded")
    _set(message="Sign in to SoundCloud in the window that just opened.")
    deadline = time.time() + LOGIN_TIMEOUT
    while time.time() < deadline:
        if _cancel.is_set():
            _set(state="cancelled", message="Login cancelled.")
            return
        try:
            token = _token(ctx) if ctx.pages else None
        except Exception:  # noqa: BLE001 - the browser went away
            token = None
        if not ctx.pages:
            _set(state="cancelled", message="The login window was closed before you signed in.")
            return
        if token and token not in rejected:
            _set(message="Signed in, checking your account...")
            try:
                acc = accounts.connect_with_token("soundcloud", token, method="browser")
            except accounts.AuthError:
                # An old login remembered by the window's profile that no longer works:
                # forget it and let you sign in again.
                rejected.add(token)
                ctx.clear_cookies()
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(SIGNIN_URL, wait_until="domcontentloaded")
                _set(message="Your saved SoundCloud login had expired. Please sign in again.")
                continue
            _set(state="done", message="Connected.", displayName=acc["display_name"])
            return
        time.sleep(POLL_EVERY)
    _set(state="error", message="Timed out waiting for you to sign in. Try again.")


def forget_profile() -> None:
    """Delete the login window's browser profile (used on Disconnect, so the next login is fresh)."""
    shutil.rmtree(PROFILE_DIR, ignore_errors=True)

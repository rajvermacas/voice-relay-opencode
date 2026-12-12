"""The voice window and the settings page: served as plain pages, opened in the browser with the token.

The token goes in the URL fragment, which the browser never sends to a server or writes to a request log. Each
page moves it to sessionStorage, drops it from the address bar, and sends it as a bearer header on every call.
A page that some other website loads gets no token, and the server answers it nothing but the page itself.
"""

from __future__ import annotations

import time
import webbrowser
from collections.abc import Callable
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.settings import SECRETS, Settings

WEB = Path(__file__).parent / "web"
PAGES = {"voice": "voice.html", "settings": "settings.html"}
ASSETS = {"voice.js", "settings.js", "style.css"}
REOPEN_SECONDS = 60.0  # a /voice-relay in each of several sessions opens one window, not several
HEADERS = {
    "content-security-policy": "default-src 'self'; style-src 'self'; script-src 'self'; "
    "media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'",
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
}


class Opener:
    """Opens a page in the browser, unless the voice window is already up or was opened a moment ago."""

    def __init__(self, base: str, token: str, browser: Callable[[str], object] = webbrowser.open) -> None:
        self.base, self.token, self.browser = base, token, browser
        self.opened: dict[str, float] = {}

    def open(self, page: str, *, connected: bool = False, force: bool = False) -> bool:
        """Opens the page; force is a click on the menu-bar icon, which always opens it."""
        if page not in PAGES:
            msg = f"page: expected one of {', '.join(PAGES)}"
            raise ValueError(msg)
        recent = time.monotonic() - self.opened.get(page, -REOPEN_SECONDS) < REOPEN_SECONDS
        if page == "voice" and (connected or recent) and not force:
            return False
        self.opened[page] = time.monotonic()
        self.browser(f"{self.base}/{page}#{self.token}")
        return True


def page(name: str) -> str:
    return (WEB / PAGES[name]).read_text()


def asset(name: str) -> tuple[str, str] | None:
    """A script or stylesheet of the pages, with its media type, or None for any other name."""
    if name not in ASSETS:
        return None
    kind = "text/css" if name.endswith(".css") else "text/javascript"
    return (WEB / name).read_text(), kind


def shown(chosen: Settings) -> dict[str, Any]:
    """The settings as the page shows them: every value but a key, which only says whether it is set."""
    values: dict[str, Any] = {f.name: getattr(chosen, f.name) for f in fields(Settings) if f.name not in SECRETS}
    values.update({f"{name}_set": bool(getattr(chosen, name)) for name in SECRETS})
    return values


def apply(body: dict[str, Any], load: Callable[[], Settings] = settings_module.load) -> Settings:
    """The saved settings with the page's changes. A key left empty keeps the saved one; unknown fields are errors."""
    known = {f.name for f in fields(Settings)}
    unknown = sorted(set(body) - known)
    if unknown:
        msg = f"unknown settings: {', '.join(unknown)}"
        raise ValueError(msg)
    changes = {name: value.strip() for name, value in body.items() if isinstance(value, str)}
    if len(changes) != len(body):
        msg = "every setting is a string"
        raise ValueError(msg)
    changes = {name: value for name, value in changes.items() if value or name not in SECRETS}
    return replace(load(), **changes)

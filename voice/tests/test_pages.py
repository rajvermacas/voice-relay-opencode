from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from voice_relay_opencode import pages
from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.app import create_app
from voice_relay_opencode.bridge import Bridge
from voice_relay_opencode.pages import Opener
from voice_relay_opencode.settings import Settings, save

TOKEN = "test-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "settings.env"
    save(Settings(openrouter_api_key="sk-or-secret", tts_voice="af_heart"), path)
    monkeypatch.setattr(settings_module, "FILE", path)
    monkeypatch.setattr(settings_module.load, "__defaults__", (path,))
    monkeypatch.setattr(settings_module.save, "__defaults__", (path,))
    return path


class Browser:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, url: str) -> None:
        self.urls.append(url)


def client(opener: Opener | None = None) -> httpx.AsyncClient:
    app = create_app(Bridge(), TOKEN, opener=opener)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7870")


@pytest.mark.anyio
async def test_pages_load_without_the_token_and_hold_none() -> None:
    async with client() as http:
        for path in ("/voice", "/settings", "/assets/voice.js", "/assets/settings.js", "/assets/style.css"):
            reply = await http.get(path)
            assert reply.status_code == 200, path
            assert TOKEN not in reply.text
            assert "script-src 'self'" in reply.headers["content-security-policy"]
        assert (await http.get("/assets/../app.py")).status_code == 401  # leaves /assets/, so it needs the token
        assert (await http.get("/assets/prompt.md")).status_code == 404  # only the listed files
        assert (await http.get("/control/settings")).status_code == 401
        assert (await http.post("/voice", json={})).status_code == 401


@pytest.mark.anyio
async def test_settings_never_show_the_key(saved: Path) -> None:
    async with client() as http:
        shown = (await http.get("/control/settings", headers=AUTH)).json()
        assert "openrouter_api_key" not in shown and shown["openrouter_api_key_set"] is True
        assert "sk-or-secret" not in str(shown)

        changed = await http.post("/control/settings", headers=AUTH, json={"openrouter_api_key": "", "tts_voice": "am_adam"})
        assert changed.status_code == 200 and changed.json()["tts_voice"] == "am_adam"
        assert settings_module.load(saved) == Settings(openrouter_api_key="sk-or-secret", tts_voice="am_adam")

        assert (await http.post("/control/settings", headers=AUTH, json={"shell": "rm"})).status_code == 400
        assert (await http.post("/control/settings", headers=AUTH, json={"tts_voice": 3})).status_code == 400


def test_the_voice_window_opens_once() -> None:
    browser = Browser()
    opener = Opener("http://127.0.0.1:7870", TOKEN, browser)
    assert opener.open("voice")
    assert not opener.open("voice")  # a second /voice-relay right after
    assert opener.open("settings") and opener.open("settings")  # the settings page opens on every ask
    assert browser.urls == ["http://127.0.0.1:7870/voice#test-token", *["http://127.0.0.1:7870/settings#test-token"] * 2]

    opener.opened.clear()
    assert not opener.open("voice", connected=True)  # a connected window is already open
    with pytest.raises(ValueError, match="page"):
        opener.open("evil")


@pytest.mark.anyio
async def test_open_route() -> None:
    browser = Browser()
    async with client(Opener("http://127.0.0.1:7870", TOKEN, browser)) as http:
        assert (await http.post("/control/open", headers=AUTH, json={"page": "voice"})).json() == {"opened": True}
        assert (await http.post("/control/open", headers=AUTH, json={"page": "x"})).status_code == 400
    assert len(browser.urls) == 1


def test_page_files_exist() -> None:
    for name in [*pages.PAGES.values(), *pages.ASSETS]:
        assert (pages.WEB / name).is_file(), name

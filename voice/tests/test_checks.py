from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from voice_relay_opencode.checks import KOKORO_FILES, problems
from voice_relay_opencode.settings import Settings


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def kokoro(tmp_path: Path) -> Path:
    folder = tmp_path / "kokoro"
    folder.mkdir()
    for name in KOKORO_FILES:
        (folder / name).write_bytes(b"x")
    return folder


def providers(*, stt: int = 200, key: int = 200, model: int = 200, down: bool = False) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("refused", request=request)
        if request.url.host == "127.0.0.1":
            return httpx.Response(stt)
        return httpx.Response(key if request.url.path.endswith("/key") else model)

    return httpx.MockTransport(answer)


def settings(tmp_path: Path, **changed: str) -> Settings:
    return Settings(**{"openrouter_api_key": "sk-test", "projects": str(tmp_path), **changed})


@pytest.mark.anyio
async def test_working_setup_has_no_problems(tmp_path: Path, kokoro: Path) -> None:
    found = await problems(lambda: settings(tmp_path), providers(), kokoro)
    assert found == []


@pytest.mark.anyio
async def test_each_broken_provider_is_named(tmp_path: Path, kokoro: Path) -> None:
    found = await problems(lambda: settings(tmp_path, openrouter_api_key=""), providers(stt=500), kokoro)
    assert any("speech-to-text" in problem and "500" in problem for problem in found)
    assert any("No OpenRouter key" in problem for problem in found)
    refused = await problems(lambda: settings(tmp_path), providers(key=401, model=404), kokoro)
    assert any("refuses the saved key" in problem for problem in refused)
    assert any("no model called" in problem for problem in refused)


@pytest.mark.anyio
async def test_unreachable_servers_and_missing_files(tmp_path: Path) -> None:
    found = await problems(lambda: settings(tmp_path, projects=str(tmp_path / "gone")), providers(down=True), tmp_path)
    assert any("does not answer" in problem and "speech-to-text" in problem for problem in found)
    assert any("OpenRouter does not answer" in problem for problem in found)
    assert any("Kokoro voice is not downloaded" in problem for problem in found)
    assert any("No projects folder" in problem for problem in found)


@pytest.mark.anyio
async def test_the_key_never_appears_in_a_problem(tmp_path: Path, kokoro: Path) -> None:
    found = await problems(lambda: settings(tmp_path), providers(key=401), kokoro)
    assert found and all("sk-test" not in problem for problem in found)

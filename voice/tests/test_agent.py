from __future__ import annotations

from pathlib import Path

import pytest

from voice_relay_opencode.agent import Agent, note
from voice_relay_opencode.bridge import Bridge, Event
from voice_relay_opencode.launcher import Launcher
from voice_relay_opencode.settings import Settings, load, save


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_tools_reach_the_named_session() -> None:
    bridge = Bridge()
    bridge.link("ses_a", "api", "/p/api")
    agent = Agent(bridge, Launcher(lambda folder, command: None))

    assert await agent.call("send_task", {"session": "api", "task": "run the tests"}) == {"sent_to": "api"}
    assert await bridge.next("ses_a", 1) == {"kind": "task", "text": "run the tests"}
    assert await agent.call("stop_turn", {"session": "api"}) == {"stopping": "api"}
    assert (await bridge.next("ses_a", 1) or {})["kind"] == "abort"
    listed = await agent.call("list_sessions", {})
    assert [s["name"] for s in listed["sessions"]] == ["api"]


@pytest.mark.anyio
async def test_tool_errors_come_back_as_words() -> None:
    agent = Agent(Bridge(), Launcher(lambda folder, command: None))
    unknown = await agent.call("send_task", {"session": "web", "task": "x"})
    assert "no single linked session" in unknown["error"]
    assert await agent.call("send_task", {"task": "x"}) == {"error": "missing argument session"}


def test_answers_and_approvals_speak_progress_does_not() -> None:
    answer, speak = note(Event("answer", "api", "All 12 tests pass."))
    assert speak and "api finished" in answer and "All 12 tests pass." in answer
    assert note(Event("waiting", "api", "shell rm -rf build"))[1] is True
    assert note(Event("progress", "api", "tools: shell ls"))[1] is False
    assert note(Event("typed", "api", "hello"))[1] is False


def test_long_answers_are_cut() -> None:
    line, _ = note(Event("answer", "api", "x" * 10_000))
    assert line.endswith("(cut)]") and len(line) < 3_200


def test_settings_round_trip_privately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = tmp_path / "settings.env"
    assert load(path) == Settings()
    save(Settings(openrouter_api_key="sk-or-'quoted'", tts_voice="am_adam"), path)
    assert load(path).openrouter_api_key == "sk-or-'quoted'"
    assert load(path).tts_voice == "am_adam"
    assert path.stat().st_mode & 0o777 == 0o600


def test_environment_key_fills_a_missing_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    assert load(tmp_path / "none.env").openrouter_api_key == "from-env"

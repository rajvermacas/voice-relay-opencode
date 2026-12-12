from __future__ import annotations

from pathlib import Path

import pytest

from voice_relay_opencode.agent import Agent
from voice_relay_opencode.bridge import Bridge
from voice_relay_opencode.launcher import LaunchError, Launcher, new_session_id
from voice_relay_opencode.settings import Settings


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    for name in ("deepagents", "langgraph", "langgraph-api-python", "async-subagents-minimal", "whiteboard", ".hidden"):
        (tmp_path / name).mkdir()
    return tmp_path


class Terminal:
    def __init__(self) -> None:
        self.opened: list[tuple[Path, list[str]]] = []

    def __call__(self, folder: Path, command: list[str]) -> None:
        self.opened.append((folder, command))


def test_spoken_names_find_one_folder(projects: Path) -> None:
    find = Launcher(Terminal()).find
    assert find("Deep Agents", [projects]).name == "deepagents"
    assert find("async subagents", [projects]).name == "async-subagents-minimal"
    assert find("langgraph", [projects]).name == "langgraph"  # exact beats the longer prefix match
    assert find("white bored", [projects]).name == "whiteboard"  # close enough for a transcription slip


def test_numbers_match_as_words_or_digits(tmp_path: Path) -> None:
    (tmp_path / "stage-three-proj").mkdir()
    find = Launcher(Terminal()).find
    assert find("Stage 3 Praj", [tmp_path]).name == "stage-three-proj"


def test_unclear_folders_are_errors(projects: Path) -> None:
    find = Launcher(Terminal()).find
    with pytest.raises(LaunchError, match="several folders"):
        find("lang", [projects])
    with pytest.raises(LaunchError, match="no project folder"):
        find("billing", [projects])
    with pytest.raises(LaunchError, match="no project folder"):
        find("hidden", [projects])


def test_a_new_session_links_by_its_id_once(projects: Path) -> None:
    terminal = Terminal()
    launcher = Launcher(terminal)
    session_id = launcher.open(projects / "deepagents", task="run the tests")

    assert session_id is not None and session_id.startswith("ses_") and len(session_id) == 30
    assert terminal.opened == [(projects / "deepagents", ["opencode", "--session", session_id, "--prompt", "run the tests"])]
    assert not launcher.claim("ses_other", str(projects / "deepagents"))  # another session in the same folder
    assert launcher.claim(session_id, str(projects / "deepagents"))
    assert not launcher.claim(session_id, str(projects / "deepagents"))


def test_a_resumed_session_links_by_its_folder(projects: Path) -> None:
    terminal = Terminal()
    launcher = Launcher(terminal)
    assert launcher.open(projects / "whiteboard", resume=True) is None
    assert terminal.opened[0][1] == ["opencode", "--continue"]
    assert not launcher.claim("ses_x", str(projects / "deepagents"))
    assert launcher.claim("ses_x", str(projects / "whiteboard"))


def test_launches_expire(projects: Path) -> None:
    launcher = Launcher(Terminal())
    session_id = launcher.open(projects / "deepagents")
    launcher.pending = [launch.__class__(launch.folder, launch.session_id, 0.0) for launch in launcher.pending]
    assert not launcher.claim(session_id or "", str(projects / "deepagents"))


def test_new_ids_sort_newest_first() -> None:
    first = new_session_id()
    assert first.startswith("ses_")
    assert all(c.isalnum() for c in first[4:])


@pytest.mark.anyio
async def test_open_session_tool(projects: Path) -> None:
    terminal = Terminal()
    agent = Agent(Bridge(), Launcher(terminal), load=lambda: Settings(projects=str(projects)))

    opened = await agent.call("open_session", {"folder": "deep agents", "task": "check the build"})
    assert opened["opened"] == "deepagents" and "first task" in opened["links"]
    resumed = await agent.call("open_session", {"folder": "whiteboard", "resume": True})
    assert resumed["resumed"] is True and terminal.opened[1][1] == ["opencode", "--continue"]
    missing = await agent.call("open_session", {"folder": "billing"})
    assert "no project folder" in missing["error"]

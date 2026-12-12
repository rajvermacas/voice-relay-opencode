from __future__ import annotations

from voice_relay_opencode.pages import Opener
from voice_relay_opencode.tray import Status, look, menu_lines

API = {"name": "api", "running": False, "waiting": None}


def test_color_follows_the_most_urgent_state() -> None:
    assert look(Status())[0] == "idle"
    assert look(Status(connected=True, sessions=[API]))[0] == "listening"
    working = {**API, "running": True}
    assert look(Status(connected=True, sessions=[working])) == ("working", "api is working")
    waiting = {**API, "running": True, "waiting": "shell rm -rf build"}
    assert look(Status(sessions=[working, {**waiting, "name": "web"}]))[0] == "waiting"
    assert look(Status(connected=True, sessions=[waiting], problems=["No OpenRouter key"])) == (
        "problem",
        "No OpenRouter key",
    )


def test_menu_lists_each_session_with_what_it_does() -> None:
    assert menu_lines(Status()) == ["No session is linked"]
    sessions = [API, {**API, "name": "web", "running": True}, {**API, "name": "db", "waiting": "shell ls"}]
    assert menu_lines(Status(sessions=sessions)) == ["api — idle", "web — working", "db — waits: shell ls"]


def test_the_menu_opens_the_voice_window_even_when_one_is_up() -> None:
    opened: list[str] = []
    opener = Opener("http://127.0.0.1:7870", "t", opened.append)
    assert not opener.open("voice", connected=True)
    assert opener.open("voice", connected=True, force=True)
    assert opened == ["http://127.0.0.1:7870/voice#t"]

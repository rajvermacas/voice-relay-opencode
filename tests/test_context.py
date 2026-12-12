from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from voice_relay import context
from voice_relay.bridge import Bridge
from voice_relay.context import Voice
from voice_relay.sessions import CLAUDE, OPENCODE


def test_the_voice_gauge_counts_its_messages_against_its_window() -> None:
    voice = Voice()
    assert voice.state() is None  # no voice window yet
    voice.begin(40_000, [{"role": "user", "content": "x" * 400}], prompt="y" * 400)
    assert voice.state() == {"used": 208, "total": 40000}  # the message, the prompt, the framing
    voice.bind(
        _Context([{"role": "user", "content": "x" * 400}, {"role": "agent", "content": "y" * 800}])
    )
    assert voice.state() == {"used": 412, "total": 40000}
    voice.reset()
    assert voice.state() is None


class _Context:
    """A stand-in for pipecat's LLMContext: the live messages the gauge reads."""

    def __init__(self, messages: list[dict[str, object]]) -> None:
        self._messages = messages

    def get_messages(self) -> list[dict[str, object]]:
        return self._messages


def test_the_gauge_follows_a_summary_that_shortens_the_context() -> None:
    voice = Voice()
    voice.begin(1_000_000, [])
    voice.bind(_Context([{"role": "user", "content": "z" * 400_000}]))
    assert voice.state() == {"used": 100_004, "total": 1_000_000}
    voice.bind(_Context([{"role": "user", "content": "Summary of the voice session so far"}]))
    assert voice.state() == {"used": 12, "total": 1_000_000}  # the summary replaced the messages


def test_the_voice_gauge_falls_back_to_a_200k_floor() -> None:
    voice = Voice()
    voice.begin(None, [])
    assert voice.state() == {"used": 0, "total": 200_000}


def database(path: Path, rows: list[tuple[str, str, str, dict[str, object] | None]]) -> None:
    """An OpenCode-shaped store: session id, directory, message type, and token counts."""
    connection = sqlite3.connect(path)
    connection.execute("create table session_v2 (id text primary key, directory text not null)")
    connection.execute(
        "create table session_message (session_id text, type text, data text, time_created integer)"
    )
    for index, (session_id, folder, kind, tokens) in enumerate(rows):
        connection.execute(
            "insert or ignore into session_v2 (id, directory) values (?, ?)", (session_id, folder)
        )
        data = json.dumps({"type": kind, "tokens": tokens})
        connection.execute(
            "insert into session_message values (?, 'assistant', ?, ?)",
            (session_id, data, index),
        )
    connection.commit()
    connection.close()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "opencode.db"
    monkeypatch.setattr(context, "OPENCODE_DB", path)
    return path


def test_two_opencode_sessions_in_one_folder_each_get_their_own_figure(store: Path) -> None:
    database(
        store,
        [
            (
                "ses_a",
                "/work/shop",
                "assistant",
                {"input": 100, "cache": {"read": 900, "write": 0}},
            ),
            ("ses_b", "/work/shop", "assistant", {"input": 50, "cache": {"read": 450, "write": 0}}),
        ],
    )
    bridge = Bridge(interval=0)
    bridge.sessions.link("ses_a", "shop", "/work/shop", OPENCODE)
    bridge.sessions.link("ses_b", "shop 2", "/work/shop", OPENCODE)
    assert context.used(bridge.sessions["ses_a"]) == 1000
    assert context.used(bridge.sessions["ses_b"]) == 500


def test_the_newest_complete_message_counts_and_a_running_one_is_skipped(store: Path) -> None:
    database(
        store,
        [
            ("ses_a", "/work/shop", "assistant", {"input": 10, "cache": {"read": 90, "write": 0}}),
            ("ses_a", "/work/shop", "assistant", None),  # still running: no counts
        ],
    )
    bridge = Bridge(interval=0)
    bridge.sessions.link("ses_a", "shop", "/work/shop", OPENCODE)
    assert context.used(bridge.sessions["ses_a"]) == 100


def test_a_malformed_row_and_a_missing_store_give_no_figure(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = sqlite3.connect(store)
    connection.execute(
        "create table session_message (session_id text, type text, data text, time_created integer)"
    )
    connection.execute("insert into session_message values ('ses_a', 'assistant', '{cut short', 1)")
    connection.commit()
    connection.close()
    bridge = Bridge(interval=0)
    bridge.sessions.link("ses_a", "shop", "/work/shop", OPENCODE)
    assert context.used(bridge.sessions["ses_a"]) is None

    monkeypatch.setattr(context, "OPENCODE_DB", store.parent / "none.db")
    assert context.used(bridge.sessions["ses_a"]) is None


def test_claude_sessions_have_no_figure() -> None:
    bridge = Bridge(interval=0)
    bridge.sessions.link("claude", "shop", "/work/shop", CLAUDE)
    assert context.used(bridge.sessions["claude"]) is None

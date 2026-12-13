from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from loguru import logger
from pipecat.frames.frames import Frame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_context_summarizer import SummaryAppliedEvent
from pipecat.processors.aggregators.llm_response_universal import LLMAssistantAggregator
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import SleepFrame, run_test

from voice_relay import bridge as bridge_module
from voice_relay import history as history_module
from voice_relay import routes, services, sessions, terminal
from voice_relay.bridge import QUOTE, STOPPED, Bridge
from voice_relay.history import COMPACTED, History
from voice_relay.processors import Microphone
from voice_relay.run import compacted
from voice_relay.sessions import ABORT, CLAUDE, CLOSE, CONTEXT, OPENCODE, TASK
from voice_relay.settings import Service

TOKEN = "secret"
BASE = "http://127.0.0.1:7860"
HEADERS = {"authorization": f"Bearer {TOKEN}", "x-claude-session": "session-1"}


class Worker:
    turn_tracking_observer = None

    def __init__(self) -> None:
        self.frames: list[Any] = []

    async def queue_frame(self, frame: Any) -> None:
        self.frames.append(frame)


class Call:
    def __init__(self, **arguments: Any) -> None:
        self.arguments = arguments
        self.result: Any = None

    async def result_callback(self, result: Any) -> None:
        self.result = result


async def voiced(*names: str) -> tuple[Bridge, Worker]:
    """A bridge with a voice worker and one linked session per name, history requests taken."""
    bridge, worker = Bridge(interval=0), Worker()
    bridge.attach(worker)  # type: ignore[arg-type]
    for name in names:
        await bridge.link(name, name, "")
        assert (await bridge.sessions[name].next(1)) == {"kind": CONTEXT, "text": ""}
    worker.frames.clear()
    return bridge, worker


async def test_a_task_goes_to_the_only_session_without_a_name() -> None:
    bridge = Bridge(interval=0)
    call = Call(text="run the lint")
    await bridge._send_task(call)  # type: ignore[arg-type]
    assert call.result.startswith("not sent: no Claude Code or OpenCode session")

    bridge, _ = await voiced("shop")
    await bridge._send_task(call)  # type: ignore[arg-type]
    assert (await bridge.sessions["shop"].next(1)) == {
        "kind": TASK,
        "text": QUOTE.format(text="run the lint"),
    }
    await bridge._abort(Call(then="fix only the lint"))  # type: ignore[arg-type]
    assert (await bridge.sessions["shop"].next(1)) == {"kind": ABORT, "text": ""}
    assert (await bridge.sessions["shop"].next(1)) == {
        "kind": TASK,
        "text": QUOTE.format(text="fix only the lint"),
    }
    assert await bridge.answer(bridge.sessions["shop"], STOPPED)
    assert bridge.sessions["shop"].running  # the new instructions wait to run


async def test_with_two_sessions_a_task_needs_a_name_and_reaches_that_session_only() -> None:
    bridge, _ = await voiced("shop", "voice-relay")
    unnamed, unknown = Call(text="run the tests"), Call(text="run the tests", session="billing")
    await bridge._send_task(unnamed)  # type: ignore[arg-type]
    await bridge._send_task(unknown)  # type: ignore[arg-type]
    assert "shop, voice-relay" in unnamed.result and "billing" in unknown.result

    await bridge._send_task(Call(text="run the tests", session="Voice Relay"))  # type: ignore[arg-type]
    assert (await bridge.sessions["voice-relay"].next(1))["kind"] == TASK  # type: ignore[index]
    assert (await bridge.sessions["shop"].next(0.01)) is None


async def test_an_answer_drops_only_its_session_progress() -> None:
    bridge, worker = await voiced("shop", "api")
    bridge.interval = 60
    bridge.progress(bridge.sessions["shop"], "runs make lint")
    bridge.progress(bridge.sessions["api"], "reads the log")
    assert await bridge.answer(bridge.sessions["shop"], "done")
    bridge.interval, bridge._narrated = 0, 0.0
    await asyncio.sleep(0)
    (answer,) = worker.frames
    assert answer.run_llm and answer.messages[0]["content"].startswith(
        "Claude Code in shop finished"
    )
    state = [{k: s[k] for k in ("name", "running", "waiting", "last")} for s in bridge.state()]
    assert state == [
        {"name": "shop", "running": False, "waiting": False, "last": "done"},
        {"name": "api", "running": True, "waiting": False, "last": "reads the log"},
    ]
    assert [line for _, line in bridge._progress] == ["reads the log"]


async def test_progress_from_two_sessions_speaks_in_one_narration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bridge_module, "QUIET_SECONDS", 0)
    bridge, worker = await voiced("shop", "api")
    bridge.progress(bridge.sessions["shop"], "runs make lint")
    bridge.progress(bridge.sessions["api"], "reads the log")
    await asyncio.sleep(0.01)
    (frame,) = worker.frames
    assert "shop: runs make lint\napi: reads the log" in frame.messages[0]["content"]


async def test_progress_waits_for_the_reply_to_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "QUIET_SECONDS", 0)
    monkeypatch.setattr(bridge_module, "REPLY_SECONDS", 0.05)
    bridge, worker = await voiced("shop", "api")
    assert await bridge.answer(bridge.sessions["shop"], "done")
    bridge.progress(bridge.sessions["api"], "reads the log")
    await asyncio.sleep(0.01)
    assert len(worker.frames) == 1
    await asyncio.sleep(0.1)
    assert "api: reads the log" in worker.frames[1].messages[0]["content"]


async def test_open_session_works_after_every_session_has_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("shop", "api"):
        (tmp_path / name).mkdir()
    opened: list[Path] = []
    monkeypatch.setattr(terminal, "open_claude", lambda folder, **how: opened.append(folder))
    bridge, _ = await voiced()
    await bridge.link("session-1", "shop", str(tmp_path / "shop"))
    await bridge.unlink("session-1")  # the operator closed it, or the client reloaded and left
    assert bridge.sessions.live() == []

    call = Call(folder="api")  # no session is linked: the remembered root still finds it
    await bridge._open_session(call)  # type: ignore[arg-type]
    assert opened == [(tmp_path / "api").resolve()]
    assert "api" in call.result

    fresh = Bridge(interval=0)  # a new server remembers too: the roots are on disk
    await fresh._open_session(Call(folder="shop"))  # type: ignore[arg-type]


async def test_open_session_opens_the_spoken_folder_and_its_link_gets_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("shop", "voice-relay", "voice-notes"):
        (tmp_path / name).mkdir()
    opened: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        terminal, "open_claude", lambda folder, **how: opened.append((folder, how["resume"]))
    )
    bridge, _ = await voiced()
    await bridge.link("shop", "shop", str(tmp_path / "shop"))

    several = Call(folder="voice")
    await bridge._open_session(several)  # type: ignore[arg-type]
    assert "voice-notes, voice-relay" in several.result
    await bridge._open_session(Call(folder="Voice Relay", task="run the tests", resume=True))  # type: ignore[arg-type]
    assert opened == [((tmp_path / "voice-relay").resolve(), True)]

    await bridge.link("new", "voice-relay", str(tmp_path / "voice-relay"))
    assert (await bridge.sessions["new"].next(1)) == {"kind": CONTEXT, "text": ""}
    assert (await bridge.sessions["new"].next(1)) == {
        "kind": TASK,
        "text": QUOTE.format(text="run the tests"),
    }


async def test_an_opencode_session_opened_by_voice_claims_its_link_and_starts_with_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "shop").mkdir()
    opened: list[tuple[str, str]] = []
    monkeypatch.setattr(
        terminal,
        "open_opencode",
        lambda folder, session_id, **how: opened.append((session_id, how["prompt"])),
    )
    bridge, worker = await voiced()
    await bridge.link("shop", "shop", str(tmp_path / "shop"))
    folder = str((tmp_path / "shop").resolve())

    call = Call(folder="shop", agent="opencode", task="run the tests")
    await bridge._open_session(call)  # type: ignore[arg-type]
    [(session_id, prompt)] = opened
    assert session_id.startswith("ses_") and prompt == QUOTE.format(text="run the tests")
    assert "OpenCode in shop" in call.result
    assert await bridge.claim("ses_other", "", "shop") is None  # a session the voice did not open
    assert await bridge.claim(session_id, folder, "shop") == "shop 2"
    assert bridge.sessions[session_id].running and bridge.sessions[session_id].agent == "OpenCode"
    assert await bridge.claim(session_id, folder, "shop") is None  # once only

    await bridge.answer(bridge.sessions[session_id], "all green")
    assert (
        worker.frames[-1].messages[0]["content"].startswith("OpenCode in shop 2 finished its turn")
    )

    await bridge._open_session(Call(folder="shop", agent="opencode", resume=True))  # type: ignore[arg-type]
    assert opened[-1] == ("", "")
    assert await bridge.claim("ses_continued", folder, "shop") == "shop 3"  # by folder on resume
    assert not bridge.sessions["ses_continued"].running


def mounted(bridge: Bridge, history: History) -> FastAPI:
    app = FastAPI()
    routes.mount(
        app,
        bridge=bridge,
        microphone=Microphone(),
        history=history,
        token=TOKEN,
        port=7860,
        poll=0.05,
    )
    return app


async def test_routes_refuse_other_websites_a_wrong_token_and_an_unknown_session(
    tmp_path: Path,
) -> None:
    bridge = Bridge(interval=0)
    app = mounted(bridge, History(tmp_path / "history.jsonl"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        body = {"name": "shop", "cwd": ""}
        evil = {**HEADERS, "origin": "https://evil.example"}
        assert (await client.post("/claude/link", headers=evil, json=body)).status_code == 403
        rebound = {**HEADERS, "host": "evil.example:7860"}
        assert (await client.get("/claude/health", headers=rebound)).status_code == 403
        wrong = {**HEADERS, "authorization": "Bearer other"}
        assert (await client.post("/claude/link", headers=wrong, json=body)).status_code == 401
        assert (await client.get("/claude/next", headers=HEADERS)).status_code == 409

        assert (await client.post("/claude/link", headers=HEADERS, json=body)).json() == {
            "name": "shop"
        }
        other = {**HEADERS, "x-claude-session": "session-2"}
        assert (await client.post("/claude/link", headers=other, json=body)).json() == {
            "name": "shop 2"
        }
        assert (await client.get("/claude/next", headers=HEADERS)).status_code == 204
        answer = await client.post("/claude/answer", headers=HEADERS, json={"answer": "ok"})
        assert answer.status_code == 202  # no voice client: kept out of the 409 that relinks
        broken = await client.post("/claude/answer", headers=HEADERS, content=b"{not json")
        assert broken.status_code == 400
        assert (await client.post("/claude/unlink", headers=HEADERS)).status_code == 204
        assert (await client.get("/claude/next", headers=HEADERS)).status_code == 409


async def test_desktop_state_carries_the_voice_and_session_context(tmp_path: Path) -> None:
    bridge = Bridge(interval=0)
    bridge.context.begin(40_000, [{"role": "user", "content": "x" * 400}])
    bridge.sessions.link("session-1", "shop", str(tmp_path), CLAUDE)
    app = mounted(bridge, History(tmp_path / "history.jsonl"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        state = (await client.get("/desktop/state", headers=HEADERS)).json()
        assert state["context"] == {"used": 104, "total": 40000}
        assert state["sessions"][0]["context"] is None  # Claude Code: no readable figure


async def test_a_held_task_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "HOLD_SECONDS", 0.0)
    bridge, _ = await voiced()
    bridge.sessions.hold(tmp_path, "run the tests")
    await bridge.link("late", "late", str(tmp_path))
    assert (await bridge.sessions["late"].next(1))["kind"] == CONTEXT  # type: ignore[index]
    assert (await bridge.sessions["late"].next(0.01)) is None


async def test_the_voice_window_lists_searches_and_opens_conversations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history_module, "QUIET_SECONDS", 0)  # every reconnect starts afresh
    history = History(tmp_path / "history.jsonl")
    history.add("agent", "Hello.")  # the greeting: the operator's first words make the title
    history.add("you", "Tell shop to run the  lint")
    history.add("agent", "Sent to shop.")
    history.add("you", "  ")  # an empty turn is not saved
    history.begin()  # a voice window connected again, after a quiet
    history.add("you", "And the tests?", typed=True)
    app = mounted(Bridge(interval=0), history)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        listed = (await client.get("/desktop/history", headers=HEADERS)).json()["conversations"]
        assert [(c["title"], c["lines"]) for c in listed] == [
            ("And the tests?", 1),
            ("Tell shop to run the lint", 3),
        ]
        found = await client.get("/desktop/history", headers=HEADERS, params={"q": "SHOP lint"})
        assert [c["title"] for c in found.json()["conversations"]] == ["Tell shop to run the lint"]
        opened = await client.get(f"/desktop/history/{listed[1]['id']}", headers=HEADERS)
        assert [(line["who"], line["text"]) for line in opened.json()["lines"]] == [
            ("agent", "Hello."),
            ("you", "Tell shop to run the lint"),
            ("agent", "Sent to shop."),
        ]
        wrong = {**HEADERS, "authorization": "Bearer other"}
        assert (await client.get("/desktop/history", headers=wrong)).status_code == 401
        path = f"/desktop/history/{listed[0]['id']}"
        assert (await client.get(path, headers=wrong)).status_code == 401


async def test_close_stops_the_turn_then_the_mod_unlinks_that_session_only() -> None:
    bridge, worker = await voiced("shop", "api")
    unnamed, unknown = Call(), Call(session="billing")
    await bridge._close_session(unnamed)  # type: ignore[arg-type]
    await bridge._close_session(unknown)  # type: ignore[arg-type]
    assert "shop, api" in unnamed.result and "billing" in unknown.result
    assert await bridge.sessions["shop"].next(0.01) is None

    await bridge._close_session(Call(session="shop"))  # type: ignore[arg-type]
    session = bridge.sessions["shop"]
    assert session.closing and not session.running
    # only CLOSE is queued, never an abort ahead of it: a poll loop awaiting a slow
    # turn-cancel before fetching the next command would leave the session linked
    assert (await session.next(1)) == {"kind": CLOSE, "text": ""}
    assert await bridge.sessions["api"].next(0.01) is None
    await bridge._close_session(Call(session="shop"))  # type: ignore[arg-type]
    assert (await session.next(1)) == {"kind": CLOSE, "text": ""}  # a repeat close re-queues it

    bridge.progress(session, "runs the lint")  # its reports drop while it closes
    assert bridge._progress == []
    assert await bridge.answer(session, "done")
    refused = Call(text="run the tests", session="shop")
    await bridge._send_task(refused)  # type: ignore[arg-type]
    assert refused.result == "not sent: shop is closing"
    assert worker.frames == []

    await bridge.unlink("shop")  # the mod's unlink after the close command
    assert "shop" not in bridge.sessions
    assert [s["name"] for s in bridge.state()] == ["api"]
    assert worker.frames[-1].messages[0]["content"].endswith("Claude Code in api.")


async def test_a_session_closed_by_voice_stays_closed_until_the_operator_links_it() -> None:
    bridge = Bridge(interval=0)
    await bridge.link("session-1", "shop", "")
    app = mounted(bridge, History(Path("/nonexistent/history.jsonl")))
    transport = httpx.ASGITransport(app=app)
    body = {"name": "shop", "cwd": ""}
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await bridge.close(bridge.sessions["session-1"])
        # a reload relinking before the unlink arrives cannot revive the closing session
        restore = {**body, "restore": True}
        assert (await client.post("/claude/link", headers=HEADERS, json=restore)).status_code == 410
        bridge.sessions["session-1"].polled = 0.0  # its client missed the close and stopped polling
        await bridge.close(bridge.sessions["session-1"])  # a repeat close drops it here
        assert "session-1" not in bridge.sessions

        # the client's next poll learns it was closed, and a relink of its own is refused
        assert (await client.get("/claude/next", headers=HEADERS)).status_code == 410
        restore = {**body, "restore": True}
        assert (await client.post("/claude/link", headers=HEADERS, json=restore)).status_code == 410
        assert "session-1" not in bridge.sessions

        # the operator's own /voice-relay links it again
        assert (await client.post("/claude/link", headers=HEADERS, json=body)).status_code == 200
        assert (await client.get("/claude/next", headers=HEADERS)).status_code == 204


async def test_a_closed_session_that_goes_stale_stays_closed_after_a_restart() -> None:
    bridge = Bridge(interval=0)
    await bridge.link("session-1", "shop", "")
    await bridge.close(bridge.sessions["session-1"])
    bridge.sessions["session-1"].polled = 0.0  # its client missed the close and went quiet
    assert bridge.sessions.prune()
    assert bridge.sessions.closed("session-1")

    restarted = sessions.Sessions()  # the server stopped when idle; the next one reads the file
    assert restarted.closed("session-1")
    restarted.link("session-1", "shop", "")  # the operator's own /voice-relay
    assert not sessions.Sessions().closed("session-1")


def test_old_or_broken_close_records_are_ignored(closed_sessions: Path) -> None:
    old = time.time() - sessions.CLOSED_SECONDS - 1
    closed_sessions.write_text(f'{{"old": {old}, "bad": "x"}}', encoding="utf-8")
    assert not sessions.Sessions().closed("old")
    assert not sessions.Sessions().closed("bad")
    closed_sessions.write_text("not json", encoding="utf-8")
    assert not sessions.Sessions().closed("old")


async def test_sound_turns_off_and_on_apart_from_the_microphone() -> None:
    app = mounted(Bridge(interval=0), History(Path("/nonexistent/history.jsonl")))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        state = (await client.get("/desktop/state", headers=HEADERS)).json()
        assert (state["sound"], state["muted"]) == (True, False)
        off = await client.post("/desktop/sound", headers=HEADERS, json={"sound": False})
        assert off.status_code == 204
        state = (await client.get("/desktop/state", headers=HEADERS)).json()
        assert (state["sound"], state["muted"]) == (False, False), "the mic stays on"
        await client.post("/desktop/sound", headers=HEADERS, json={"sound": True})
        assert (await client.get("/desktop/state", headers=HEADERS)).json()["sound"] is True
        bad = await client.post("/desktop/sound", headers=HEADERS, json={"sound": "off"})
        assert bad.status_code == 400
        wrong = {**HEADERS, "authorization": "Bearer nope"}
        denied = await client.post("/desktop/sound", headers=wrong, json={"sound": False})
        assert denied.status_code == 401


async def test_the_stop_button_aborts_a_turn() -> None:
    bridge = Bridge(interval=0)
    await bridge.link("session-1", "shop", "")
    app = mounted(bridge, History(Path("/nonexistent/history.jsonl")))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        bridge.sessions["session-1"].polled = time.monotonic()  # it polls: live
        stop = await client.post("/desktop/stop", headers=HEADERS, json={"name": "shop"})
        assert stop.status_code == 204
        assert (await bridge.sessions["session-1"].next(0.01)) == {"kind": ABORT, "text": ""}
        missing = await client.post("/desktop/stop", headers=HEADERS, json={"name": "nope"})
        assert missing.status_code == 409


async def test_the_close_button_stops_the_turn_and_queues_the_unlink() -> None:
    bridge = Bridge(interval=0)
    await bridge.link("session-1", "shop", "")
    app = mounted(bridge, History(Path("/nonexistent/history.jsonl")))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        bridge.sessions["session-1"].polled = time.monotonic()  # it polls: live
        close = await client.post("/desktop/close", headers=HEADERS, json={"name": "shop"})
        assert close.status_code == 204
        assert (await bridge.sessions["session-1"].next(0.01)) == {"kind": CLOSE, "text": ""}
        missing = await client.post("/desktop/close", headers=HEADERS, json={"name": "nope"})
        assert missing.status_code == 409


def test_history_survives_a_new_server_and_trims_its_oldest_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history_module, "KEPT_LINES", 10)
    path = tmp_path / "history.jsonl"
    for number in range(13):
        History(path).add("agent", f"line {number}")
    with path.open("a") as file:
        file.write('{"cut short\n')  # a crash mid-line loses that line alone
    history = History(path)  # each server start began its own conversation
    kept = [c["title"] for c in history.conversations()]
    texts = [
        line["text"] for c in reversed(history.conversations()) for line in history.lines(c["id"])
    ]
    assert texts == [f"line {n}" for n in range(3, 13)] and len(kept) == 10
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_reconnect_continues_a_recent_conversation_and_a_quiet_one_starts_afresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = History(tmp_path / "history.jsonl")
    history.add("you", "Run the lint")
    first = history.current
    history.begin()  # the page reloaded a moment later
    assert history.said == 1
    history.add("you", "And the tests")
    assert history.current == first and history.said == 2
    assert [c["lines"] for c in history.conversations()] == [2]
    later = time.time() + history_module.QUIET_SECONDS + 1
    monkeypatch.setattr(history_module.time, "time", lambda: later)
    history.begin()  # back after a long quiet
    assert history.said == 0
    history.add("you", "Good morning")
    assert history.current == later
    assert [c["title"] for c in history.conversations()] == ["Good morning", "Run the lint"]


def test_a_reconnect_gives_the_agent_its_conversation_back_and_new_starts_clean(
    tmp_path: Path,
) -> None:
    history = History(tmp_path / "history.jsonl")
    assert history.begin() == []  # nothing saved yet
    history.add("you", "My fruit is quince")
    history.add("agent", "Noted.")
    recalled = history.begin()  # the page reloaded
    assert [(line["who"], line["text"]) for line in recalled] == [
        ("you", "My fruit is quince"),
        ("agent", "Noted."),
    ]
    old = history.current
    history.fresh()  # the New conversation button
    assert history.current != old and history.said == 0
    assert history.begin() == []  # the reconnect after it keeps the new, empty conversation
    history.add("you", "Hello again")
    assert [c["title"] for c in history.conversations()] == ["Hello again", "My fruit is quince"]


class _Llm:
    """The voice LLM as a tool handler sees it: the frames it pushes on."""

    def __init__(self) -> None:
        self.pushed: list[tuple[Frame, FrameDirection]] = []

    async def push_frame(self, frame: Frame, direction: FrameDirection) -> None:
        self.pushed.append((frame, direction))


async def test_compact_context_says_a_short_conversation_has_nothing_to_compact() -> None:
    call, llm = Call(), _Llm()
    call.llm = llm  # type: ignore[attr-defined]
    call.context = LLMContext(
        messages=[{"role": "user", "content": f"turn {n}"} for n in range(12)]
    )  # type: ignore[attr-defined]
    await Bridge(interval=0)._compact(call)  # type: ignore[arg-type]
    assert call.result.startswith("nothing to compact yet")
    assert llm.pushed == []  # no summary request that would fail silently


async def test_compact_context_replaces_the_older_voice_messages_with_a_summary() -> None:
    turns = [{"role": "user", "content": f"turn {n}"} for n in range(30)]
    context = LLMContext(messages=list(turns))
    call, llm = Call(), _Llm()
    call.llm, call.context = llm, context  # type: ignore[attr-defined]
    await Bridge(interval=0)._compact(call)  # type: ignore[arg-type]
    assert call.result.startswith("compacting")
    [(request, direction)] = llm.pushed
    assert direction is FrameDirection.DOWNSTREAM

    params = services.context(Service(provider="compatible", url="http://127.0.0.1:9/v1"))
    summarizer = params.auto_context_summarization_config.summary_config.llm  # type: ignore[union-attr]

    async def summarize(frame: Any) -> tuple[str, int]:
        return "the operator counted turns", len(frame.context.get_messages()) - 13

    summarizer._generate_summary = summarize  # the summary model, without the network
    await run_test(
        LLMAssistantAggregator(context, params=params), frames_to_send=[request, SleepFrame(0.2)]
    )

    messages = context.get_messages()
    assert "the operator counted turns" in str(messages[0]["content"])
    assert messages[1:] == turns[-services.KEPT_MESSAGES :]  # the newest turns stay as they were


def test_a_compaction_marks_the_board_but_not_the_agents_memory_or_titles(tmp_path: Path) -> None:
    history = History(tmp_path / "history.jsonl")
    history.begin()
    history.add(COMPACTED, "Compacted here: 18 older messages summarized, the newest 12 kept")
    history.add("you", "My fruit is quince")
    shown = history.lines(history.current)
    assert [line["who"] for line in shown] == [COMPACTED, "you"]  # the board draws the line
    assert [line["who"] for line in History(tmp_path / "history.jsonl").begin()] == ["you"]
    [listed] = history.conversations()
    assert (listed["title"], listed["lines"]) == (
        "My fruit is quince",
        len(shown),
    )  # pane and sidebar agree
    assert history.conversations("compacted") == []  # the marker is not something said


def test_the_compaction_marker_counts_messages_in_plain_english() -> None:
    def marker(summarized: int) -> str:
        return compacted(
            SummaryAppliedEvent(
                original_message_count=summarized + 12,
                new_message_count=13,
                summarized_message_count=summarized,
                preserved_message_count=12,
            )
        )

    assert marker(1) == "Compacted here: 1 older message summarized, the newest 12 kept"
    assert marker(18) == "Compacted here: 18 older messages summarized, the newest 12 kept"


async def test_an_answer_id_reaches_the_voice_agent_once_and_each_copy_is_logged() -> None:
    bridge, worker = await voiced("shop")
    shop = bridge.sessions["shop"]
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
    try:
        assert await bridge.answer(shop, "done", peer="127.0.0.1:5001", answer_id="msg_A")
        assert await bridge.answer(shop, "done", peer="127.0.0.1:5002", answer_id="msg_A")  # a copy
        bridge.recorded(bridge._worker)  # type: ignore[arg-type]  # the reply to the first answer
        assert await bridge.answer(shop, "done", answer_id="msg_B")  # the next turn, same words
        bridge.recorded(bridge._worker)  # type: ignore[arg-type]
        assert await bridge.answer(shop, "done")  # Claude Code sends no id: always forwarded
    finally:
        logger.remove(sink)
    assert len(worker.frames) == 3
    outcomes = [line.split(" -> ")[1] for line in lines if line.startswith("voice-relay: answer")]
    assert outcomes == [
        "forwarded to the voice agent",
        "dropped: this answer already came",
        "forwarded to the voice agent",
        "forwarded to the voice agent",
    ]
    dropped = next(line for line in lines if "dropped" in line)
    assert "answer msg_A from shop" in dropped and "via 127.0.0.1:5002" in dropped


async def test_a_lost_answer_can_still_arrive_from_another_copy() -> None:
    bridge = Bridge(interval=0)  # no voice agent yet: the first copy is lost
    session = bridge.sessions.link("ses_1", "shop", "/work/shop", OPENCODE)[0]
    assert not await bridge.answer(session, "done", answer_id="msg_A")
    assert "msg_A" not in session.answers  # so a later copy is not dropped as a duplicate


async def test_an_answer_whose_forwarding_fails_can_still_arrive_from_another_copy() -> None:
    bridge, _ = await voiced("shop")
    shop = bridge.sessions["shop"]

    async def broken(session: object, text: str) -> tuple[bool, str]:
        raise RuntimeError("the voice worker went away")

    real, bridge._answer = bridge._answer, broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await bridge.answer(shop, "done", answer_id="msg_A")
    assert "msg_A" not in shop.answers
    bridge._answer = real  # type: ignore[method-assign]
    assert await bridge.answer(shop, "done", answer_id="msg_A")  # the next copy gets through


async def test_an_answer_waits_until_the_reply_in_progress_is_recorded() -> None:
    bridge, worker = await voiced("shop", "api")
    assert await bridge.answer(bridge.sessions["shop"], "images: partly possible")
    assert len(worker.frames) == 1  # nothing in progress: delivered at once
    later = asyncio.create_task(bridge.answer(bridge.sessions["api"], "diagram rebuilt"))
    await asyncio.sleep(0.05)
    assert len(worker.frames) == 1, "held while the reply to the first answer still plays"
    bridge.recorded(worker)  # type: ignore[arg-type]  # that reply is spoken and recorded now
    assert await later
    assert len(worker.frames) == 2  # so the run for the second answer sees the first was relayed


async def test_a_held_answer_is_lost_when_the_voice_window_goes() -> None:
    bridge, worker = await voiced("shop")
    bridge.replying(worker)  # type: ignore[arg-type]  # the voice agent is answering the operator
    held = asyncio.create_task(bridge.answer(bridge.sessions["shop"], "done"))
    await asyncio.sleep(0.05)
    bridge.detach(bridge._worker)  # type: ignore[arg-type]
    assert not await held  # not stuck: reported lost, as with no voice agent
    assert worker.frames == []


async def test_an_old_window_shutting_down_does_not_release_a_held_answer() -> None:
    bridge, worker = await voiced("shop")
    old = Worker()
    bridge.replying(worker)  # type: ignore[arg-type]  # the current window's agent is speaking
    held = asyncio.create_task(bridge.answer(bridge.sessions["shop"], "done"))
    await asyncio.sleep(0.05)
    bridge.recorded(old)  # type: ignore[arg-type]  # a closing window's last notice
    await asyncio.sleep(0.05)
    assert worker.frames == [], "still held: that notice was another window's"
    bridge.recorded(worker)  # type: ignore[arg-type]
    assert await held
    assert len(worker.frames) == 1


async def test_an_approval_request_also_waits_for_the_reply_in_progress() -> None:
    bridge, worker = await voiced("shop")
    bridge.replying(worker)  # type: ignore[arg-type]
    held = asyncio.create_task(bridge.waiting(bridge.sessions["shop"], "run make lint"))
    await asyncio.sleep(0.05)
    assert worker.frames == []
    bridge.recorded(worker)  # type: ignore[arg-type]
    assert await held
    assert len(worker.frames) == 1


async def test_with_no_voice_window_an_answer_is_lost_at_once() -> None:
    bridge = Bridge(interval=0)
    session = bridge.sessions.link("ses_1", "shop", "/work/shop", OPENCODE)[0]
    bridge._recorded.clear()  # a reply was in progress when the window went
    assert not await asyncio.wait_for(bridge.answer(session, "done"), timeout=1)


async def test_an_approval_given_while_held_is_not_announced() -> None:
    bridge, worker = await voiced("shop")
    shop = bridge.sessions["shop"]
    bridge.replying(worker)  # type: ignore[arg-type]
    held = asyncio.create_task(bridge.waiting(shop, "run make lint"))
    await asyncio.sleep(0.05)
    bridge.progress(shop, "runs make lint")  # approved at the screen: the work goes on
    bridge.recorded(worker)  # type: ignore[arg-type]
    assert await held
    assert worker.frames == []  # announcing it now would be false


async def test_the_hold_limit_covers_the_queue_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "HOLD_SECONDS", 0.2)
    bridge, worker = await voiced("shop", "api")
    bridge.replying(worker)  # type: ignore[arg-type]  # a reply that never records
    start = asyncio.get_running_loop().time()
    first = asyncio.create_task(bridge.answer(bridge.sessions["shop"], "one"))
    second = asyncio.create_task(bridge.answer(bridge.sessions["api"], "two"))
    assert await first and await second
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed < 0.35, f"both delivered within one limit, not one each: {elapsed:.2f}s"
    assert len(worker.frames) == 2

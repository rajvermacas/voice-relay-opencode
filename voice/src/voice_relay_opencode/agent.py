"""The voice agent's tools and how session reports reach it. Free of audio and providers, so it tests on its own."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema

from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.bridge import Bridge, Event, UnknownSession
from voice_relay_opencode.launcher import LaunchError, Launcher
from voice_relay_opencode.settings import Settings

PROMPT = (Path(__file__).parent / "prompt.md").read_text()
ANSWER_CHARS = 3_000

_SESSION = {"session": {"type": "string", "description": "The session's name, as list_sessions gives it."}}

TOOLS = [
    FunctionSchema("list_sessions", "The linked OpenCode sessions: name, folder, whether each runs or waits for approval.", {}, []),
    FunctionSchema(
        "send_task",
        "Give a linked session a task or a follow-up, as if the operator typed it there.",
        {**_SESSION, "task": {"type": "string", "description": "The request, complete enough to stand alone."}},
        ["session", "task"],
    ),
    FunctionSchema("stop_turn", "Stop the work a session is doing now.", _SESSION, ["session"]),
    FunctionSchema("read_session", "The recent conversation of a session, to answer questions about it.", _SESSION, ["session"]),
    FunctionSchema(
        "open_session",
        "Open OpenCode in a new terminal in a project folder, as a new session or continuing the last one there. "
        "It links to the voice by itself.",
        {
            "folder": {"type": "string", "description": "The project folder's name as the operator said it."},
            "task": {"type": "string", "description": "A first task for the session, if the operator gave one."},
            "resume": {"type": "boolean", "description": "True to continue the last conversation in that folder."},
        },
        ["folder"],
    ),
]

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class Agent:
    """Runs the tools the voice model calls, and turns session reports into notes for it."""

    def __init__(self, bridge: Bridge, launcher: Launcher, load: Callable[[], Settings] = settings_module.load) -> None:
        self.bridge = bridge
        self.launcher = launcher
        self.load = load
        self.tools: list[FunctionSchema] = list(TOOLS)
        self.handlers: dict[str, Handler] = {
            "list_sessions": self._list,
            "send_task": self._send,
            "stop_turn": self._stop,
            "read_session": self._read,
            "open_session": self._open,
        }

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One tool call. A wrong name, folder or missing argument comes back as an error the model can say."""
        try:
            return await self.handlers[name](arguments)
        except (UnknownSession, LaunchError, KeyError, TimeoutError) as error:
            return {"error": _reason(error)}

    async def _list(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"sessions": self.bridge.state()}

    async def _send(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"sent_to": self.bridge.send_task(arguments["session"], arguments["task"])}

    async def _stop(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"stopping": self.bridge.abort(arguments["session"])}

    async def _read(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"history": await self.bridge.history(arguments["session"]) or "(no messages yet)"}

    async def _open(self, arguments: dict[str, Any]) -> dict[str, Any]:
        linked = [Path(session.cwd).parent for session in self.bridge.sessions.values()]
        folder = self.launcher.find(arguments["folder"], [*self.load().project_roots(), *linked])
        task, resume = str(arguments.get("task") or ""), bool(arguments.get("resume"))
        await asyncio.to_thread(self.launcher.open, folder, task=task, resume=resume)
        when = "now, with its first task" if task.strip() else "when the operator sends its first prompt"
        return {"opened": folder.name, "folder": str(folder), "resumed": resume, "links": when}


def note(event: Event) -> tuple[str, bool]:
    """The line a report adds to the conversation, and whether the agent should speak about it now."""
    text = event.text.strip()
    if event.kind == "answer":
        clipped = text if len(text) <= ANSWER_CHARS else f"{text[:ANSWER_CHARS]} (cut)"
        return f"[{event.session} finished. Its answer: {clipped or '(empty)'}]", True
    if event.kind == "waiting":
        return f"[{event.session} waits for the operator to approve: {text}. The operator approves it in OpenCode.]", True
    if event.kind == "progress":
        return f"[{event.session} is working: {text}]", False
    return f"[The operator typed to {event.session}: {text}]", False


def _reason(error: Exception) -> str:
    if isinstance(error, KeyError):
        return f"missing argument {error.args[0]}"
    if isinstance(error, TimeoutError):
        return "the session did not answer in time"
    return str(error)

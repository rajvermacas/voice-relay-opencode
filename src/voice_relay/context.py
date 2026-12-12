"""Context use in the voice window: how much the voice agent's own conversation holds of its
window, and how much of its window each linked session's coding agent has used, when known.

The voice agent's figure is an estimate of the messages its context holds now, so a summary that
replaces older messages lowers it again. A session's figure comes from OpenCode's own local
database, which stores the input tokens of every assistant message; the last complete one is what
its next request carries. Claude Code keeps no such store a mod can read, so its sessions show
nothing rather than a guess."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .sessions import OPENCODE, Session

CHARS_PER_TOKEN = 4  # the usual rough figure for English and code
MESSAGE_TOKENS = 4  # the role and framing of a message
DEFAULT_WINDOW = 200_000  # a floor for current models, when no size is known: never 40k
SUMMARIZED_AT = 40_000  # services.CONTEXT_TOKENS: the voice context is summarized past this
SQLITE_MS = 40  # a missing session ends a lookup fast
OPENCODE_DB = Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def estimate(text: str) -> int:
    """A rough count of tokens in some text, good enough for a context gauge."""
    return len(text) // CHARS_PER_TOKEN + MESSAGE_TOKENS


class Voice:
    """The voice agent's own conversation: its window, the messages its context holds now, and
    the fixed part the provider counts but that is not a message: the prompt and the tools."""

    def __init__(self) -> None:
        self.window: int | None = None
        self._context: Any = None  # the LLMContext, read live so a summary lowers the figure
        self._messages: list[dict[str, object]] = []  # until a context is bound
        self._overhead = 0

    def begin(
        self,
        window: int | None,
        messages: list[dict[str, object]],
        *,
        prompt: str = "",
        tools: int = 0,
    ) -> None:
        """A voice window connected: its window, its opening memory, and what every request
        carries besides the messages."""
        self.window = window or DEFAULT_WINDOW
        self._messages = messages
        self._context = None
        self._overhead = (estimate(prompt) if prompt else 0) + tools

    def bind(self, context: Any) -> None:
        """The live context of the running pipeline: from here the figure follows it, including
        the shorter context after a summary."""
        self._context = context
        self._messages = []

    def reset(self) -> None:
        """No voice window is connected: the gauge waits for the next connection."""
        self.window, self._context, self._messages, self._overhead = None, None, [], 0

    def state(self) -> dict[str, int | None] | None:
        """The gauge: {used, total} while a voice window is connected, else None."""
        if self.window is None:
            return None
        messages = self._live()
        used = self._overhead + sum(estimate(_text(message.get("content"))) for message in messages)
        return {"used": min(used, self.window), "total": self.window}

    def _live(self) -> list[dict[str, object]]:
        if self._context is None:
            return self._messages
        try:
            return list(self._context.get_messages())
        except (AttributeError, TypeError, ValueError):
            return []


def _text(content: object) -> str:
    """A message's content as text: a string, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text") or "") if isinstance(part, dict) else str(part) for part in content
        )
    return "" if content is None else str(content)


def used(session: Session) -> int | None:
    """The tokens one session's next request carried, from OpenCode's local store, else None."""
    if session.agent != OPENCODE or not session.session_id:
        return None
    try:
        return _opencode_used(session.session_id)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None


def _opencode_used(session_id: str) -> int | None:
    connection = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=SQLITE_MS / 1000)
    try:
        rows = connection.execute(
            "select data from session_message where session_id = ? and type = 'assistant' "
            "order by time_created desc limit 5",
            (session_id,),
        ).fetchall()
    finally:
        connection.close()
    for (data,) in rows:
        tokens = (json.loads(data) or {}).get("tokens") or {}
        cache = tokens.get("cache") or {}
        total = (
            int(tokens.get("input") or 0)
            + int(cache.get("read") or 0)
            + int(cache.get("write") or 0)
        )
        if total:
            return total  # all zero means the message still runs: look further back
    return None

"""The saved voice conversations: what the operator said or typed and what the agent answered, one
JSON line each, so the voice window can list, search and reopen them after a reload or a restart.
A voice window that connects within half an hour of the last line continues that conversation, and
the voice agent gets its lines back, so a reload keeps both the page and the agent's memory; after
a longer quiet, or when the operator asks for a new conversation, it starts afresh."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TypedDict

from .settings import CONFIG_DIR, ENCODING

HISTORY_FILE = CONFIG_DIR / "history.jsonl"
KEPT_LINES = 5000  # about a month of daily use; older lines go when the file is trimmed
SHOWN_CONVERSATIONS = 100
TITLE_CHARS = 80
QUIET_SECONDS = 30 * 60  # this long without a line, and the next connection starts afresh
RECALLED_LINES = 60  # the most a reconnect gives back to the voice agent
COMPACTED = "compacted"  # a marker where a summary replaced the agent's older messages
WHO = ("you", "agent", COMPACTED)


class Line(TypedDict):
    at: float  # seconds since the epoch
    who: str  # "you", "agent", or COMPACTED for a marker the agent never hears back
    text: str
    typed: bool
    conversation: float  # when its conversation started: the conversation's id


class Conversation(TypedDict):
    id: float
    started: float
    ended: float
    title: str  # what the operator said first
    lines: int


class History:
    def __init__(self, path: Path = HISTORY_FILE) -> None:
        self.path = path
        self._count: int | None = None
        self._conversation = time.time()
        self._said = 0  # lines in the current conversation
        self._fresh = (
            False  # the operator asked for a new conversation: the next connection keeps it
        )

    @property
    def current(self) -> float:
        return self._conversation

    @property
    def said(self) -> int:
        """How many lines the current conversation has, so the voice window knows when to redraw."""
        return self._said

    def fresh(self) -> None:
        """Starts a new conversation now; the next voice connection keeps it instead of continuing
        the last one."""
        self._conversation, self._said, self._fresh = time.time(), 0, True

    def begin(self) -> list[Line]:
        """A voice window connected: continues the latest conversation if it was recent, else
        starts a new one. Gives the lines to give back to the voice agent, oldest first."""
        if self._fresh:
            self._fresh = False
            return []
        lines = self._read()
        last = lines[-1] if lines else None
        if last and time.time() - last["at"] < QUIET_SECONDS:
            self._conversation = last.get("conversation", last["at"])
            kept = [
                line for line in lines if line.get("conversation", line["at"]) == self._conversation
            ]
            self._said = len(kept)
            return [line for line in kept if line["who"] != COMPACTED][-RECALLED_LINES:]
        self._conversation, self._said = time.time(), 0
        return []

    def add(self, who: str, text: str, *, typed: bool = False) -> None:
        """Saves one line. Empty text, such as an answer cut off before its first word, is not."""
        text = " ".join(text.split())
        if who not in WHO or not text:
            return
        line: Line = {
            "at": time.time(),
            "who": who,
            "text": text,
            "typed": typed,
            "conversation": self._conversation,
        }
        before = self._count if self._count is not None else len(self._read())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600)  # the operator's own words: for this user alone
        with self.path.open("a", encoding=ENCODING) as file:
            file.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._count, self._said = before + 1, self._said + 1
        if self._count > KEPT_LINES * 1.2:  # trim now and then, not at every line
            self._write(self._read()[-KEPT_LINES:])

    def conversations(self, query: str = "") -> list[Conversation]:
        """The newest conversations first; with a query, only those where one line holds every
        word of it."""
        words = query.lower().split()
        found: dict[float, Conversation] = {}
        matched: set[float] = set()
        for line in self._read():
            key = line.get("conversation", line["at"])
            if key not in found:
                found[key] = {"id": key, "started": line["at"], "ended": 0, "title": "", "lines": 0}
            conversation = found[key]
            conversation["ended"], conversation["lines"] = line["at"], conversation["lines"] + 1
            if not conversation["title"] and line["who"] == "you":
                conversation["title"] = line["text"][:TITLE_CHARS]
            if line["who"] != COMPACTED and all(word in line["text"].lower() for word in words):
                matched.add(key)
        kept = [c for c in found.values() if c["id"] in matched]
        for conversation in kept:
            conversation["title"] = conversation["title"] or "(only the agent spoke)"
        return sorted(kept, key=lambda c: c["ended"], reverse=True)[:SHOWN_CONVERSATIONS]

    def lines(self, conversation: float) -> list[Line]:
        """One conversation, oldest line first."""
        return [
            line for line in self._read() if line.get("conversation", line["at"]) == conversation
        ]

    def _read(self) -> list[Line]:
        if not self.path.exists():
            return []
        lines: list[Line] = []
        for raw in self.path.read_text(encoding=ENCODING).splitlines():
            try:
                lines.append(json.loads(raw))
            except ValueError:
                continue  # a line cut short by a crash: the rest still count
        self._count = len(lines)
        return lines

    def _write(self, lines: list[Line]) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.touch(mode=0o600)
        text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
        temporary.write_text(text, encoding=ENCODING)
        temporary.replace(self.path)
        self._count = len(lines)

"""The linked OpenCode sessions: what the voice agent asks of them, and what they report back."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Literal

STALE_SECONDS = 90.0  # a linked session polls about every 25 seconds; silence this long means it is gone
CONTEXT_SECONDS = 15.0

Report = Literal["progress", "answer", "waiting", "typed"]
REPORTS: tuple[Report, ...] = ("progress", "answer", "waiting", "typed")


class UnknownSession(LookupError):
    """No linked session has this id or name."""


@dataclass
class Session:
    id: str
    name: str
    cwd: str
    commands: asyncio.Queue[dict[str, str]] = field(default_factory=asyncio.Queue)
    running: bool = False
    waiting: str | None = None  # the action an approval prompt waits on
    seen: float = field(default_factory=time.monotonic)
    history: asyncio.Future[str] | None = None


@dataclass(frozen=True)
class Event:
    """Something a session reported, for the voice agent to tell the operator."""

    kind: Report
    session: str
    text: str


class Bridge:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.events: asyncio.Queue[Event] = asyncio.Queue()

    def link(self, session_id: str, name: str, cwd: str) -> str:
        """Links a session, or relinks it, under a name no other session holds."""
        self._prune()
        known = self.sessions.get(session_id)
        if known is not None:
            known.seen = time.monotonic()
            return known.name
        taken = {session.name for session in self.sessions.values()}
        base = unique = _slug(name)
        count = 1
        while unique in taken:
            count += 1
            unique = f"{base}-{count}"
        self.sessions[session_id] = Session(session_id, unique, cwd)
        return unique

    def unlink(self, session_id: str) -> None:
        session = self.sessions.pop(session_id, None)
        if session is not None and session.history is not None and not session.history.done():
            session.history.cancel()

    async def next(self, session_id: str, timeout: float) -> dict[str, str] | None:
        """The next command for a session, or None when none comes within the timeout."""
        session = self._by_id(session_id)
        session.seen = time.monotonic()
        try:
            return await asyncio.wait_for(session.commands.get(), timeout)
        except TimeoutError:
            return None
        finally:
            session.seen = time.monotonic()

    def report(self, session_id: str, kind: Report, text: str) -> None:
        session = self._by_id(session_id)
        session.seen = time.monotonic()
        if kind == "answer":
            session.running, session.waiting = False, None
        elif kind == "waiting":
            session.running, session.waiting = True, text
        else:
            session.running, session.waiting = True, None
        self.events.put_nowait(Event(kind, session.name, text))

    def deliver_history(self, session_id: str, history: str) -> None:
        session = self._by_id(session_id)
        if session.history is not None and not session.history.done():
            session.history.set_result(history)

    def send_task(self, name: str, text: str) -> str:
        session = self.find(name)
        session.running = True
        session.commands.put_nowait({"kind": "task", "text": text})
        return session.name

    def abort(self, name: str) -> str:
        session = self.find(name)
        session.commands.put_nowait({"kind": "abort", "text": ""})
        return session.name

    async def history(self, name: str) -> str:
        """The recent conversation of a session, which the session sends on request."""
        session = self.find(name)
        if session.history is None or session.history.done():
            session.history = asyncio.get_running_loop().create_future()
            session.commands.put_nowait({"kind": "context", "text": ""})
        return await asyncio.wait_for(asyncio.shield(session.history), CONTEXT_SECONDS)

    def find(self, name: str) -> Session:
        """A session by its name: exact first, then the only one whose name starts with it."""
        self._prune()
        wanted = _slug(name)
        exact = [s for s in self.sessions.values() if s.name == wanted]
        loose = exact or [s for s in self.sessions.values() if s.name.startswith(wanted)]
        if len(loose) == 1:
            return loose[0]
        names = ", ".join(sorted(s.name for s in self.sessions.values())) or "none"
        msg = f"no single linked session is called {name!r}; linked sessions: {names}"
        raise UnknownSession(msg)

    def state(self) -> list[dict[str, object]]:
        self._prune()
        return [
            {"name": s.name, "cwd": s.cwd, "running": s.running, "waiting": s.waiting}
            for s in sorted(self.sessions.values(), key=lambda s: s.name)
        ]

    def _by_id(self, session_id: str) -> Session:
        session = self.sessions.get(session_id)
        if session is None:
            msg = f"session {session_id} is not linked"
            raise UnknownSession(msg)
        return session

    def _prune(self) -> None:
        cutoff = time.monotonic() - STALE_SECONDS
        for session_id in [i for i, s in self.sessions.items() if s.seen < cutoff]:
            self.unlink(session_id)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "session"

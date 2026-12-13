"""The linked Claude Code and OpenCode sessions: one command queue each, found by a spoken name."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .settings import CONFIG_DIR

ANSWER_IDS = 64  # the latest answer ids a session remembers, to drop a second copy
TASK = "task"
ABORT = "abort"
CONTEXT = "context"
CLOSE = "close"
NOTE_CHARS = 160
LIVE_SECONDS = 5.0
STALE_SECONDS = 90.0  # longer than a long-poll, so only a gone session goes stale
HOLD_SECONDS = 300.0  # time for a new terminal to open and its session to link
CLAIM_SECONDS = (
    600.0  # an OpenCode session opened without a task claims its link at its first prompt
)
CLOSED_FILE = CONFIG_DIR / "closed-sessions.json"  # outlives the server, which stops when idle
CLOSED_SECONDS = 7 * 24 * 3600.0  # a close older than this is forgotten, so the file stays small
CLAUDE = "Claude Code"
OPENCODE = "OpenCode"
AGENTS = {"claude": CLAUDE, "opencode": OPENCODE}

Command = dict[str, str]


@dataclass(eq=False)
class Session:
    name: str
    folder: str = ""
    agent: str = CLAUDE
    session_id: str = ""  # the host's id: what OpenCode's own store is keyed by
    commands: asyncio.Queue[Command] = field(default_factory=asyncio.Queue)
    polls: int = 0
    polled: float = field(default_factory=time.monotonic)
    history_wanted: bool = False
    running: bool = False
    waiting: bool = False
    stopping: bool = False  # the operator stopped the turn by voice
    restarting: bool = False  # and gave what to do instead
    closing: bool = False  # the operator closed it by voice: unlink follows, reports drop
    last: str = ""  # the latest thing it did or was told, for the voice window
    last_at: float = 0.0  # when, in seconds since the epoch
    answers: deque[str] = field(default_factory=lambda: deque(maxlen=ANSWER_IDS))  # ids heard

    def note(self, text: str) -> None:
        self.last, self.last_at = " ".join(text.split())[:NOTE_CHARS], time.time()

    def live(self) -> bool:
        """True when a mod poll waits now, or one ended less than LIVE_SECONDS ago."""
        return self.polls > 0 or time.monotonic() - self.polled < LIVE_SECONDS

    def stale(self) -> bool:
        return self.polls == 0 and time.monotonic() - self.polled > STALE_SECONDS

    def send(self, kind: str, text: str = "") -> None:
        self.commands.put_nowait({"kind": kind, "text": text})

    async def next(self, seconds: float) -> Command | None:
        """Gives the next command, or None after the wait. A history request goes out once."""
        self.polls += 1
        try:
            command = await asyncio.wait_for(self.commands.get(), seconds)
        except TimeoutError:
            return None
        finally:
            self.polls -= 1
            self.polled = time.monotonic()
        if command["kind"] == CONTEXT:
            self.history_wanted = False
        return command

    def want_history(self) -> None:
        if not self.history_wanted:
            self.history_wanted = True
            self.send(CONTEXT)


class Sessions:
    """By session id. A task held for a folder goes to the next Claude Code session from it. An
    OpenCode session opened by voice claims its link: by its id when it is new, by its folder when
    it continues the last conversation, since OpenCode picks that one."""

    def __init__(self) -> None:
        self._by_id: dict[str, Session] = {}
        self._held: dict[str, tuple[str, float]] = {}
        self._claims: dict[str, tuple[bool, float]] = {}
        # closed by voice, with when: only the operator's own /voice-relay links them again
        self._closed: dict[str, float] = _load_closed()

    def __contains__(self, session_id: str) -> bool:
        return session_id in self._by_id

    def __getitem__(self, session_id: str) -> Session:
        return self._by_id[session_id]

    def link(
        self, session_id: str, name: str, folder: str, agent: str = CLAUDE
    ) -> tuple[Session, bool]:
        if self._closed.pop(session_id, None) is not None:
            _save_closed(self._closed)
        session = self._by_id.get(session_id)
        if session is not None:
            session.polled = time.monotonic()
            return session, False
        session = Session(name=self._unique(" ".join(name.split())[:40] or "session"), agent=agent)
        session.folder = str(Path(folder).resolve()) if folder else ""
        session.session_id = session_id
        self._by_id[session_id] = session
        return session, True

    def unlink(self, session_id: str) -> bool:
        session = self._by_id.pop(session_id, None)
        if session is not None:
            self._dropped(session)
        return session is not None

    def _dropped(self, session: Session) -> None:
        """Remembers a session closed by voice, however it left: unlinked or gone stale."""
        if session.closing:
            self._closed[session.session_id] = time.time()
            _save_closed(self._closed)

    def closed(self, session_id: str) -> bool:
        """True for a session closed by voice and not linked again by the operator since."""
        return session_id in self._closed

    def hold(self, folder: Path, task: str) -> None:
        self._held[str(folder.resolve())] = (task, time.monotonic())

    def expect(self, key: str, *, task: bool) -> None:
        """Waits for the OpenCode session opened by voice: key is its id, or its folder on
        resume."""
        self._claims[key] = (task, time.monotonic())

    def claim(self, session_id: str, folder: str) -> bool | None:
        """None when no voice open waits for this session, else whether it starts with a task."""
        now = time.monotonic()
        self._claims = {k: v for k, v in self._claims.items() if now - v[1] < CLAIM_SECONDS}
        real = str(Path(folder).resolve()) if folder else ""
        for key in (session_id, real):
            if key and key in self._claims:
                return self._claims.pop(key)[0]
        return None

    def release(self, session: Session) -> None:
        """Sends the task held for the session's folder, unless it waited past HOLD_SECONDS:
        a session the operator opens by hand an hour later must not run it."""
        if session.agent != CLAUDE or not session.folder:
            return
        held = self._held.pop(session.folder, None)
        if held is not None and time.monotonic() - held[1] < HOLD_SECONDS:
            session.running = True
            session.send(TASK, held[0])

    def prune(self) -> bool:
        stale = [key for key, session in self._by_id.items() if session.stale()]
        for session_id in stale:
            self._dropped(self._by_id.pop(session_id))
        return bool(stale)

    def all(self) -> list[Session]:
        return list(self._by_id.values())

    def live(self) -> list[Session]:
        return [session for session in self._by_id.values() if session.live()]

    def folders(self) -> list[Path]:
        return [Path(session.folder) for session in self._by_id.values() if session.folder]

    def find(self, name: str) -> Session | str:
        """Finds the named live session, or the only one. Else gives the reason as text."""
        live = self.live()
        names = ", ".join(session.name for session in live)
        if not live:
            return (
                "no Claude Code or OpenCode session polls the bridge. "
                "Tell the operator to run /voice-relay."
            )
        if not name.strip():
            if len(live) == 1:
                return live[0]
            return f"{len(live)} sessions are linked: {names}. Ask the operator which one."
        for session in live:
            if key(session.name) == key(name):
                return session
        return f"no linked session is named {name}. The linked sessions: {names}."

    def _unique(self, name: str) -> str:
        taken = {session.name for session in self._by_id.values()}
        unique, count = name, 1
        while unique in taken:
            count += 1
            unique = f"{name} {count}"
        return unique


def key(name: str) -> str:
    """Matches a spoken name to a folder name: case, spaces and punctuation do not count."""
    return re.sub(r"[\W_]+", "", name.lower())


def _load_closed() -> dict[str, float]:
    try:
        stored = json.loads(CLOSED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    now = time.time()
    return {
        str(key): float(at)
        for key, at in stored.items()
        if isinstance(at, int | float) and now - at < CLOSED_SECONDS
    }


def _save_closed(closed: dict[str, float]) -> None:
    now = time.time()
    fresh = {key: at for key, at in closed.items() if now - at < CLOSED_SECONDS}
    try:
        CLOSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        CLOSED_FILE.write_text(json.dumps(fresh), encoding="utf-8")
    except OSError:
        pass  # a close still holds for this server's lifetime

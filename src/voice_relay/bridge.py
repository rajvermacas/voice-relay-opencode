"""The voice side of the link: the tools the voice model calls, and the Claude Code and OpenCode
news it hears. Progress waits for a quiet conversation and the narration interval."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger
from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.frames.frames import LLMMessagesAppendFrame, LLMSummarizeContextFrame
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import FunctionCallParams, LLMService
from pipecat.utils.context.llm_context_summarization import LLMContextSummarizationUtil

from . import services, settings, terminal
from .context import Voice
from .sessions import ABORT, AGENTS, CLAUDE, CLOSE, OPENCODE, TASK, Session, Sessions
from .settings import CONFIG_DIR

ROOTS_FILE = CONFIG_DIR / "projects.json"  # where linked or opened sessions found their folders

DEVELOPER = "developer"
ANSWER = "{agent} in {name} finished its turn. Its final text:\n\n{answer}"
STOPPED = "(The operator stopped this turn before it finished.)"  # the mod's ABORTED
PROGRESS = "Progress since the last update:\n\n{progress}"
HISTORY = "{agent} conversation so far in {name}:\n\n<conversation>\n{history}\n</conversation>"
WAITING = "{agent} in {name} waits at the screen for the operator to approve: {action}"
TYPED = "The operator typed this to {agent} in {name} directly:\n\n{text}"
LINKED = "Sessions linked now: {names}."
QUOTE = 'The operator says, through the voice link: "{text}"'
QUIET_SECONDS = 1.5
REPLY_SECONDS = 4.0  # a message that runs the LLM: its spoken reply starts within this time
HOLD_SECONDS = 20.0  # at most this long for the reply in progress: inside the mod's 30 s request
RESUMED = "{agent} and its last conversation"
OPENED = "opened a new terminal with {what} in {folder}. It links in a few seconds as {folder}."
HELD = " The task goes to it once it links."
FIRST_PROMPT = (
    " For OpenCode, that happens at the first prompt the operator sends it at the screen."
)
UNTRUSTED = (
    " Claude Code never ran in this folder: it asks at the screen to trust the folder first."
)

SESSION = {
    "type": "string",
    "description": "The name of the session. Leave empty when one session is linked.",
}
SEND_TASK = FunctionSchema(
    name="send_task",
    description=(
        "Sends a message to one Claude Code or OpenCode session, as a quote. "
        "For a task about the code, pass the operator's words as said, fixing only speech "
        "recognition errors and filler sounds. When the operator asks you to explain something "
        "to the session, brief it, or pass on a scenario, do not copy their words: shape a "
        "clear briefing of your own, in order, keeping names exactly and marking what is "
        "only believed as a hypothesis. The answer arrives later as a developer message."
    ),
    properties={
        "text": {
            "type": "string",
            "description": "The operator's words, or the briefing you shaped when they asked you "
            "to explain something to the session.",
        },
        "session": SESSION,
    },
    required=["text"],
)
ABORT_TURN = FunctionSchema(
    name="abort",
    description="Stops the Claude Code or OpenCode turn that runs now in one session.",
    properties={
        "session": SESSION,
        "then": {
            "type": "string",
            "description": "What the operator wants instead, in their words, when they gave it. "
            "It goes to the session right after the stop.",
        },
    },
    required=[],
)
CLOSE_SESSION = FunctionSchema(
    name="close_session",
    description=(
        "Closes one Claude Code or OpenCode session by voice: stops its running turn, then "
        "unlinks it from the voice relay, so it polls no more and no task can reach it. The "
        "terminal stays open and the conversation is kept; it can link again with "
        "/voice-relay. This is not abort, which only stops the turn and keeps the link. "
        'The result only means the close is queued, not done: say "closing", and say '
        '"closed" only when a linked-sessions update no longer lists the session.'
    ),
    properties={
        "session": SESSION,
    },
    required=[],
)
OPEN_SESSION = FunctionSchema(
    name="open_session",
    description=(
        "Opens a new terminal window with Claude Code or OpenCode in a project folder, and links "
        "it to the voice link. A task given here goes to it once it links."
    ),
    properties={
        "folder": {"type": "string", "description": "The project folder name the operator said."},
        "agent": {
            "type": "string",
            "enum": list(AGENTS),
            "description": "opencode when the operator asks for OpenCode, else claude.",
        },
        "task": {
            "type": "string",
            "description": "Work the operator asked the new session to do, in their words. Not "
            "the description of which session to open.",
        },
        "resume": {
            "type": "boolean",
            "description": "True to continue the last conversation in the folder, when the "
            "operator asks for an earlier session; false for a new conversation.",
        },
    },
    required=["folder"],
)
COMPACT_CONTEXT = FunctionSchema(
    name="compact_context",
    description=(
        "Compacts your own conversation now: a summary replaces the older messages and the "
        "newest ones stay, as happens on its own past the context budget. Call it only when the "
        "operator asks. The summary is written in the background and lands even if the operator "
        'speaks meanwhile: say "compacting", never "compacted". A short conversation has nothing '
        "older to summarize yet, and the result says so."
    ),
    properties={},
    required=[],
)
TOOLS = (SEND_TASK, ABORT_TURN, CLOSE_SESSION, OPEN_SESSION, COMPACT_CONTEXT)


class Bridge:
    """The linked sessions, and the one live voice worker that hears about them."""

    def __init__(self, *, interval: float) -> None:
        self.sessions = Sessions()
        self.interval = interval
        self.context = Voice()  # the voice agent's own conversation: its context gauge
        self._remembered = self._load_roots()  # where projects are, after every link has left
        self._worker: PipelineWorker | None = None
        self._progress: list[tuple[Session, str]] = []
        self._narrated = 0.0
        self._asked = 0.0
        self._narration: asyncio.Task[None] | None = None
        self._quiet = asyncio.Event()
        self._quiet.set()
        self._recorded = asyncio.Event()  # set while no reply of the voice agent is in progress
        self._recorded.set()
        self._delivering = asyncio.Lock()  # one held answer at a time, each after the last reply
        self._notices: set[asyncio.Task[bool]] = set()

    def register(self, llm: LLMService[Any]) -> None:
        llm.register_function(SEND_TASK.name, self._send_task)
        llm.register_function(ABORT_TURN.name, self._abort)
        llm.register_function(CLOSE_SESSION.name, self._close_session)
        llm.register_function(OPEN_SESSION.name, self._open_session)
        llm.register_function(COMPACT_CONTEXT.name, self._compact)

    def attach(self, worker: PipelineWorker) -> None:
        self._worker = worker
        self._recorded.set()  # a new window has no reply in progress yet
        for session in self.sessions.all():
            session.want_history()
        tracker = worker.turn_tracking_observer
        if tracker is None:
            return

        @tracker.event_handler("on_turn_started")
        async def _on_turn_started(observer: Any, turn: int) -> None:
            if self._worker is worker:
                self._quiet.clear()

        @tracker.event_handler("on_turn_ended")
        async def _on_turn_ended(observer: Any, turn: int, seconds: float, cut: bool) -> None:
            if self._worker is worker:
                self._quiet.set()

    def replying(self, worker: PipelineWorker) -> None:
        """This window's voice agent began a reply: answers wait until it is spoken and recorded.
        Another window's notice, such as one shutting down, is ignored."""
        if self._worker is worker:
            self._recorded.clear()

    def recorded(self, worker: PipelineWorker) -> None:
        """This window's reply is in its context now, so the next answer's run sees it."""
        if self._worker is worker:
            self._recorded.set()

    def detach(self, worker: PipelineWorker) -> None:
        if self._worker is worker:
            self._worker = None
            self._quiet.set()
            self._recorded.set()
            self._drop()

    def voice(self) -> bool:
        return self._worker is not None

    def active(self) -> bool:
        """True while a voice client is connected or a session polls. Drops gone sessions."""
        if self.sessions.prune():
            self._notify(self.linked_line())
        return self._worker is not None or bool(self.sessions.live())

    def linked_line(self) -> str:
        names = ", ".join(f"{session.agent} in {session.name}" for session in self.sessions.all())
        return LINKED.format(names=names or "none")

    def state(
        self, context: dict[str, dict[str, int] | None] | None = None
    ) -> list[dict[str, Any]]:
        """The sessions for the voice window, each with its context use when it was looked up."""
        context = context or {}
        return [
            {
                "name": session.name,
                "agent": session.agent,
                "folder": session.folder,
                "running": session.running,
                "waiting": session.waiting,
                "last": session.last,
                "last_at": session.last_at,
                "context": (
                    {"used": figure, "total": None}
                    if (figure := context.get(session.session_id)) is not None
                    else None
                ),
            }
            for session in self.sessions.all()
        ]

    async def link(self, session_id: str, name: str, folder: str, agent: str = CLAUDE) -> str:
        session, new = self.sessions.link(session_id, name, folder, agent)
        if session.folder:
            self._remember(Path(session.folder))
        if new and self._worker is not None:
            session.want_history()
            await self._append(self.linked_line(), run=False)
        if new:
            self.sessions.release(session)
        return session.name

    async def claim(self, session_id: str, folder: str, name: str) -> str | None:
        """Links an OpenCode session that a voice open waits for, and gives its name; None for any
        other session."""
        task = self.sessions.claim(session_id, folder)
        if task is None:
            return None
        linked = await self.link(session_id, name, folder, OPENCODE)
        self.sessions[session_id].running = task
        return linked

    async def unlink(self, session_id: str) -> None:
        """Drops a session. A session that was closing is named aloud, since the operator waits
        for that proof: this update, run through the model, is the only place it can come from."""
        closing = session_id in self.sessions and self.sessions[session_id].closing
        if self.sessions.unlink(session_id):
            if closing:  # run through the model: wait for the reply in progress, as answers do
                await self._deliver(self.linked_line())
            else:
                await self._append(self.linked_line(), run=False)

    def progress(self, session: Session, line: str) -> None:
        if session.closing:
            return
        session.running, session.waiting = True, False
        session.note(line)
        self._progress.append((session, line))
        if self._narration is None or self._narration.done():
            self._narration = asyncio.create_task(self._narrate())

    async def history(self, session: Session, text: str) -> bool:
        if session.closing:
            return False
        return await self._append(
            HISTORY.format(agent=session.agent, name=session.name, history=text), run=False
        )

    async def typed(self, session: Session, text: str) -> bool:
        if session.closing:
            return False
        session.running = True
        session.note(f"Typed: {text}")
        return await self._append(
            TYPED.format(agent=session.agent, name=session.name, text=text), run=False
        )

    async def answer(
        self, session: Session, text: str, *, peer: str = "", answer_id: str = ""
    ) -> bool:
        """Forwards a finished turn's final text to the voice agent. An answer carrying an id
        (OpenCode's message or event id, the same in every plugin instance) is forwarded once: a
        second copy of that id is acknowledged and dropped. Logs one line per answer (its id,
        sender and outcome), so duplicates stand out."""
        shown = answer_id or f"text:{hashlib.sha1(text.encode()).hexdigest()[:8]}"
        sender = f" via {peer}" if peer else ""
        tag = (
            f"answer {shown} from {session.name} ({session.session_id or 'no id'}){sender}, "
            f"{len(text)} chars"
        )
        if answer_id and answer_id in session.answers:
            logger.warning("voice-relay: {} -> dropped: this answer already came", tag)
            return True
        if answer_id:
            session.answers.append(answer_id)  # before the await, so a racing copy is dropped
        delivered, outcome = False, "lost: forwarding failed"
        try:
            delivered, outcome = await self._answer(session, text)
        finally:
            if not delivered and answer_id in session.answers:
                session.answers.remove(answer_id)  # lost: another copy may still deliver it
            logger.info("voice-relay: {} -> {}", tag, outcome)
        return delivered

    async def _answer(self, session: Session, text: str) -> tuple[bool, str]:
        if session.closing:  # the operator closed it and heard it confirmed: say nothing more
            session.stopping = session.restarting = False
            session.running, session.waiting = False, False
            self._drop(session)
            return True, "dropped: the session is closing"
        stopped, restarting = session.stopping and text == STOPPED, session.restarting
        session.stopping = session.restarting = False
        session.running, session.waiting = stopped and restarting, False  # the next task waits
        session.note("Stopped." if stopped else text)
        self._drop(session)
        if stopped:  # the operator asked for it and heard it confirmed
            return True, "not forwarded: the operator's stop, already confirmed"
        delivered = await self._deliver(
            ANSWER.format(agent=session.agent, name=session.name, answer=text)
        )
        return delivered, "forwarded to the voice agent" if delivered else "lost: no voice agent"

    async def waiting(self, session: Session, action: str) -> bool:
        if session.closing:
            return True
        session.waiting = True
        session.note(f"Waits for approval: {action}")
        self._drop(session)
        return await self._deliver(
            WAITING.format(agent=session.agent, name=session.name, action=action),
            still=lambda: session.waiting and not session.closing,  # not approved meanwhile
        )

    async def _send_task(self, params: FunctionCallParams) -> None:
        found = self.sessions.find(str(params.arguments.get("session") or ""))
        if isinstance(found, str):
            await params.result_callback(f"not sent: {found}")
            return
        if found.closing:
            await params.result_callback(f"not sent: {found.name} is closing")
            return
        busy, found.running = found.running, True
        text = str(params.arguments.get("text", ""))
        found.note(f"Task: {text}")
        found.send(TASK, QUOTE.format(text=text))
        after = f", {found.agent} starts it after the current turn" if busy else ""
        await params.result_callback(f"sent to {found.name}{after}")

    async def _abort(self, params: FunctionCallParams) -> None:
        found = self.sessions.find(str(params.arguments.get("session") or ""))
        if isinstance(found, str):
            await params.result_callback(f"not sent: {found}")
            return
        if found.closing:
            await params.result_callback(f"not sent: {found.name} is closing")
            return
        then = str(params.arguments.get("then") or "").strip()
        self.abort(found, then)
        sent = ", and the new instructions after it" if then else ""
        await params.result_callback(f"abort sent to {found.name}{sent}")

    def abort(self, session: Session, then: str = "") -> None:
        """Stops the session's turn, by voice or from the voice window, then sends `then` if
        given."""
        session.stopping = True
        session.send(ABORT)
        if then:
            session.running = session.restarting = True
            session.send(TASK, QUOTE.format(text=then))

    async def _compact(self, params: FunctionCallParams) -> None:
        """Asks the assistant aggregator downstream for the summary its size trigger would make,
        unless every message is still among the newest kept, which would summarize nothing."""
        older = LLMContextSummarizationUtil.get_messages_to_summarize(
            params.context, services.KEPT_MESSAGES
        )
        if not older.messages:
            await params.result_callback("nothing to compact yet: every message is still recent")
            return
        await params.llm.push_frame(LLMSummarizeContextFrame(), FrameDirection.DOWNSTREAM)
        await params.result_callback("compacting: a summary replaces the older messages shortly")

    async def _close_session(self, params: FunctionCallParams) -> None:
        found = self.sessions.find(str(params.arguments.get("session") or ""))
        if isinstance(found, str):
            await params.result_callback(f"not closed: {found}")
            return
        await self.close(found)
        await params.result_callback(f"close sent to {found.name}: its turn stops, then it unlinks")

    async def close(self, session: Session) -> None:
        """Closes the session's link: the client unlinks at once, then stops its running turn like
        the voice window's Stop button; the terminal stays open. Only CLOSE is queued, never an
        abort ahead of it: a poll loop that awaits a slow turn-cancel before fetching the next
        command would leave the session linked while the operator already heard it closed. A
        repeat close re-queues CLOSE, unless no client polls any more: then the link is dropped
        here, since no unlink can arrive."""
        if session.closing:
            if session.live():
                session.send(CLOSE)
            else:
                await self.unlink(session.session_id)
            return
        session.closing = True
        session.stopping = True
        session.send(CLOSE)
        session.running, session.waiting = False, False
        self._drop(session)

    async def _open_session(self, params: FunctionCallParams) -> None:
        name = str(params.arguments.get("folder") or "")
        task = str(params.arguments.get("task") or "").strip()
        resume = params.arguments.get("resume") is True
        agent = AGENTS.get(str(params.arguments.get("agent") or ""), CLAUDE)
        folder = terminal.choose(name, self._roots())
        if isinstance(folder, str):
            await params.result_callback(f"not opened: {folder}")
            return
        command = settings.environment().get("VOICE_RELAY_TERMINAL", "").strip()
        self._remember(folder)
        quoted = QUOTE.format(text=task) if task else ""
        try:
            if agent == OPENCODE:
                opened = await self._open_opencode(folder, quoted, resume, command)
            else:
                opened = await asyncio.to_thread(self._open_claude, folder, quoted, resume, command)
        except OSError as error:
            await params.result_callback(f"not opened: {error}")
            return
        what = RESUMED.format(agent=agent) if resume else agent
        await params.result_callback(OPENED.format(folder=folder.name, what=what) + opened)

    def _open_claude(self, folder: Path, task: str, resume: bool, command: str) -> str:
        terminal.open_claude(folder, resume=resume, terminal=command)
        if task:
            self.sessions.hold(folder, task)
        trust = "" if terminal.trusted(folder) else UNTRUSTED
        return trust + (HELD if task else "")

    async def _open_opencode(self, folder: Path, task: str, resume: bool, command: str) -> str:
        """OpenCode gets the task as its first prompt, and the session claims its link with it."""
        session_id = "" if resume else terminal.new_opencode_id()
        self.sessions.expect(session_id or str(folder.resolve()), task=bool(task))
        await asyncio.to_thread(
            terminal.open_opencode, folder, session_id, prompt=task, terminal=command
        )
        return HELD if task else FIRST_PROMPT

    def _roots(self) -> list[Path]:
        projects = settings.environment().get("VOICE_RELAY_PROJECTS", "").strip()
        roots = [Path(projects).expanduser()] if projects else []
        remembered = [Path(folder) for folder in sorted(self._remembered)]
        roots += remembered + [folder.parent for folder in self.sessions.folders()]
        found: dict[Path, None] = {}
        for root in roots:  # same folder from two sources counts once
            found[root.resolve()] = None
        return list(found)

    def _remember(self, folder: Path) -> None:
        """Remembers where the projects are, so open_session works with no session linked."""
        parent = str(folder.resolve().parent)
        if parent in self._remembered:
            return
        self._remembered.add(parent)
        try:
            ROOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
            ROOTS_FILE.write_text(json.dumps(sorted(self._remembered)), encoding="utf-8")
        except OSError:
            pass  # a lost memory costs one question, not the action

    def _load_roots(self) -> set[str]:
        try:
            rows = json.loads(ROOTS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        return {str(row) for row in rows if isinstance(row, str)}

    async def _narrate(self) -> None:
        await asyncio.sleep(max(0.0, self._narrated + self.interval - time.monotonic()))
        # wait for a lasting pause, after the spoken reply to the last message began:
        # the operator can be about to speak, and a reply still in the LLM misses this progress
        while True:
            await self._quiet.wait()
            await asyncio.sleep(max(QUIET_SECONDS, self._asked + REPLY_SECONDS - time.monotonic()))
            if self._quiet.is_set() and time.monotonic() - self._asked >= REPLY_SECONDS:
                break
        lines, self._progress = self._progress, []
        text = "\n".join(f"{session.name}: {line}" for session, line in lines)
        if lines and await self._append(PROGRESS.format(progress=text)):
            self._narrated = time.monotonic()

    def _drop(self, session: Session | None = None) -> None:
        self._progress = [held for held in self._progress if session not in (None, held[0])]
        if not self._progress and self._narration is not None:
            self._narration.cancel()
            self._narration = None

    def _notify(self, content: str) -> None:
        """Appends from sync code; the set holds each task until it ends."""
        if self._worker is None:
            return
        task = asyncio.create_task(self._append(content, run=False))
        self._notices.add(task)
        task.add_done_callback(self._notices.discard)

    async def _deliver(self, content: str, still: Callable[[], bool] = lambda: True) -> bool:
        """Appends a message that runs the voice agent (an answer, an approval request, a closed
        session) once its reply in progress is spoken and recorded. A reply enters the context
        only as it plays, so a run started mid-reply would not see it and would relay the earlier
        answer again. The whole hold, queue included, lasts at most HOLD_SECONDS, so the caller's
        request stays inside the mod's limit. `still` is asked after the hold: a message that no
        longer holds, such as an approval already given, is dropped."""
        if self._worker is None:
            return False  # no voice agent: lost at once, never held
        queued = False
        with contextlib.suppress(TimeoutError):  # a reply that never records cannot hold it
            async with asyncio.timeout(HOLD_SECONDS):
                await self._delivering.acquire()
                queued = True
                await self._recorded.wait()
        try:
            if self._worker is None:
                return False
            if not still():
                return True  # outdated while it waited: saying it now would be wrong
            self._recorded.clear()  # this message's own reply is on its way: the next one waits
            return await self._append(content)
        finally:
            if queued:
                self._delivering.release()

    async def _append(self, content: str, *, run: bool = True) -> bool:
        worker = self._worker
        if worker is None:
            return False
        message: Any = {"role": DEVELOPER, "content": content}
        if run:
            self._asked = time.monotonic()
        await worker.queue_frame(LLMMessagesAppendFrame(messages=[message], run_llm=run))
        return True

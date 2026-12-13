"""The voice server: one pipecat bot per voice client on the stock runner, with the routes of
the mod, the tray and the settings page."""

from __future__ import annotations

import asyncio
import sys

from loguru import logger
from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import LLMMessagesAppendFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext, LLMContextMessage
from pipecat.processors.aggregators.llm_context_summarizer import SummaryAppliedEvent
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    UserTurnStoppedMessage,
)
from pipecat.runner.run import app, main
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.transports.base_transport import TransportParams
from pipecat.workers.runner import WorkerRunner

from . import desktop, routes, services, settings, web
from .bridge import DEVELOPER, TOOLS, Bridge
from .history import COMPACTED, History, Line
from .processors import Microphone, MuteGate, Preamble, Typed

IDLE_SECONDS = 3600.0  # a Claude Code turn can run for minutes in silence
RUNNERS: set[WorkerRunner] = set()  # the voice sessions running now, ended on shutdown
STOPPING = asyncio.Event()  # set on shutdown: a session still setting up does not start
POLL_SECONDS = 25.0  # under the 30 s limit of a mod's HTTP call

BRIDGE = Bridge(interval=30.0)
MICROPHONE = Microphone()
HISTORY = History()


RECONNECTED = (
    "The operator reconnected: the conversation above goes on. Say one short line that you are "
    "back, without repeating what was said."
)


def _messages(lines: list[Line]) -> list[LLMContextMessage]:
    """The saved conversation as the voice agent's memory. It must open with the operator's turn."""
    while lines and lines[0]["who"] != "you":
        lines = lines[1:]
    return [
        {"role": "user" if line["who"] == "you" else "assistant", "content": line["text"]}
        for line in lines
    ]


def compacted(event: SummaryAppliedEvent) -> str:
    """The chat board's marker for a summary: the agent no longer holds the older messages."""
    count = event.summarized_message_count
    return (
        f"Compacted here: {count} older message{'' if count == 1 else 's'} summarized, "
        f"the newest {event.preserved_message_count} kept"
    )


async def bot(runner_args: RunnerArguments) -> None:
    """Runs one voice session with the settings saved now. The runner calls it per client."""
    current = settings.load()
    BRIDGE.interval = current.narration_seconds
    params = {"webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True)}
    transport = await create_transport(runner_args, params)
    llm = services.llm(current.llm, prompt=current.prompt)
    BRIDGE.register(llm)

    recalled = HISTORY.begin()
    context = LLMContext(
        messages=_messages(recalled), tools=ToolsSchema(standard_tools=list(TOOLS))
    )
    window = await services.window(current.llm)
    BRIDGE.context.begin(services.budget(window), _messages(recalled))
    BRIDGE.context.bind(context)
    user, assistant = LLMContextAggregatorPair(
        context,
        user_params=services.turn(),
        assistant_params=services.context(current.llm, window=window),
    )
    pipeline = Pipeline(
        [
            transport.input(),
            MuteGate(MICROPHONE),
            Typed(HISTORY),
            services.stt(current.stt),
            user,
            llm,
            Preamble(),
            services.tts(current.tts, speed=current.speed),
            transport.output(),
            assistant,
        ]
    )
    worker = PipelineWorker(
        pipeline, idle_timeout_secs=IDLE_SECONDS, params=PipelineParams(enable_metrics=True)
    )
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)

    greeting = {"pending": False}  # the greeting is not saved: each connection has one

    @worker.rtvi.event_handler("on_client_ready")
    async def _on_client_ready(rtvi: object) -> None:
        greeting["pending"] = True
        opening = RECONNECTED if recalled else current.greeting
        message = {"role": DEVELOPER, "content": f"{opening}\n{BRIDGE.linked_line()}"}
        await worker.queue_frame(LLMMessagesAppendFrame(messages=[message], run_llm=True))

    @transport.event_handler("on_client_disconnected")
    async def _on_client_disconnected(transport: object, client: object) -> None:
        await runner.cancel()

    @user.event_handler("on_user_turn_stopped")
    async def _on_user_turn_stopped(
        aggregator: object, strategy: object, message: UserTurnStoppedMessage
    ) -> None:
        HISTORY.add("you", message.content or "")

    @assistant.event_handler("on_assistant_turn_started")
    async def _on_assistant_turn_started(aggregator: object) -> None:
        BRIDGE.replying(worker)

    @assistant.event_handler("on_assistant_turn_stopped")
    async def _on_assistant_turn_stopped(
        aggregator: object, message: AssistantTurnStoppedMessage
    ) -> None:
        BRIDGE.recorded(worker)
        if greeting["pending"]:
            greeting["pending"] = False
            return
        HISTORY.add("agent", message.content)

    @assistant.event_handler("on_summary_applied")
    async def _on_summary_applied(
        aggregator: object, summarizer: object, event: SummaryAppliedEvent
    ) -> None:
        HISTORY.add(COMPACTED, compacted(event))

    if STOPPING.is_set():  # the server began stopping while this session set up
        return
    BRIDGE.attach(worker)
    RUNNERS.add(runner)  # no await since the check: end_sessions sees it or it never starts
    try:
        await runner.run()
    finally:
        RUNNERS.discard(runner)
        BRIDGE.detach(worker)
        BRIDGE.context.reset()  # no window: the gauge waits for the next connection


async def end_sessions() -> None:
    """Ends every voice session, so a server shutting down has no session left to wait for. A
    session still setting up sees STOPPING and does not start."""
    STOPPING.set()
    await asyncio.gather(
        *(runner.cancel(reason="the server is stopping") for runner in list(RUNNERS)),
        return_exceptions=True,
    )


def serve() -> None:
    """Serves on this computer only. Missing keys do not stop the server: the settings page
    names them."""
    port, token = settings.port(), settings.token()
    routes.mount(
        app,
        bridge=BRIDGE,
        microphone=MICROPHONE,
        history=HISTORY,
        token=token,
        port=port,
        poll=POLL_SECONDS,
    )
    web.mount(app, token=token)
    desktop.lifespan(app, port=port, active=BRIDGE.active, end_sessions=end_sessions)
    for problem in settings.problems():
        logger.warning("voice-relay: {}", problem)
    sys.modules["__main__"].bot = bot  # type: ignore[attr-defined]  # the runner looks there
    sys.argv = [sys.argv[0], "-t", "webrtc", "--host", settings.HOST, "--port", str(port)]
    main()


if __name__ == "__main__":
    serve()

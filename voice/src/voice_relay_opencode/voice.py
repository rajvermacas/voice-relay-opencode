"""The voice pipeline: the operator's speech in, the agent's speech out, over WebRTC from the voice window.

One voice window at a time. Session reports reach the agent as notes in its conversation; answers and approval
requests make it speak, progress and typed prompts only inform it. Reports that come while no window is open
wait, and the agent hears them when the next window connects.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from loguru import logger
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import LLMMessagesAppendFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.services.kokoro.tts import KokoroTTSService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.openai.stt import OpenAISTTService
from pipecat.services.openrouter.llm import OpenRouterLLMService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    ConnectionMode,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.agent import PROMPT, Agent, note
from voice_relay_opencode.settings import Settings

PENDING = 20  # reports kept while no voice window is open
IDLE_SECONDS = 3600.0  # a session can work for many minutes while the operator says nothing


class Voice:
    def __init__(self, agent: Agent, load: Any = settings_module.load) -> None:
        self.agent = agent
        self.load = load
        # One voice window at a time, but the newest wins: Pipecat's SINGLE mode would refuse it instead, and a
        # tab that died without closing would then lock every new window out.
        self.handler = SmallWebRTCRequestHandler(connection_mode=ConnectionMode.MULTIPLE)
        self.worker: PipelineWorker | None = None
        self.connection: SmallWebRTCConnection | None = None
        self.context: LLMContext | None = None  # the last window's conversation, shown until the next one starts
        self.pending: deque[str] = deque(maxlen=PENDING)

    @property
    def connected(self) -> bool:
        return self.worker is not None

    def conversation(self) -> list[dict[str, str]]:
        """What was said in the voice window, oldest first: the operator, the agent, and session notes."""
        lines = []
        for message in self.context.get_messages() if self.context else []:
            role, content = message.get("role"), message.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
                continue
            note = role == "user" and content.startswith("[")
            lines.append({"from": "session" if note else "operator" if role == "user" else "agent", "text": content})
        return lines

    async def offer(self, body: dict[str, Any]) -> dict[str, str] | None:
        """Answers the voice window's WebRTC offer and starts the pipeline once the connection is up."""
        request = SmallWebRTCRequest.from_dict(body)
        return await self.handler.handle_web_request(request, self._connected)

    async def _connected(self, connection: SmallWebRTCConnection) -> None:
        old, self.connection = self.connection, connection
        if self.worker is not None:
            await self.worker.cancel(reason="a new voice window connected")
        if old is not None:
            await old.disconnect()
        asyncio.get_running_loop().create_task(self._run(connection))

    async def _run(self, connection: SmallWebRTCConnection) -> None:
        worker = self._build(connection, self.load())
        self.worker = worker
        try:
            await PipelineRunner(handle_sigint=False).run(worker)
        except Exception:  # noqa: BLE001 - a broken voice window must not take the server down
            logger.exception("the voice pipeline stopped")
        finally:
            if self.worker is worker:
                self.worker = None

    def _build(self, connection: SmallWebRTCConnection, chosen: Settings) -> PipelineWorker:
        transport = SmallWebRTCTransport(connection, TransportParams(audio_in_enabled=True, audio_out_enabled=True))
        stt = OpenAISTTService(
            api_key="local", base_url=chosen.stt_url, model=chosen.stt_model, language=_language(chosen.stt_language)
        )
        llm = OpenRouterLLMService(api_key=chosen.openrouter_api_key, model=chosen.llm_model)
        tts = KokoroTTSService(voice_id=chosen.tts_voice)
        for name in self.agent.handlers:
            llm.register_function(name, self._tool)
        messages: list[Any] = [{"role": "system", "content": PROMPT}]
        if self.pending:
            messages.append({"role": "user", "content": "\n".join(self.pending)})
            self.pending.clear()
        context = self.context = LLMContext(messages, ToolsSchema(standard_tools=self.agent.tools))
        pair = LLMContextAggregatorPair(context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()))
        pipeline = Pipeline([transport.input(), stt, pair.user(), llm, tts, transport.output(), pair.assistant()])
        return PipelineWorker(pipeline, params=PipelineParams(), idle_timeout_secs=IDLE_SECONDS)

    async def _tool(self, params: FunctionCallParams) -> None:
        await params.result_callback(await self.agent.call(params.function_name, dict(params.arguments)))

    async def narrate(self) -> None:
        """Forever: hands each session report to the agent, or keeps it until a voice window connects."""
        while True:
            line, speak = note(await self.agent.bridge.events.get())
            worker = self.worker
            if worker is None:
                if speak:
                    self.pending.append(line)
                continue
            await worker.queue_frame(LLMMessagesAppendFrame(messages=[{"role": "user", "content": line}], run_llm=speak))

    async def close(self) -> None:
        if self.worker is not None:
            await self.worker.cancel(reason="the voice server stops")
        await self.handler.close()


def _language(code: str) -> Language | None:
    try:
        return Language(code)
    except ValueError:
        return None

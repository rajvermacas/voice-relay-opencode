"""What keeps the voice from working, in words the operator can act on: one sentence per problem.

Each provider is asked once per check: the transcription server for its models, OpenRouter for the key and
the model, and the disk for the Kokoro voice. A check costs a few local and network requests, so callers run
it when a session links and now and then from the voice window, not in a loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx

from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.settings import Settings

OPENROUTER = "https://openrouter.ai/api/v1"
KOKORO = Path.home() / ".cache" / "pipecat" / "kokoro-onnx"
KOKORO_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")
TIMEOUT = httpx.Timeout(5.0)
SETTINGS = "Fix it on the settings page (/voice-relay settings)."


async def problems(
    load: Callable[[], Settings] = settings_module.load,
    transport: httpx.AsyncBaseTransport | None = None,
    kokoro: Path = KOKORO,
) -> list[str]:
    """Every problem found, or an empty list when the voice should work."""
    chosen = load()
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as http:
        found = await asyncio.gather(_speech_to_text(http, chosen), _agent(http, chosen))
    return [problem for problem in [found[0], *found[1], _voice(chosen, kokoro), _projects(chosen)] if problem]


async def _speech_to_text(http: httpx.AsyncClient, chosen: Settings) -> str | None:
    url = f"{chosen.stt_url.rstrip('/')}/models"
    try:
        reply = await http.get(url)
    except httpx.HTTPError:
        return f"The speech-to-text server at {chosen.stt_url} does not answer. Start it, or {_lower(SETTINGS)}"
    if reply.status_code >= 400:
        return f"The speech-to-text server at {chosen.stt_url} answers {reply.status_code}. {SETTINGS}"
    return None


async def _agent(http: httpx.AsyncClient, chosen: Settings) -> list[str]:
    """The key and the model are separate mistakes, so both are reported."""
    try:
        model = await http.get(f"{OPENROUTER}/models/{chosen.llm_model}/endpoints")
        key = None
        if chosen.openrouter_api_key:
            auth = {"authorization": f"Bearer {chosen.openrouter_api_key}"}
            key = await http.get(f"{OPENROUTER}/key", headers=auth)
    except httpx.HTTPError:
        return ["OpenRouter does not answer, so the voice agent cannot think. Check the network."]
    found = []
    if key is None:
        found.append(f"No OpenRouter key is saved, so the voice agent cannot think. {SETTINGS}")
    elif key.status_code in (401, 403):
        found.append(f"OpenRouter refuses the saved key. {SETTINGS}")
    if model.status_code == 404:
        found.append(f"OpenRouter has no model called {chosen.llm_model}. {SETTINGS}")
    return found


def _voice(chosen: Settings, kokoro: Path) -> str | None:
    missing = [name for name in KOKORO_FILES if not (kokoro / name).exists()]
    if missing:
        return "The Kokoro voice is not downloaded yet; the first voice window downloads it (about 340 MB)."
    if not chosen.tts_voice.strip():
        return f"No Kokoro voice is chosen. {SETTINGS}"
    return None


def _projects(chosen: Settings) -> str | None:
    roots = chosen.project_roots()
    if roots and not any(root.is_dir() for root in roots):
        shown = ", ".join(str(root) for root in roots)
        return f"No projects folder exists at {shown}, so sessions cannot be opened by voice. {SETTINGS}"
    return None


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]

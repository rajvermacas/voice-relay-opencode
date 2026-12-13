"""A stop signal ends the voice sessions, since uvicorn's shutdown waits for them with no limit."""

from __future__ import annotations

import asyncio
import signal
from typing import Any

from voice_relay import desktop, run


async def test_a_stop_signal_reaches_uvicorn_and_ends_the_voice_sessions() -> None:
    seen: list[int] = []
    ended = asyncio.Event()

    async def end_sessions() -> None:
        ended.set()

    uvicorn_handler = signal.signal(signal.SIGTERM, lambda signum, frame: seen.append(signum))
    try:
        restore = desktop._end_sessions_on_exit(end_sessions)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(ended.wait(), timeout=1)
        assert seen == [signal.SIGTERM], "uvicorn's own handler still runs first"
        restore()
        signal.raise_signal(signal.SIGTERM)
        assert seen == [signal.SIGTERM, signal.SIGTERM]  # put back: no longer ends sessions
    finally:
        signal.signal(signal.SIGTERM, uvicorn_handler)


async def test_end_sessions_cancels_every_running_voice_session() -> None:
    cancelled: list[str] = []

    class Runner:
        def __init__(self, name: str) -> None:
            self.name = name

        async def cancel(self, reason: str | None = None) -> None:
            cancelled.append(self.name)

    runners: list[Any] = [Runner("one"), Runner("two")]
    run.RUNNERS.update(runners)
    try:
        await run.end_sessions()
    finally:
        run.RUNNERS.difference_update(runners)
    assert sorted(cancelled) == ["one", "two"]
    assert run.STOPPING.is_set()  # so a session still setting up returns before it starts
    run.STOPPING.clear()

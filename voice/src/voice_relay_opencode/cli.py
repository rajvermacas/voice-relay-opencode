"""voice-relay-opencode serve | start | tray: run the voice server in the foreground or the background, or its
menu-bar icon."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator

import uvicorn

from voice_relay_opencode.app import create_app
from voice_relay_opencode.bridge import Bridge
from voice_relay_opencode.config import HOME, PORT, SERVICE, token
from voice_relay_opencode.launcher import Launcher
from voice_relay_opencode.pages import Opener

START_SECONDS = 20.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="voice-relay-opencode")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the voice server in the foreground")
    commands.add_parser("start", help="start the voice server in the background unless it already runs")
    commands.add_parser("tray", help="show the menu-bar icon of a running voice server (macOS)")
    chosen = parser.parse_args(argv).command
    if chosen == "tray":
        from voice_relay_opencode.tray import run  # noqa: PLC0415 - AppKit loads only for the icon

        return run()
    return serve() if chosen == "serve" else start()


def serve() -> int:
    # Linked sessions hold long polls open, so a quit must not wait for every request to finish.
    config = uvicorn.Config(None, host="127.0.0.1", port=PORT, log_level="warning", timeout_graceful_shutdown=2)  # type: ignore[arg-type]
    server = uvicorn.Server(config)
    from voice_relay_opencode.agent import Agent  # noqa: PLC0415 - Pipecat loads only when the server runs
    from voice_relay_opencode.voice import Voice  # noqa: PLC0415

    bridge, launcher = Bridge(), Launcher()
    voice = Voice(Agent(bridge, launcher))
    stop = lambda: setattr(server, "should_exit", True)  # noqa: E731
    secret = token()
    opener = Opener(f"http://127.0.0.1:{PORT}", secret)
    config.app = create_app(bridge, secret, quit=stop, voice=voice, launcher=launcher, opener=opener)
    with tray():
        server.run()
    return 0


@contextlib.contextmanager
def tray() -> Iterator[None]:
    """Runs the menu-bar icon next to the server on macOS, unless VOICE_RELAY_OPENCODE_TRAY=off."""
    if sys.platform != "darwin" or os.environ.get("VOICE_RELAY_OPENCODE_TRAY") == "off":
        yield
        return
    icon = subprocess.Popen([sys.executable, "-m", "voice_relay_opencode.cli", "tray"], stdin=subprocess.DEVNULL)
    try:
        yield
    finally:
        icon.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            icon.wait(timeout=5)


def start() -> int:
    """Starts the server detached from this process, so it outlives the OpenCode session that asked for it."""
    if up():
        return 0
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "server.log").open("ab") as log:
        command = [sys.executable, "-m", "voice_relay_opencode.cli", "serve"]
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if up():
            return 0
        time.sleep(0.25)
    print(f"the voice server did not start; see {HOME / 'server.log'}", file=sys.stderr)
    return 1


def up() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=1) as reply:
            return json.load(reply).get("service") == SERVICE
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    raise SystemExit(main())

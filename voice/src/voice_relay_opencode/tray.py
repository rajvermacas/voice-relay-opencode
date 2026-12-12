"""The menu-bar icon (macOS): a dot whose color says what the voice relay is doing, and a menu to drive it.

It runs as its own process next to the server, since AppKit needs the main thread and the server's event loop
holds it. It reads the server over HTTP, like the voice window, and quits when the server stops answering.

Colors: red, a problem to fix in settings; orange, a session waits for approval; blue, a session works; green,
the voice window listens; grey, no voice window.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from voice_relay_opencode.config import PORT, token

POLL_SECONDS = 2.0
PROBLEM_SECONDS = 60.0  # a problems check asks the providers, so it runs far less often than the state poll
GONE_SECONDS = 10.0  # the server stopped answering this long ago: the icon goes too
COLORS = {"problem": (0.80, 0.22, 0.17), "waiting": (0.85, 0.51, 0.17), "working": (0.18, 0.44, 0.87),
          "listening": (0.20, 0.66, 0.33), "idle": (0.55, 0.55, 0.55)}  # fmt: skip


@dataclass
class Status:
    """What the icon shows, as last read from the server."""

    connected: bool = False
    sessions: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def look(status: Status) -> tuple[str, str]:
    """The icon's color name and its tooltip for a status."""
    waiting = [s["name"] for s in status.sessions if s.get("waiting")]
    working = [s["name"] for s in status.sessions if s.get("running")]
    if status.problems:
        return "problem", status.problems[0]
    if waiting:
        return "waiting", f"{', '.join(waiting)} waits for your approval in OpenCode"
    if working:
        return "working", f"{', '.join(working)} is working"
    if status.connected:
        return "listening", "Listening"
    return "idle", "No voice window is open"


def menu_lines(status: Status) -> list[str]:
    """The menu's session lines: each linked session with what it does."""
    if not status.sessions:
        return ["No session is linked"]
    lines = []
    for session in status.sessions:
        doing = f"waits: {session['waiting']}" if session.get("waiting") else "working" if session.get("running") else "idle"
        lines.append(f"{session['name']} — {doing}")
    return lines


class Server:
    """The voice server as the icon reads and drives it."""

    def __init__(self, base: str, secret: str) -> None:
        self.base, self.secret = base, secret

    def get(self, path: str) -> dict[str, Any]:
        request = urllib.request.Request(self.base + path, headers={"authorization": f"Bearer {self.secret}"})
        with urllib.request.urlopen(request, timeout=10) as reply:
            return json.load(reply)

    def post(self, path: str, body: dict[str, Any]) -> None:
        headers = {"authorization": f"Bearer {self.secret}", "content-type": "application/json"}
        request = urllib.request.Request(self.base + path, json.dumps(body).encode(), headers)
        with urllib.request.urlopen(request, timeout=10):
            pass


def run() -> int:  # pragma: no cover - drives AppKit; look() and menu_lines() carry the logic
    if sys.platform != "darwin":
        return 0
    from voice_relay_opencode import tray_macos  # noqa: PLC0415 - PyObjC is installed on macOS only

    server = Server(f"http://127.0.0.1:{PORT}", token())
    status, seen = Status(), {"answer": time.monotonic(), "problems": 0.0}

    def refresh() -> Status | None:
        try:
            status.sessions = server.get("/control/state")["sessions"]
            status.connected = bool(server.get("/control/conversation")["connected"])
            if time.monotonic() - seen["problems"] > PROBLEM_SECONDS:
                status.problems = server.get("/control/problems")["problems"]
                seen["problems"] = time.monotonic()
            seen["answer"] = time.monotonic()
        except (OSError, ValueError, KeyError):
            if time.monotonic() - seen["answer"] > GONE_SECONDS:
                return None
        return status

    actions = {
        "Open voice window": lambda: server.post("/control/open", {"page": "voice", "force": True}),
        "Settings": lambda: server.post("/control/open", {"page": "settings"}),
        "Quit voice server": lambda: server.post("/control/quit", {}),
    }
    latest: list[Status | None] = [status]

    def poll() -> None:  # network calls stay off the main thread, so the menu never freezes
        while latest[0] is not None:
            latest[0] = refresh()
            time.sleep(POLL_SECONDS)

    threading.Thread(target=poll, daemon=True).start()
    tray_macos.run(lambda: latest[0], actions)
    return 0

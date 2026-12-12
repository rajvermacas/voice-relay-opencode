"""Where the voice server keeps its files, and the token that keeps other local programs out."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

HOME = Path(os.environ.get("VOICE_RELAY_OPENCODE_HOME") or Path.home() / ".config" / "voice-relay-opencode")
PORT = int(os.environ.get("VOICE_RELAY_OPENCODE_PORT") or 7870)
SERVICE = "voice-relay-opencode"


def token() -> str:
    """The shared secret of the server and the OpenCode plugin, made on first use and readable by the user only."""
    path = HOME / "token"
    if path.exists():
        return path.read_text().strip()
    HOME.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(value)
    return value

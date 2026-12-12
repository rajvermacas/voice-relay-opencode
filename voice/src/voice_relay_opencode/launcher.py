"""Opening OpenCode sessions by voice: find the project folder by its spoken name, open a terminal there, and
recognize the new session when its OpenCode plugin asks whether it was opened by voice.

A new session gets an id chosen here (`opencode --session <id>`), so only that session links. A resumed one
(`opencode --continue`) is recognized by its folder instead, since OpenCode picks the session to continue.
"""

from __future__ import annotations

import difflib
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PENDING_SECONDS = 600.0  # a session opened without a task links at its first prompt, which may take a while
BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


class LaunchError(RuntimeError):
    """The folder is unclear or the terminal did not open."""


@dataclass(frozen=True)
class Launch:
    folder: Path
    session_id: str | None  # None when resuming: OpenCode picks the session
    until: float


class Launcher:
    def __init__(self, open_terminal: Callable[[Path, list[str]], None] | None = None) -> None:
        self.open_terminal = open_terminal or _open_terminal
        self.pending: list[Launch] = []

    def find(self, name: str, roots: list[Path]) -> Path:
        """The one folder the spoken name points to, among the subfolders of the roots."""
        candidates = _folders(roots)
        wanted = _key(name)
        if not wanted:
            msg = "say which project folder to open"
            raise LaunchError(msg)
        for test in (lambda k: k == wanted, lambda k: k.startswith(wanted), lambda k: wanted in k):
            found = sorted({path for path in candidates if test(_key(path.name))})
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                msg = f"{name!r} matches several folders: {', '.join(p.name for p in found[:6])}"
                raise LaunchError(msg)
        close = difflib.get_close_matches(wanted, [_key(p.name) for p in candidates], n=1, cutoff=0.75)
        if close:
            return next(p for p in candidates if _key(p.name) == close[0])
        msg = f"no project folder called {name!r} in {', '.join(str(r) for r in roots)}"
        raise LaunchError(msg)

    def open(self, folder: Path, *, task: str = "", resume: bool = False) -> str | None:
        """Opens OpenCode in a new terminal; returns the new session's id, or None for a resumed one."""
        session_id = None if resume else new_session_id()
        command = ["opencode", "--continue"] if resume else ["opencode", "--session", session_id]
        if task.strip():
            command += ["--prompt", task.strip()]
        self.open_terminal(folder, command)
        self._expire()
        self.pending.append(Launch(folder.resolve(), session_id, time.monotonic() + PENDING_SECONDS))
        return session_id

    def claim(self, session_id: str, cwd: str) -> bool:
        """True once for a session this server opened, matched by its id, or by its folder when resumed."""
        self._expire()
        folder = Path(cwd).resolve()
        match = next((launch for launch in self.pending if launch.session_id == session_id), None)
        match = match or next((l for l in self.pending if l.session_id is None and l.folder == folder), None)
        if match is None:
            return False
        self.pending.remove(match)
        return True

    def _expire(self) -> None:
        now = time.monotonic()
        self.pending = [launch for launch in self.pending if launch.until > now]


def new_session_id() -> str:
    """An id in OpenCode's own form for sessions: newest sorts first, the rest random."""
    value = ~(int(time.time() * 1000) * 0x1000 + secrets.randbelow(0x1000))
    stamp = "".join(f"{(value >> (40 - 8 * index)) & 0xFF:02x}" for index in range(6))
    return "ses_" + stamp + "".join(secrets.choice(BASE62) for _ in range(14))


def _folders(roots: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for root in roots:
        if root.is_dir():
            found.update(p.resolve() for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    return sorted(found)


def _key(name: str) -> str:
    """A name as speech and folders can agree on it: lower case, numbers as digits, no spaces or punctuation."""
    words = re.findall(r"[a-z]+|\d+", name.lower())
    return "".join(NUMBERS.get(word, word) for word in words)


NUMBERS = {
    word: str(value)
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen twenty".split()
    )
}


def _open_terminal(folder: Path, command: list[str]) -> None:
    line = f"cd {shlex.quote(str(folder))} && exec {shlex.join(command)}"
    if sys.platform == "darwin":
        quoted = line.replace("\\", "\\\\").replace('"', '\\"')
        script = f'tell application "Terminal"\n  do script "{quoted}"\n  activate\nend tell'
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30, check=False)
    elif terminal := shutil.which("x-terminal-emulator"):
        subprocess.Popen([terminal, "-e", "sh", "-c", line], start_new_session=True, env=os.environ.copy())  # noqa: S603
        return
    else:
        msg = "no terminal to open: this works on macOS, or on Linux with x-terminal-emulator"
        raise LaunchError(msg)
    if result.returncode != 0:
        msg = f"the terminal did not open: {result.stderr.strip() or result.returncode}"
        raise LaunchError(msg)

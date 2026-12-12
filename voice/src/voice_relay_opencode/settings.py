"""The voice providers and their settings, kept in settings.env in the server's folder.

Speech to text goes to any OpenAI-compatible transcription server (local Parakeet by default), the voice
agent runs on OpenRouter, and Kokoro speaks on this machine.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

from dotenv import dotenv_values

from voice_relay_opencode.config import HOME

FILE = HOME / "settings.env"


@dataclass(frozen=True)
class Settings:
    stt_url: str = "http://127.0.0.1:4200/v1"
    stt_model: str = "parakeet"
    stt_language: str = "en"
    openrouter_api_key: str = ""
    llm_model: str = "anthropic/claude-haiku-5.5"
    tts_voice: str = "af_heart"
    projects: str = "~/Projects"  # where open_session looks for project folders; several split by ":"

    def project_roots(self) -> list[Path]:
        return [Path(part).expanduser() for part in self.projects.split(os.pathsep) if part.strip()]


KEYS = {field.name: field.name.upper() for field in fields(Settings)}  # field -> line name in settings.env
SECRETS = ("openrouter_api_key",)


def load(path: Path = FILE) -> Settings:
    """The saved settings over the defaults; OPENROUTER_API_KEY in the environment fills a missing key."""
    saved = {name: value for name, value in dotenv_values(path).items() if value is not None} if path.exists() else {}
    values = {field: saved[line] for field, line in KEYS.items() if saved.get(line, "").strip()}
    if "openrouter_api_key" not in values and os.environ.get("OPENROUTER_API_KEY"):
        values["openrouter_api_key"] = os.environ["OPENROUTER_API_KEY"]
    return Settings(**values)


def save(settings: Settings, path: Path = FILE) -> None:
    """Writes every setting, readable by the user only since it holds a key."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{line}={_quote(getattr(settings, field))}" for field, line in KEYS.items()]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write("\n".join(lines) + "\n")
    path.chmod(0o600)


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

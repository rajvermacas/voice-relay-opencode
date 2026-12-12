from __future__ import annotations

from pathlib import Path

import pytest

from voice_relay import bridge as bridge_module
from voice_relay import sessions as sessions_module


@pytest.fixture(autouse=True)
def remembered_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keeps the tests off the operator's own remembered project folders."""
    path = tmp_path / "projects.json"
    monkeypatch.setattr(bridge_module, "ROOTS_FILE", path)
    return path


@pytest.fixture(autouse=True)
def closed_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keeps the tests off the operator's own record of sessions closed by voice."""
    path = tmp_path / "closed-sessions.json"
    monkeypatch.setattr(sessions_module, "CLOSED_FILE", path)
    return path

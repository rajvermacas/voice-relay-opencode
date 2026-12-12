from __future__ import annotations

from pathlib import Path

import pytest

from voice_relay import bridge as bridge_module


@pytest.fixture(autouse=True)
def remembered_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keeps the tests off the operator's own remembered project folders."""
    path = tmp_path / "projects.json"
    monkeypatch.setattr(bridge_module, "ROOTS_FILE", path)
    return path

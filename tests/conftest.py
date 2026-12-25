"""Shared pytest fixtures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def mock_evo_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Redirect Evolution mail cache roots to tmp_path."""
    cache_root = tmp_path / "cache" / "evolution" / "mail"
    local_root = tmp_path / "local" / "evolution" / "mail"
    cache_root.mkdir(parents=True, exist_ok=True)
    local_root.mkdir(parents=True, exist_ok=True)

    def _fake_expanduser(path: str) -> str:
        if path.startswith("~/.cache/evolution/mail"):
            return path.replace("~/.cache/evolution/mail", str(cache_root))
        if path.startswith("~/.local/share/evolution/mail"):
            return path.replace("~/.local/share/evolution/mail", str(local_root))
        return os.path.abspath(path)

    monkeypatch.setattr(os.path, "expanduser", _fake_expanduser)
    return cache_root

"""Tests for the helper-process scan of cached message bodies."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from eds_mcp import EdsClientError
from eds_mcp.mail_scan import scan_cached_bodies


def _write_cached(mock_evo_roots: Path, uid: str, raw: str) -> None:
    cur_dir = mock_evo_roots / "acc" / "folders" / "Inbox" / "cur" / "00"
    cur_dir.mkdir(parents=True, exist_ok=True)
    (cur_dir / uid).write_text(raw, encoding="utf-8")


def test_scan_cached_bodies_in_helper_process(mock_evo_roots: Path) -> None:
    _write_cached(
        mock_evo_roots,
        "1",
        "Content-Type: text/plain; charset=utf-8\n"
        "Content-Transfer-Encoding: quoted-printable\n\nCr=C3=A8me BR=C3=9BL=C3=89E recipe",
    )
    _write_cached(mock_evo_roots, "2", "Subject: brûlée\n\nNothing here")
    _write_cached(
        mock_evo_roots,
        "3",
        "Content-Type: multipart/mixed; boundary=b\n\n--b\n\nBody\n"
        "--b\nContent-Type: application/zip\n\nbr=C3=BBl=C3=A9e\n--b--\n",
    )
    messages = [("1", "Inbox"), ("missing", "Inbox"), ("2", "Inbox"), ("3", "Inbox")]

    assert scan_cached_bodies("acc", messages, "brûlée") == [True, None, False, False]


def test_scan_cached_bodies_skips_helper_without_cached_files(
    mock_evo_roots: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("helper must not start")

    monkeypatch.setattr(subprocess, "run", _unexpected)
    assert scan_cached_bodies("acc", [("missing", "Inbox")], "x") == [None]
    assert scan_cached_bodies("acc", [], "x") == []


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (subprocess.TimeoutExpired("helper", 60), True),
        (subprocess.CalledProcessError(1, "helper"), False),
    ],
)
def test_scan_cached_bodies_reports_helper_failure(
    mock_evo_roots: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: subprocess.SubprocessError,
    retryable: bool,
) -> None:
    _write_cached(mock_evo_roots, "1", "Subject: a\n\nBody")

    def _fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(subprocess, "run", _fail)
    with pytest.raises(EdsClientError) as caught:
        scan_cached_bodies("acc", [("1", "Inbox")], "x")
    assert caught.value.retryable is retryable

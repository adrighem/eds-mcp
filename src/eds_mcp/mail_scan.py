"""Body scan of cached messages in a short-lived helper process."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import Sequence

from . import EdsClientError
from .mail_cache import get_cached_message_path
from .mail_parser import extract_body_text, iter_text_part_lines

logger = logging.getLogger(__name__)

BODY_SCAN_TIMEOUT_SECONDS = 60


def _file_body_contains(message_path: str, needle_cf: str) -> bool | None:
    """Return whether a cached message body contains the needle, or None if unreadable."""
    try:
        with open(message_path, encoding="utf-8", errors="replace") as handle:
            raw = "".join(iter_text_part_lines(handle))
    except OSError as exc:
        logger.warning("Failed to read cached message at %s: %s", message_path, exc)
        return None
    return needle_cf in extract_body_text(raw).casefold()


def scan_cached_bodies(
    account_uid: str,
    messages: Sequence[tuple[str, str]],
    query: str,
) -> list[bool | None]:
    """Search cached bodies of `(message_uid, folder)` pairs; None marks a cache miss.

    Parsing hundreds of messages leaves the heap of a long-lived process enlarged, even
    after every object is freed. A short-lived helper process returns it all to the OS.
    """
    results: list[bool | None] = [None] * len(messages)
    cached = [
        (idx, path)
        for idx, (uid, folder) in enumerate(messages)
        if (path := get_cached_message_path(account_uid, uid, folder))
    ]
    if not cached:
        return results
    request = {"needle": query.casefold(), "paths": [path for _, path in cached]}
    try:
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "eds_mcp.mail_scan"],
            input=json.dumps(request),
            stdout=subprocess.PIPE,
            encoding="utf-8",
            timeout=BODY_SCAN_TIMEOUT_SECONDS,
            check=True,
        )
    except subprocess.SubprocessError as exc:
        raise EdsClientError(
            f"Cached body scan failed: {type(exc).__name__}",
            retryable=isinstance(exc, subprocess.TimeoutExpired),
            hint="Lower 'max_scanned' or set 'folder_name'.",
        ) from exc
    for (idx, _), hit in zip(cached, json.loads(completed.stdout), strict=True):
        results[idx] = hit
    return results


def _scan_helper_main() -> None:
    """Entry point of the `scan_cached_bodies` helper process (JSON on stdin and stdout)."""
    request = json.load(sys.stdin)
    needle_cf = request["needle"]
    json.dump([_file_body_contains(path, needle_cf) for path in request["paths"]], sys.stdout)


if __name__ == "__main__":
    _scan_helper_main()

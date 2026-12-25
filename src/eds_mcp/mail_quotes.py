"""Quoted reply-history stripping for EN/NL/DE/NO/FR mail."""

from __future__ import annotations

import re

_SEPARATOR_LINE_RE = re.compile(
    r"^\s*(?:-{3,}\s*(?:original message|oorspronkelijk bericht|urspr[uü]ngliche nachricht|"
    r"opprinnelig melding|forwarded message|doorgestuurd bericht|weitergeleitete nachricht)\s*-{0,}"
    r"|_{16,})\s*$",
    re.IGNORECASE,
)
_SINGLE_LINE_ATTRIBUTION_RE = re.compile(
    r"^\s*(?:on\s+.+\bwrote:|op\s+.+\bschreef(?:\s+.+)?:|am\s+.+\bschrieb(?:\s+.+)?:"
    r"|den\s+.+\bskrev(?:\s+.+)?:|le\s+.+\ba\s+[ée]crit\s*:)\s*$",
    re.IGNORECASE,
)
_WRAPPED_ATTRIBUTION_START_RE = re.compile(r"^\s*(?:on|op|am|den)\s+.+$", re.IGNORECASE)
_WRAPPED_ATTRIBUTION_END_RE = re.compile(
    r"^.*\b(?:wrote|schreef|schrieb|skrev)\s*:\s*$", re.IGNORECASE
)
_HEADER_BLOCK_START_RE = re.compile(r"^\s*\*?(?:from|van|von|fra)\*?\s*:\s*\S+", re.IGNORECASE)
_HEADER_BLOCK_FOLLOW_RE = re.compile(
    r"^\s*\*?(?:sent|date|verzonden|datum|gesendet|sendt|dato|to|aan|an|til|cc|"
    r"subject|onderwerp|betreff|emne)\*?\s*:\s*",
    re.IGNORECASE,
)


def _is_header_block_at(lines: list[str], idx: int) -> bool:
    """Detect localized From:/Sent:/To:/Subject: reply header blocks."""
    if not _HEADER_BLOCK_START_RE.match(lines[idx]):
        return False
    follow_matches = 0
    for j in range(idx + 1, min(len(lines), idx + 6)):
        if not (stripped := lines[j].strip()):
            break
        if _HEADER_BLOCK_FOLLOW_RE.match(stripped):
            follow_matches += 1
    return follow_matches >= 2


def strip_quoted_text(text: str) -> str:
    """Strip quoted reply history across EN/NL/DE/NO formats while preserving inline replies."""
    if not text or not text.strip():
        return text
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    for idx, line in enumerate(lines):
        if _SEPARATOR_LINE_RE.match(line) or _is_header_block_at(lines, idx):
            lines = lines[:idx]
            break

    for idx, line in enumerate(lines):
        attr_len = 0
        if _SINGLE_LINE_ATTRIBUTION_RE.match(line):
            attr_len = 1
        elif (
            idx + 1 < len(lines)
            and _WRAPPED_ATTRIBUTION_START_RE.match(line)
            and _WRAPPED_ATTRIBUTION_END_RE.match(lines[idx + 1].strip())
        ):
            attr_len = 2
        if attr_len > 0:
            non_empty = [ln.strip() for ln in lines[idx + attr_len :] if ln.strip()]
            if non_empty and all(ln.startswith(">") for ln in non_empty):
                lines = lines[:idx]
                break

    kept: list[str] = []
    skip_next = False
    for idx, line in enumerate(lines):
        if skip_next:
            skip_next = False
            continue
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if _SINGLE_LINE_ATTRIBUTION_RE.match(stripped):
            nxt = next(
                (lines[k].strip() for k in range(idx + 1, len(lines)) if lines[k].strip()), ""
            )
            if not nxt or nxt.startswith(">"):
                continue
        if (
            idx + 1 < len(lines)
            and _WRAPPED_ATTRIBUTION_START_RE.match(stripped)
            and _WRAPPED_ATTRIBUTION_END_RE.match(lines[idx + 1].strip())
        ):
            nxt = next(
                (lines[k].strip() for k in range(idx + 2, len(lines)) if lines[k].strip()), ""
            )
            if not nxt or nxt.startswith(">"):
                skip_next = True
                continue
        kept.append(line)

    result = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return result if result else normalized.strip()

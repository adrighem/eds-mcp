"""MIME parsing, header normalization, and attachment handling for mail messages."""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from email import message_from_string
from email.header import decode_header
from email.message import Message
from email.parser import HeaderParser
from email.utils import getaddresses
from typing import Any

from . import ValidationError
from .mail_quotes import strip_quoted_text

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_COUNT = 10
MAX_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024
MAX_BODY_LENGTH = 10000

_SUBJECT_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|fwd|fw|aw|wg|vs|sv|antw|doorst|tr)(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)


def iter_text_part_lines(lines: Iterable[str]) -> Iterator[str]:
    """Yield RFC822 lines, omitting payloads of non-text leaf parts (attachments, images).

    Part headers and boundaries are kept, so the result parses to the same MIME structure.
    """
    boundaries: set[str] = set()
    header_lines: list[str] = []
    in_headers = True
    skipping = False
    for line in lines:
        if boundaries and line.startswith("--"):
            marker = line.rstrip()[2:]
            is_open = marker in boundaries
            if is_open or marker.removesuffix("--") in boundaries:
                header_lines, in_headers, skipping = [], is_open, False
                yield line
                continue
        if skipping:
            continue
        yield line
        if not in_headers:
            continue
        if line.strip():
            header_lines.append(line)
            continue

        headers = HeaderParser().parsestr("".join(header_lines))
        header_lines = []
        content_type = headers.get_content_type()
        # An embedded message starts with its own header block.
        in_headers = content_type == "message/rfc822"
        if content_type.startswith("multipart/"):
            if boundary := headers.get_boundary():
                boundaries.add(boundary)
        else:
            skipping = not content_type.startswith(("text/", "message/"))


def decode_mime_header(value: Any) -> str:
    """Decode RFC 2047 encoded header values safely into a single-line Unicode string."""
    if value is None or not (raw_str := str(value)):
        return ""
    try:
        chunks: list[str] = []
        for fragment, charset in decode_header(raw_str):
            if isinstance(fragment, bytes):
                try:
                    chunks.append(fragment.decode(charset or "utf-8", errors="replace"))
                except LookupError:
                    chunks.append(fragment.decode("latin-1", errors="replace"))
            else:
                chunks.append(str(fragment))
        joined = "".join(chunks)
    except (ValueError, LookupError, TypeError):
        joined = raw_str
    return re.sub(r"[\r\n\t]+", " ", joined).strip()


def clean_html(html: str) -> str:
    """Convert HTML into readable plain text without external dependencies."""
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<(br|p|div|li|tr)[^>]*>", "\n", cleaned, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", cleaned)
    for ent, ch in (
        ("&nbsp;", " "),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&amp;", "&"),
        ("&quot;", '"'),
        ("&#39;", "'"),
    ):
        text = text.replace(ent, ch)
    return re.sub(r"\n[ \t]*\n+", "\n\n", text).strip()


_REPORT_MIME_TYPES = frozenset({"message/delivery-status", "text/rfc822-headers", "message/rfc822"})


def _get_synthetic_part_filename(part: Message, root_msg: Message) -> str | None:
    """Derive diagnostic filename for report parts lacking explicit filename."""
    ctype = part.get_content_type().lower()
    if ctype not in _REPORT_MIME_TYPES or part == root_msg:
        return None
    if ctype == "message/delivery-status":
        return "delivery-status.txt"
    if ctype == "text/rfc822-headers":
        return "original-headers.txt"
    if ctype == "message/rfc822":
        return "original-message.eml"
    return None


def _extract_report_part_payload(part: Message) -> bytes:
    """Extract raw payload bytes from report parts cleanly."""
    raw_b = part.as_bytes()
    sep = b"\r\n\r\n" if b"\r\n\r\n" in raw_b else (b"\n\n" if b"\n\n" in raw_b else None)
    content_b = raw_b.split(sep, 1)[1] if sep else raw_b
    stripped = bytes(content_b).strip()
    return bytes(stripped + b"\n" if stripped else b"")


def _decode_part_payload(part: Message) -> str:
    ctype = part.get_content_type().lower()
    if ctype in _REPORT_MIME_TYPES:
        content_b = _extract_report_part_payload(part)
        charset = part.get_content_charset() or "utf-8"
        return content_b.decode(charset, errors="replace")

    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    if not isinstance(payload, (bytes, bytearray)):
        return str(payload)
    try:
        return bytes(payload).decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        return bytes(payload).decode("latin-1", errors="replace")


def _extract_body_from_msg(msg: Message, *, strip_quoted: bool = False) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    report_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part == msg:
                continue
            ctype = part.get_content_type().lower()
            if ctype in _REPORT_MIME_TYPES:
                text = _decode_part_payload(part).strip()
                if text:
                    header = (
                        "Delivery Status"
                        if ctype == "message/delivery-status"
                        else (
                            "Original Headers"
                            if ctype == "text/rfc822-headers"
                            else "Original Message"
                        )
                    )
                    report_parts.append(f"[{header}]\n{text}")
                continue

            if (
                part.is_multipart()
                or (part.get_content_disposition() or "").lower() == "attachment"
            ):
                continue

            if ctype == "text/plain":
                plain_parts.append(_decode_part_payload(part))
            elif ctype == "text/html":
                html_parts.append(_decode_part_payload(part))
    elif msg.get_content_type() == "text/html":
        html_parts.append(_decode_part_payload(msg))
    else:
        plain_parts.append(_decode_part_payload(msg))

    if plain_joined := "\n".join(p for p in plain_parts if p).strip():
        body = plain_joined
    elif html_joined := "\n".join(h for h in html_parts if h).strip():
        body = clean_html(html_joined)
    else:
        body = "No readable text content found."

    if strip_quoted and body != "No readable text content found.":
        body = strip_quoted_text(body)

    if report_parts:
        report_text = "\n\n".join(report_parts)
        if body == "No readable text content found.":
            body = report_text
        else:
            body = f"{body}\n\n{report_text}"

    return body


def extract_body_text(raw_content: str, *, strip_quoted: bool = False) -> str:
    """Extract plain-text (or cleaned HTML fallback) body from RFC822 content."""
    return _extract_body_from_msg(message_from_string(raw_content), strip_quoted=strip_quoted)


def parse_message_envelope(
    raw_or_msg: str | Message,
    *,
    max_chars: int = MAX_BODY_LENGTH,
    strip_quoted: bool = False,
) -> dict[str, Any]:
    """Parse RFC822 string or Message into compact headers, body, and truncation metadata."""
    msg = message_from_string(raw_or_msg) if isinstance(raw_or_msg, str) else raw_or_msg
    body = _extract_body_from_msg(msg, strip_quoted=strip_quoted)
    truncated = len(body) > max_chars
    if truncated:
        body = body[:max_chars]

    msg_id = re.sub(r"[\r\n\t]+", " ", str(msg.get("Message-ID") or "")).strip()
    in_reply_to = re.sub(r"[\r\n\t]+", " ", str(msg.get("In-Reply-To") or "")).strip()
    refs_raw = re.sub(r"[\r\n\t]+", " ", str(msg.get("References") or "")).strip()
    return {
        "from": decode_mime_header(msg.get("From")),
        "to": decode_mime_header(msg.get("To")),
        "cc": decode_mime_header(msg.get("Cc")),
        "subject": decode_mime_header(msg.get("Subject")),
        "date": decode_mime_header(msg.get("Date")),
        "message_id": msg_id,
        "in_reply_to": in_reply_to,
        "references": [tok for tok in refs_raw.split() if tok],
        "body": body,
        "truncated": truncated,
    }


def extract_text_from_message(raw_content: str) -> str:
    """Format RFC822 message into human-readable header + body text."""
    parsed = parse_message_envelope(raw_content, max_chars=MAX_BODY_LENGTH, strip_quoted=False)
    body = parsed["body"]
    if parsed["truncated"]:
        body += "\n\n[... content truncated due to length ...]"
    headers = [
        f"From: {parsed['from'] or None}",
        f"To: {parsed['to'] or None}",
        f"Subject: {parsed['subject'] or None}",
        f"Date: {parsed['date'] or None}",
        "-" * 40,
    ]
    return "\n".join(headers) + "\n" + body


def normalize_subject(subject: str | None) -> str:
    """Strip localized reply/forward prefixes and collapse whitespace."""
    if not subject:
        return ""
    cleaned = decode_mime_header(subject)
    while (updated := _SUBJECT_PREFIX_RE.sub("", cleaned)) != cleaned:
        cleaned = updated
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_email_addresses(*header_values: str | None) -> set[str]:
    """Extract normalized lowercase email addresses from RFC 5322 header strings."""
    inputs = [decode_mime_header(v) for v in header_values if v]
    if not inputs:
        return set()
    return {addr.strip().casefold() for _, addr in getaddresses(inputs) if addr and "@" in addr}


def list_attachments_from_message(raw_content: str) -> list[dict[str, str]]:
    """Return attachment metadata from raw RFC822 message."""
    msg = message_from_string(raw_content)
    attachments: list[dict[str, str]] = []
    seen_filenames: set[str] = set()

    for part in msg.walk():
        raw_fn = part.get_filename() or _get_synthetic_part_filename(part, msg)
        if not raw_fn:
            continue
        decoded_fn = decode_mime_header(raw_fn)
        if decoded_fn in seen_filenames:
            continue
        seen_filenames.add(decoded_fn)
        attachments.append({"filename": decoded_fn, "mime_type": part.get_content_type()})
    return attachments


def save_attachment_from_message(raw_content: str, attachment_name: str) -> str | None:
    """Save named attachment from raw RFC822 message to a temporary directory."""
    safe_name = os.path.basename(attachment_name)
    if not safe_name:
        return None
    msg = message_from_string(raw_content)
    for part in msg.walk():
        raw_fn = part.get_filename() or _get_synthetic_part_filename(part, msg)
        if not raw_fn:
            continue
        decoded_fn = decode_mime_header(raw_fn)
        if decoded_fn not in (attachment_name, safe_name):
            continue

        ctype = part.get_content_type().lower()
        payload_bytes: bytes
        if ctype in _REPORT_MIME_TYPES:
            payload_bytes = _extract_report_part_payload(part)
        else:
            decoded = part.get_payload(decode=True)
            if isinstance(decoded, (bytes, bytearray)):
                payload_bytes = bytes(decoded)
            elif isinstance(decoded, str):
                payload_bytes = decoded.encode(
                    part.get_content_charset() or "utf-8", errors="replace"
                )
            else:
                raw_payload = part.get_payload()
                payload_bytes = (
                    raw_payload.encode(part.get_content_charset() or "utf-8", errors="replace")
                    if isinstance(raw_payload, str)
                    else b""
                )

        temp_dir = tempfile.mkdtemp(prefix="eds_mcp_attachment_")
        dest_path = os.path.join(temp_dir, safe_name)
        try:
            with open(dest_path, "wb") as handle:
                handle.write(payload_bytes)
            return dest_path
        except OSError:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
    return None


def normalize_attachment_paths(attachment_paths: list[str] | None) -> list[str]:
    """Validate local attachment paths without exposing full directory paths in errors."""
    if not attachment_paths:
        return []
    if len(attachment_paths) > MAX_ATTACHMENT_COUNT:
        raise ValidationError(f"At most {MAX_ATTACHMENT_COUNT} attachments are allowed.")

    normalized_paths: list[str] = []
    total_bytes = 0
    for attachment_path in attachment_paths:
        norm = os.path.realpath(os.path.abspath(os.path.expanduser(attachment_path)))
        basename = os.path.basename(norm) or "attachment"
        try:
            stat_result = os.stat(norm)
        except OSError:
            raise ValidationError(
                f"Attachment '{basename}' is not a readable regular file."
            ) from None
        if not os.path.isfile(norm) or not os.access(norm, os.R_OK):
            raise ValidationError(f"Attachment '{basename}' is not a readable regular file.")
        total_bytes += stat_result.st_size
        if total_bytes > MAX_ATTACHMENT_TOTAL_BYTES:
            raise ValidationError("Attachments exceed the 20 MiB total size limit.")
        normalized_paths.append(norm)
    return normalized_paths


def extract_reply_headers(raw_content: str) -> tuple[str, str]:
    """Return sanitized In-Reply-To and References values from RFC822 message."""
    msg = message_from_string(raw_content)
    msg_id = re.sub(r"[\r\n]+", " ", str(msg.get("Message-ID") or "")).strip()
    refs = re.sub(r"[\r\n]+", " ", str(msg.get("References") or "")).strip()
    if msg_id and msg_id not in refs.split():
        refs = f"{refs} {msg_id}".strip()
    return msg_id, refs


def normalize_recipients(recipients: str | list[str] | None) -> str:
    """Normalize string or list of recipient addresses into comma-separated string."""
    if not recipients:
        return ""
    if isinstance(recipients, str):
        return ", ".join(a.strip() for a in re.split(r"[,;]+", recipients) if a.strip())
    if isinstance(recipients, (list, tuple)):
        addrs: list[str] = []
        for item in recipients:
            if not isinstance(item, str):
                raise ValidationError(f"Invalid recipient item type: {type(item)}")
            addrs.extend(a.strip() for a in re.split(r"[,;]+", item) if a.strip())
        return ", ".join(addrs)
    raise ValidationError(f"Invalid recipients type: {type(recipients)}")

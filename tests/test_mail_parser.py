"""Tests for MIME parsing, attachments, and quote stripping."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from eds_mcp import ValidationError
from eds_mcp.mail_parser import (
    MAX_ATTACHMENT_COUNT,
    clean_html,
    decode_mime_header,
    extract_email_addresses,
    extract_reply_headers,
    extract_text_from_message,
    iter_text_part_lines,
    list_attachments_from_message,
    normalize_attachment_paths,
    normalize_recipients,
    normalize_subject,
    parse_message_envelope,
    save_attachment_from_message,
)
from eds_mcp.mail_quotes import strip_quoted_text


def test_mime_decoding_and_subject_normalization() -> None:
    """RFC 2047 decoding, subject normalization, and header address extraction."""
    assert decode_mime_header("=?utf-8?b?VMOpc3Q=?=") == "Tést"
    assert decode_mime_header("=?utf-8?q?Hello=20World?=") == "Hello World"
    assert decode_mime_header("Plain text\n\tsecond line") == "Plain text second line"
    assert decode_mime_header(None) == ""

    assert normalize_subject("Re: Fwd: FW: AW: WG: VS: SV: antw: doorst: Project") == "Project"
    assert normalize_subject("Re[2]: Update") == "Update"
    assert normalize_subject(None) == ""

    addrs = extract_email_addresses(
        "Alice <Alice@Example.Com>, Bob <bob@example.com>",
        "CHARLIE@TEST.ORG",
        "invalid-address",
        None,
    )
    assert addrs == {"alice@example.com", "bob@example.com", "charlie@test.org"}

    raw = "Message-ID: <msg1@test>\nReferences: <root@test>\n\nBody"
    msg_id, refs = extract_reply_headers(raw)
    assert msg_id == "<msg1@test>"
    assert refs == "<root@test> <msg1@test>"

    assert normalize_recipients("a@b.com; c@d.com, e@f.com") == "a@b.com, c@d.com, e@f.com"
    assert normalize_recipients(["a@b.com", "c@d.com; e@f.com"]) == "a@b.com, c@d.com, e@f.com"
    assert normalize_recipients(None) == ""
    with pytest.raises(ValidationError):
        normalize_recipients(123)  # type: ignore[arg-type]


def test_normalize_attachment_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Validate attachment path bounds and reject non-regular or oversized files."""
    test_file = tmp_path / "doc.txt"
    test_file.write_bytes(b"hello world")
    normalized = normalize_attachment_paths([str(test_file)])
    assert len(normalized) == 1
    assert normalized[0] == str(test_file.resolve())

    with pytest.raises(ValidationError, match="At most 10 attachments"):
        normalize_attachment_paths([str(test_file)] * (MAX_ATTACHMENT_COUNT + 1))

    with pytest.raises(ValidationError, match="not a readable regular file"):
        normalize_attachment_paths([str(tmp_path / "nonexistent.txt")])

    real_stat = os.stat

    class FakeStat:
        st_size = 25 * 1024 * 1024
        st_mode = real_stat(test_file).st_mode

    monkeypatch.setattr(os, "stat", lambda _: FakeStat())
    with pytest.raises(ValidationError, match="exceed the 20 MiB"):
        normalize_attachment_paths([str(test_file)])


def test_strip_quoted_text_multilingual_and_inline() -> None:
    """Strip multilingual quoted text while preserving inline reply answers."""
    en_text = "My reply.\n\nOn Mon, Jan 1, 2026 at 10:00 AM Alice <alice@test.com> wrote:\n> Original text"
    assert strip_quoted_text(en_text) == "My reply."

    nl_text = "Mijn antwoord.\n\nOp ma 1 jan 2026 om 10:00 schreef Alice:\n> Oorspronkelijk bericht"
    assert strip_quoted_text(nl_text) == "Mijn antwoord."

    nl_header = (
        "Reactie.\n\nVan: Alice\nVerzonden: maandag 1 januari\nAan: Bob\nOnderwerp: Test\n\nOud"
    )
    assert strip_quoted_text(nl_header) == "Reactie."

    de_text = "Meine Antwort.\n\nAm Mo., 1. Jan. 2026 um 10:00 schrieb Alice:\n> Altes Zitat"
    assert strip_quoted_text(de_text) == "Meine Antwort."

    de_header = "Gelesen.\n\nVon: Alice\nGesendet: Montag, 1. Januar\nAn: Bob\nBetreff: Test\n\nAlt"
    assert strip_quoted_text(de_header) == "Gelesen."

    no_text = "Mitt svar.\n\nDen ma. 1. jan. 2026 skrev Alice:\n> Gammel melding"
    assert strip_quoted_text(no_text) == "Mitt svar."

    no_header = "Mottatt.\n\nFra: Alice\nSendt: mandag 1. januar\nTil: Bob\nEmne: Test\n\nGammel"
    assert strip_quoted_text(no_header) == "Mottatt."

    divider = "Direct reply.\n\n-----Original Message-----\nFrom: Alice\nTo: Bob\n\nHistory"
    assert strip_quoted_text(divider) == "Direct reply."

    inline = "> question\nInline answer\nOn Jan 1 wrote:\n> old"
    assert strip_quoted_text(inline) == "Inline answer"


def test_envelope_parsing_and_attachments() -> None:
    """Envelope parsing, plain/html conversion, and attachment saving with cleanup."""
    raw = (
        "From: Alice <alice@example.com>\r\n"
        "To: Bob <bob@example.com>\r\n"
        "Cc: Carol <carol@example.com>\r\n"
        "Subject: Project Update\r\n"
        "Date: Mon, 1 Jan 2026 10:00:00 +0000\r\n"
        "Message-ID: <msg-99@example.com>\r\n"
        'Content-Type: multipart/mixed; boundary="BOUNDARY"\r\n\r\n'
        "--BOUNDARY\r\n"
        'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        "Hello Bob, status report attached.\r\n"
        "--BOUNDARY\r\n"
        'Content-Type: text/plain; name="report.txt"\r\n'
        'Content-Disposition: attachment; filename="report.txt"\r\n\r\n'
        "Report Data 2026\r\n"
        "--BOUNDARY--"
    )
    env = parse_message_envelope(raw)
    assert env["from"] == "Alice <alice@example.com>"
    assert env["to"] == "Bob <bob@example.com>"
    assert env["cc"] == "Carol <carol@example.com>"
    assert env["subject"] == "Project Update"
    assert env["message_id"] == "<msg-99@example.com>"
    assert "status report attached." in env["body"]
    assert env["truncated"] is False

    text_view = extract_text_from_message(raw)
    assert "From: Alice <alice@example.com>" in text_view
    assert "Hello Bob" in text_view

    assert clean_html("<p>Paragraph</p><script>bad()</script>") == "Paragraph"

    attachments = list_attachments_from_message(raw)
    assert len(attachments) == 1
    assert attachments[0]["filename"] == "report.txt"

    saved_path = save_attachment_from_message(raw, "report.txt")
    assert saved_path is not None
    assert os.path.isfile(saved_path)
    try:
        with open(saved_path, "rb") as handle:
            assert handle.read() == b"Report Data 2026"
    finally:
        shutil.rmtree(os.path.dirname(saved_path), ignore_errors=True)


def test_save_attachment_cleans_temp_dir_on_write_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created_dirs: list[Path] = []

    def fake_mkdtemp(prefix: str = "") -> str:
        d = tmp_path / f"{prefix}err"
        d.mkdir()
        created_dirs.append(d)
        return str(d)

    def failing_open(*_args: object, **_kwargs: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr("tempfile.mkdtemp", fake_mkdtemp)
    monkeypatch.setattr("builtins.open", failing_open)
    raw = (
        'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        "--B\r\n"
        'Content-Type: text/plain; name="x.txt"\r\n'
        'Content-Disposition: attachment; filename="x.txt"\r\n\r\n'
        "payload\r\n--B--"
    )
    with pytest.raises(OSError, match="disk full"):
        save_attachment_from_message(raw, "x.txt")
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


def test_multipart_report_bounce_diagnostics_and_attachments() -> None:
    """Diagnostic bounce reports expose status, headers, and synthetic attachments."""
    raw = (
        "From: Mail Delivery System <mailer-daemon@example.com>\r\n"
        "To: sender@example.com\r\n"
        "Subject: Mail Delivery Failed\r\n"
        "Date: Tue, 1 Dec 2026 10:00:00 +0000\r\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="REP"\r\n\r\n'
        "--REP\r\n"
        'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        "Your message could not be delivered.\r\n"
        "--REP\r\n"
        "Content-Type: message/delivery-status\r\n\r\n"
        "Reporting-MTA: dns; mail.example.com\r\n\r\n"
        "Action: failed\r\n"
        "Status: 5.0.0\r\n"
        "Diagnostic-Code: smtp; 550 User unknown\r\n"
        "--REP\r\n"
        'Content-Type: text/rfc822-headers; charset="utf-8"\r\n\r\n'
        "From: sender@example.com\r\n"
        "To: recipient@example.com\r\n"
        "Subject: Important Meeting\r\n"
        "--REP--"
    )
    env = parse_message_envelope(raw)
    assert "Your message could not be delivered." in env["body"]
    assert "[Delivery Status]" in env["body"]
    assert "Action: failed" in env["body"]
    assert "Diagnostic-Code: smtp; 550 User unknown" in env["body"]
    assert "[Original Headers]" in env["body"]
    assert "Subject: Important Meeting" in env["body"]

    attachments = list_attachments_from_message(raw)
    filenames = {att["filename"]: att["mime_type"] for att in attachments}
    assert filenames == {
        "delivery-status.txt": "message/delivery-status",
        "original-headers.txt": "text/rfc822-headers",
    }

    ds_path = save_attachment_from_message(raw, "delivery-status.txt")
    assert ds_path is not None
    try:
        with open(ds_path, "rb") as handle:
            saved_bytes = handle.read()
            assert b"Reporting-MTA: dns; mail.example.com" in saved_bytes
            assert b"Diagnostic-Code: smtp; 550 User unknown" in saved_bytes
            assert b"Content-Type" not in saved_bytes
    finally:
        shutil.rmtree(os.path.dirname(ds_path), ignore_errors=True)

    hdr_path = save_attachment_from_message(raw, "original-headers.txt")
    assert hdr_path is not None
    try:
        with open(hdr_path, "rb") as handle:
            saved_bytes = handle.read()
            assert b"Subject: Important Meeting" in saved_bytes
            assert b"Content-Type" not in saved_bytes
    finally:
        shutil.rmtree(os.path.dirname(hdr_path), ignore_errors=True)


NESTED_MIME_MESSAGE = """From: alice@example.com
Subject: Nested
Content-Type: multipart/mixed;
 boundary="outer"

--outer
Content-Type: multipart/alternative; boundary=inner

--inner
Content-Type: text/plain; charset=utf-8

Plain needle
--SIG
signature
--inner
Content-Type: text/html

<p>Html needle</p>
--inner--
--outer
Content-Type: application/pdf; name="a.pdf"
Content-Transfer-Encoding: base64

UERGLXBheWxvYWQ=
--outer
Content-Type: message/rfc822

From: bob@example.com
Content-Type: multipart/mixed; boundary=embedded

--embedded

Forwarded text
--embedded
Content-Type: image/png

SU1BR0U=
--embedded--
--outer
Content-Type: text/plain

Trailing text
--outer--
""".replace("--SIG\n", "--\x20\n")


def test_iter_text_part_lines_drops_only_non_text_payloads() -> None:
    slim = "".join(iter_text_part_lines(NESTED_MIME_MESSAGE.splitlines(keepends=True)))

    assert "UERGLXBheWxvYWQ=" not in slim
    assert "SU1BR0U=" not in slim
    for kept in ("Plain needle", "signature", "Html needle", "Forwarded text", "Trailing text"):
        assert kept in slim
    assert list_attachments_from_message(slim) == list_attachments_from_message(NESTED_MIME_MESSAGE)


@pytest.mark.parametrize(
    "raw",
    [
        "From: a@example.com\n\nNo content type",
        "Content-Type: garbage\n\nInvalid content type",
        "Content-Type: multipart/mixed\n\n--x\n\nMissing boundary parameter\n--x--\n",
        "Subject: boundary=x\nContent-Type: text/plain\n\n--x\nBoundary-like body",
        "Subject: headers only",
    ],
)
def test_iter_text_part_lines_keeps_text_and_malformed_messages(raw: str) -> None:
    assert "".join(iter_text_part_lines(raw.splitlines(keepends=True))) == raw

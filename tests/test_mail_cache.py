"""Tests for Evolution mail cache lookup."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from eds_mcp import ValidationError
from eds_mcp.mail_cache import get_cached_message_path, read_cached_message
from eds_mcp.mail_db import resolve_folder_name, validate_safe_identifier


def test_ews_sha256_uid_lookup(mock_evo_roots: Path) -> None:
    """EWS 160+ char base64 UID with /, +, = resolved via SHA-256 in cur/ and new/."""
    account_uid = "ews_account"
    ews_uid = "AAMkAGUy" + "a" * 150 + "/+="
    uid_hash = hashlib.sha256(ews_uid.encode("utf-8")).hexdigest()
    bucket = uid_hash[:2]

    folder_dir = mock_evo_roots / account_uid / "folders" / "Inbox"
    cur_bucket_dir = folder_dir / "cur" / bucket
    cur_bucket_dir.mkdir(parents=True, exist_ok=True)
    cur_file = cur_bucket_dir / uid_hash
    cur_file.write_text("From: alice@test.com\n\nCur payload", encoding="utf-8")

    resolved_cur = get_cached_message_path(account_uid, ews_uid, "Inbox")
    assert resolved_cur == str(cur_file)
    assert (
        read_cached_message(account_uid, ews_uid, "Inbox") == "From: alice@test.com\n\nCur payload"
    )

    cur_file.unlink()
    new_bucket_dir = folder_dir / "new" / bucket
    new_bucket_dir.mkdir(parents=True, exist_ok=True)
    new_file = new_bucket_dir / uid_hash
    new_file.write_text("From: bob@test.com\n\nNew payload", encoding="utf-8")

    resolved_new = get_cached_message_path(account_uid, ews_uid, "Inbox")
    assert resolved_new == str(new_file)
    assert read_cached_message(account_uid, ews_uid, "Inbox") == "From: bob@test.com\n\nNew payload"


def test_numeric_imap_uid_lookup(mock_evo_roots: Path) -> None:
    """Standard numeric IMAP UID lookup in cur/{uid} and cur/{sub}/{uid}."""
    account_uid = "imap_account"
    folder_dir = mock_evo_roots / account_uid / "folders" / "Inbox"

    cur_direct = folder_dir / "cur" / "12345"
    cur_direct.parent.mkdir(parents=True, exist_ok=True)
    cur_direct.write_text("Direct IMAP", encoding="utf-8")
    assert get_cached_message_path(account_uid, "12345", "Inbox") == str(cur_direct)

    cur_sub = folder_dir / "cur" / "sub" / "12346"
    cur_sub.parent.mkdir(parents=True, exist_ok=True)
    cur_sub.write_text("Subdir IMAP", encoding="utf-8")
    assert get_cached_message_path(account_uid, "12346", "Inbox") == str(cur_sub)


def test_nested_folder_and_case_insensitive_resolution(mock_evo_roots: Path) -> None:
    """Nested Inbox/subfolders/Projects lookup and case-insensitive resolution."""
    account_uid = "nested_account"
    acc_dir = mock_evo_roots / account_uid
    proj_dir = acc_dir / "folders" / "Inbox" / "subfolders" / "Projects"
    cur_dir = proj_dir / "cur"
    cur_dir.mkdir(parents=True, exist_ok=True)
    msg_file = cur_dir / "42"
    msg_file.write_text("Project note", encoding="utf-8")

    path = get_cached_message_path(account_uid, "42", "Inbox/Projects")
    assert path == str(msg_file)

    db_path = acc_dir / "folders.db"
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE folders (folder_name TEXT)")
    cur.execute("INSERT INTO folders VALUES ('Inbox')")
    cur.execute("INSERT INTO folders VALUES ('Archive')")
    conn.commit()
    conn.close()

    assert resolve_folder_name(account_uid, "INBOX") == "Inbox"
    assert resolve_folder_name(account_uid, "archive") == "Archive"
    assert resolve_folder_name(account_uid, "inbox/projects") == "Inbox/Projects"


def test_path_traversal_and_nul_rejection() -> None:
    """Reject path traversal and NUL bytes with ValidationError."""
    with pytest.raises(ValidationError):
        validate_safe_identifier("..", "folder_name")
    with pytest.raises(ValidationError):
        validate_safe_identifier("Inbox/../Secret", "folder_name")
    with pytest.raises(ValidationError):
        validate_safe_identifier("Inbox\x00Bad", "folder_name")
    with pytest.raises(ValidationError):
        get_cached_message_path("acc", "uid", "../traversal")
    with pytest.raises(ValidationError):
        get_cached_message_path("acc", "uid", "folder\x00bad")
    with pytest.raises(ValidationError):
        get_cached_message_path("../acc", "uid", "Inbox")
    with pytest.raises(ValidationError):
        get_cached_message_path("acc/sub", "uid", "Inbox")
    assert get_cached_message_path("acc", "uid\x00bad", "Inbox") is None
    assert get_cached_message_path("acc", "", "Inbox") is None

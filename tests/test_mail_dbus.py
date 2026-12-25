from __future__ import annotations

import json
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest

from eds_mcp import BridgeCallError, BridgeUnavailableError, DatabaseError
from eds_mcp.env import release_free_memory
from eds_mcp.mail import (
    BRIDGE_CALL_TIMEOUT_MS,
    BRIDGE_READ_FALLBACK_ENV,
    call_bridge_method,
    get_email_body_logic,
    get_emails_logic,
    list_attachments_logic,
    save_attachment_logic,
    search_emails_logic,
)
from eds_mcp.mail_bridge import (
    bridge_read_fallback_enabled,
    is_bridge_reachable,
)


@pytest.fixture(autouse=True)
def _isolate_mail_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(
        "eds_mcp.mail_db.get_mail_roots",
        lambda uid: [str(tmp_path / "evo_mail" / uid)],
    )


SAMPLE_RFC822_ATTACHMENT = """From: me@example.com
Subject: Attachment
Content-Type: multipart/mixed; boundary="boundary"

--boundary
Content-Type: text/plain

hello
--boundary
Content-Type: text/plain
Content-Disposition: attachment; filename="notes.txt"

attachment content
--boundary--
"""


def _create_mock_proxy(name_owner: str | None = ":1.42") -> MagicMock:
    proxy = MagicMock()
    proxy.get_name_owner.return_value = name_owner
    return proxy


def test_bridge_fallback_auto_enabled_when_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BRIDGE_READ_FALLBACK_ENV, raising=False)
    proxy = _create_mock_proxy(":1.100")
    assert is_bridge_reachable(proxy_getter=lambda: proxy) is True
    assert bridge_read_fallback_enabled(proxy_getter=lambda: proxy) is True


def test_bridge_fallback_disabled_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BRIDGE_READ_FALLBACK_ENV, raising=False)
    proxy = _create_mock_proxy(None)
    assert is_bridge_reachable(proxy_getter=lambda: proxy) is False
    assert bridge_read_fallback_enabled(proxy_getter=lambda: proxy) is False


def test_bridge_fallback_disabled_when_proxy_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BRIDGE_READ_FALLBACK_ENV, raising=False)

    def _failing_getter() -> Any:
        raise BridgeUnavailableError("D-Bus down")

    assert is_bridge_reachable(proxy_getter=_failing_getter) is False
    assert bridge_read_fallback_enabled(proxy_getter=_failing_getter) is False


def test_bridge_fallback_explicit_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BRIDGE_READ_FALLBACK_ENV, "0")
    proxy = _create_mock_proxy(":1.100")
    assert is_bridge_reachable(proxy_getter=lambda: proxy) is True
    assert bridge_read_fallback_enabled(proxy_getter=lambda: proxy) is False


def test_bridge_fallback_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BRIDGE_READ_FALLBACK_ENV, "1")
    proxy = _create_mock_proxy(None)
    assert bridge_read_fallback_enabled(proxy_getter=lambda: proxy) is True


@pytest.mark.asyncio
async def test_get_email_body_cache_miss_without_fallback(
    mocker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BRIDGE_READ_FALLBACK_ENV, raising=False)
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=None)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=False)
    bridge_call = mocker.patch("eds_mcp.mail.call_bridge_method")

    raw_result = await get_email_body_logic("test_account", "test_msg", "Inbox")
    payload = json.loads(raw_result)

    assert payload["error"]["code"] == "CACHE_MISS"
    bridge_call.assert_not_called()


@pytest.mark.asyncio
async def test_get_email_body_dbus_fallback_when_enabled(
    mocker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BRIDGE_READ_FALLBACK_ENV, "1")
    raw_msg = "From: me@example.com\nSubject: Test\n\ndbus fetched content"
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=None)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=True)
    bridge_call = mocker.patch("eds_mcp.mail.call_bridge_method", return_value=(True, raw_msg))

    raw_result = await get_email_body_logic("test_account", "test_msg", "Inbox")
    payload = json.loads(raw_result)

    assert payload["source"] == "bridge"
    assert payload["from"] == "me@example.com"
    assert payload["body"] == "dbus fetched content"
    assert payload["truncated"] is False
    bridge_call.assert_called_once_with(
        "GetMessage", "(sss)", ("test_account", "test_msg", "Inbox")
    )


@pytest.mark.asyncio
async def test_get_email_body_dbus_fallback_truncation(
    mocker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BRIDGE_READ_FALLBACK_ENV, "1")
    long_body = "x" * 200
    raw_msg = f"From: me@example.com\nSubject: Test\n\n{long_body}"
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=None)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=True)
    mocker.patch("eds_mcp.mail.call_bridge_method", return_value=(True, raw_msg))

    raw_result = await get_email_body_logic("test_account", "test_msg", "Inbox", max_chars=100)
    payload = json.loads(raw_result)

    assert payload["source"] == "bridge"
    assert payload["truncated"] is True
    assert len(payload["body"]) <= 100


@pytest.mark.asyncio
async def test_list_attachments_cache_and_bridge(
    mocker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Source: cache
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=SAMPLE_RFC822_ATTACHMENT)
    bridge_call = mocker.patch("eds_mcp.mail.call_bridge_method")

    cache_res = json.loads(await list_attachments_logic("acc1", "msg1", "Inbox"))
    assert cache_res["meta"]["source"] == "cache"
    assert cache_res["items"][0]["filename"] == "notes.txt"
    bridge_call.assert_not_called()

    # 2. Source: bridge
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=None)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=True)
    bridge_payload = json.dumps([{"filename": "remote.pdf", "mime_type": "application/pdf"}])
    bridge_call.return_value = (True, bridge_payload)

    bridge_res = json.loads(await list_attachments_logic("acc1", "msg2", "Inbox"))
    assert bridge_res["meta"]["source"] == "bridge"
    assert bridge_res["items"][0]["filename"] == "remote.pdf"
    bridge_call.assert_called_once_with("ListAttachments", "(sss)", ("acc1", "msg2", "Inbox"))


@pytest.mark.asyncio
async def test_save_attachment_cache_and_bridge(
    mocker: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # 1. Source: cache
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=SAMPLE_RFC822_ATTACHMENT)
    bridge_call = mocker.patch("eds_mcp.mail.call_bridge_method")

    # save_attachment_logic(account_uid, message_uid, folder_name, attachment_name)
    cache_res = json.loads(await save_attachment_logic("acc1", "msg1", "Inbox", "notes.txt"))
    assert cache_res["source"] == "cache"
    assert cache_res["filename"] == "notes.txt"
    with open(cache_res["path"], "rb") as f:
        assert f.read() == b"attachment content"
    bridge_call.assert_not_called()

    # 2. Source: bridge
    mocker.patch("eds_mcp.mail.read_cached_message", return_value=None)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=True)
    bridge_call.return_value = (True, "Saved successfully")

    bridge_res = json.loads(await save_attachment_logic("acc1", "msg2", "Inbox", "report.pdf"))
    assert bridge_res["source"] == "bridge"
    assert bridge_res["filename"] == "report.pdf"
    assert "report.pdf" in bridge_res["path"]
    bridge_call.assert_called_once()
    call_args = bridge_call.call_args[0]
    assert call_args[0] == "SaveAttachment"
    assert call_args[2][:4] == ("acc1", "msg2", "Inbox", "report.pdf")


@pytest.fixture
def fake_mail_db(tmp_path: Any) -> str:
    db_file = tmp_path / "folders.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE folders (folder_name TEXT PRIMARY KEY, unread_count INTEGER, visible_count INTEGER)"
    )
    cur.execute("INSERT INTO folders VALUES ('Inbox', 2, 5)")
    cur.execute(
        """CREATE TABLE "Inbox" (
            uid TEXT PRIMARY KEY,
            subject TEXT,
            mail_from TEXT,
            mail_to TEXT,
            mail_cc TEXT,
            dsent INTEGER,
            dreceived INTEGER,
            preview TEXT,
            read INTEGER,
            attachment INTEGER,
            deleted INTEGER
        )"""
    )
    emails = [
        (
            "u1",
            "Sveiki Ádám",
            "Kárpáti János <karpati@example.com>",
            "Akvilė Narkevičiūtė <akvile@example.com>",
            "cc@example.com",
            1700000000,
            1700000000,
            "Gera diena Ádám",
            0,
            0,
            0,
        ),
        (
            "u2",
            "Re: Project Roadmap",
            "boss@example.com",
            "team@example.com",
            None,
            1700100000,
            1700100000,
            "Updated timeline",
            1,
            0,
            0,
        ),
        (
            "u3",
            "Project Roadmap",
            "boss@example.com",
            "team@example.com",
            None,
            1700050000,
            1700050000,
            "Initial timeline",
            1,
            0,
            0,
        ),
        (
            "u4",
            "Secret discussion",
            "alice@example.com",
            "bob@example.com",
            None,
            1700200000,
            1700200000,
            "Nothing here",
            0,
            0,
            0,
        ),
    ]
    cur.executemany('INSERT INTO "Inbox" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', emails)
    conn.commit()
    conn.close()
    return str(db_file)


@pytest.mark.asyncio
async def test_search_emails_unicode_case_insensitive(mocker: Any, fake_mail_db: str) -> None:
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=fake_mail_db)

    # Search for "ádám" -> matches "Ádám" in subject and preview of u1
    res1 = json.loads(await search_emails_logic("acc1", query="ádám"))
    assert len(res1["items"]) == 1
    assert res1["items"][0]["uid"] == "u1"

    # Search for "kárpáti" -> matches "Kárpáti" in mail_from of u1
    res2 = json.loads(await search_emails_logic("acc1", query="kárpáti"))
    assert len(res2["items"]) == 1
    assert res2["items"][0]["uid"] == "u1"

    # Search for "akvilė" -> matches "Akvilė" in mail_to of u1
    res3 = json.loads(await search_emails_logic("acc1", query="akvilė"))
    assert len(res3["items"]) == 1
    assert res3["items"][0]["uid"] == "u1"


@pytest.mark.asyncio
async def test_search_emails_optional_filters(mocker: Any, fake_mail_db: str) -> None:
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=fake_mail_db)

    # from_query & to_query
    from_res = json.loads(await search_emails_logic("acc1", from_query="karpati"))
    assert len(from_res["items"]) == 1
    assert from_res["items"][0]["uid"] == "u1"

    to_res = json.loads(await search_emails_logic("acc1", to_query="akvile"))
    assert len(to_res["items"]) == 1
    assert to_res["items"][0]["uid"] == "u1"

    # date filters since / until (1700000000 is 2023-11-14)
    date_res = json.loads(
        await search_emails_logic(
            "acc1",
            from_query="boss",
            since="2023-11-14",
            until="2023-11-16",
        )
    )
    assert len(date_res["items"]) == 2

    # unread_only=True
    unread_res = json.loads(await search_emails_logic("acc1", unread_only=True))
    assert {item["uid"] for item in unread_res["items"]} == {"u1", "u4"}

    # dedupe_threads=True collapses "Re: Project Roadmap" and "Project Roadmap"
    dedup_res = json.loads(await search_emails_logic("acc1", query="Roadmap", dedupe_threads=True))
    assert len(dedup_res["items"]) == 1
    assert dedup_res["items"][0]["thread_count"] == 2

    # search_body=True with bounded max_scanned and cache misses
    # u4 has subject "Secret discussion" without needle in headers
    def fake_scan(acc: str, messages: list[tuple[str, str]], query: str) -> list[bool | None]:
        return [True if uid == "u4" else None for uid, _ in messages]  # cache miss for others

    mocker.patch("eds_mcp.mail.scan_cached_bodies", side_effect=fake_scan)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=False)
    body_res = json.loads(
        await search_emails_logic(
            "acc1",
            query="confidential",
            search_body=True,
            max_scanned=5,
        )
    )
    assert len(body_res["items"]) == 1
    assert body_res["items"][0]["uid"] == "u4"
    assert body_res["meta"]["scanned_count"] > 0
    assert body_res["meta"]["cache_misses"] > 0
    assert body_res["meta"]["server_search"] == "unavailable"


async def _search_with_server(
    mocker: Any, db_path: str, reply: Any, query: str = "needle", **kwargs: Any
) -> tuple[dict[str, Any], MagicMock, MagicMock]:
    """Run a body search with a mocked bridge and an all-miss local scan."""
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=db_path)
    mocker.patch("eds_mcp.mail.bridge_read_fallback_enabled", return_value=True)
    bridge = mocker.patch("eds_mcp.mail.call_bridge_method", side_effect=[reply])
    scan = mocker.patch(
        "eds_mcp.mail.scan_cached_bodies", side_effect=lambda acc, msgs, q: [None] * len(msgs)
    )
    raw = await search_emails_logic("acc1", query=query, search_body=True, **kwargs)
    return json.loads(raw), bridge, scan


@pytest.mark.asyncio
async def test_body_search_merges_server_hits(mocker: Any, fake_mail_db: str) -> None:
    res, bridge, scan = await _search_with_server(
        mocker, fake_mail_db, (True, '["u1","u4","not-indexed"]')
    )

    assert {item["uid"] for item in res["items"]} == {"u1", "u4"}
    assert res["meta"]["server_search"] == "ok"
    bridge.assert_called_once_with("SearchBody", "(sss)", ("acc1", "Inbox", "needle"))
    scanned = {uid for uid, _ in scan.call_args[0][1]}
    assert scanned and not scanned & {"u1", "u4"}


@pytest.mark.asyncio
async def test_body_search_server_hits_beyond_scan_window(mocker: Any, fake_mail_db: str) -> None:
    with sqlite3.connect(fake_mail_db) as conn:
        oldest = conn.execute(
            'SELECT uid FROM "Inbox" WHERE COALESCE(deleted, 0) = 0 ORDER BY dreceived LIMIT 1'
        ).fetchone()[0]

    res, _, scan = await _search_with_server(
        mocker, fake_mail_db, (True, json.dumps([oldest])), folder_name="Inbox", max_scanned=1
    )
    assert [item["uid"] for item in res["items"]] == [oldest]
    assert len(scan.call_args[0][1]) == 1


def _add_archive_folder(db_path: str) -> None:
    """Add a copy of the Inbox as 'Archive', listed before the Inbox."""
    with sqlite3.connect(db_path) as conn:
        conn.execute('CREATE TABLE "Archive" AS SELECT * FROM "Inbox"')
        conn.execute("DELETE FROM folders")
        conn.executemany("INSERT INTO folders VALUES (?, 0, 0)", [("Archive",), ("Inbox",)])


@pytest.mark.asyncio
async def test_body_search_spends_scan_budget_on_inbox_first(
    mocker: Any, fake_mail_db: str
) -> None:
    _add_archive_folder(fake_mail_db)

    res, _, scan = await _search_with_server(mocker, fake_mail_db, (True, '["u4"]'), max_scanned=1)
    assert [(item["uid"], item["folder"]) for item in res["items"]] == [("u4", "Inbox")]
    assert [folder for _, folder in scan.call_args[0][1]] == ["Inbox"]


@pytest.mark.asyncio
async def test_body_search_keeps_header_matches_beyond_scan_budget(
    mocker: Any, fake_mail_db: str
) -> None:
    _add_archive_folder(fake_mail_db)

    res, _, scan = await _search_with_server(
        mocker, fake_mail_db, (True, '["u3"]'), query="initial timeline", max_scanned=1
    )
    found = [(item["uid"], item["folder"]) for item in res["items"]]
    assert sorted(found) == [("u3", "Archive"), ("u3", "Inbox")]
    assert res["meta"]["scanned_count"] == len(scan.call_args[0][1]) == 1


@pytest.mark.asyncio
async def test_search_releases_free_memory(mocker: Any, fake_mail_db: str) -> None:
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=fake_mail_db)
    release = mocker.patch("eds_mcp.mail.release_free_memory")

    await search_emails_logic("acc1", query="Roadmap")
    release.assert_called_once_with()


def test_release_free_memory_without_malloc_trim(mocker: Any) -> None:
    mocker.patch("eds_mcp.env.ctypes.CDLL", return_value=object())
    release_free_memory()


@pytest.mark.asyncio
async def test_body_search_server_hits_respect_filters(mocker: Any, fake_mail_db: str) -> None:
    res, _, _ = await _search_with_server(
        mocker, fake_mail_db, (True, '["u1","u2","u3","u4"]'), unread_only=True, max_scanned=1
    )
    assert {item["uid"] for item in res["items"]} == {"u1", "u4"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ((False, "Not supported: no remote search"), "unsupported"),
        ((False, "Search timed out: cancelled"), "failed"),
        (BridgeCallError("Unknown method: SearchBody"), "failed"),
        (BridgeUnavailableError("gone"), "failed"),
    ],
)
async def test_body_search_falls_back_to_local_scan(
    mocker: Any, fake_mail_db: str, reply: Any, status: str
) -> None:
    res, _, scan = await _search_with_server(mocker, fake_mail_db, reply)

    assert res["items"] == []
    assert res["meta"]["server_search"] == status
    scan.assert_called_once()


def test_call_bridge_method_uses_timeout(mocker: Any) -> None:
    proxy = mocker.patch("eds_mcp.mail_bridge.get_dbus_proxy").return_value
    result = mocker.MagicMock()
    result.unpack.return_value = (True, "ok")
    proxy.call_sync.return_value = result

    assert call_bridge_method("MoveMessage", "(ssss)", ("a", "b", "c", "d")) == (True, "ok")

    args = proxy.call_sync.call_args[0]
    assert args[3] == BRIDGE_CALL_TIMEOUT_MS


@pytest.fixture
def modern_mail_db(tmp_path: Any) -> str:
    """folders.db using modern Evolution schema with messages_<folder_id> tables."""
    db_file = tmp_path / "modern_folders.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE folders (
            folder_name TEXT,
            version REAL,
            flags INTEGER,
            nextuid INTEGER,
            time INTEGER,
            saved_count INTEGER,
            unread_count INTEGER,
            deleted_count INTEGER,
            junk_count INTEGER,
            visible_count INTEGER,
            jnd_count INTEGER,
            bdata TEXT,
            folder_id INTEGER PRIMARY KEY
        )"""
    )
    cur.execute("INSERT INTO folders VALUES ('INBOX', 14.0, 0, 0, 0, 2, 1, 0, 0, 2, 0, '', 3)")
    cur.execute("INSERT INTO folders VALUES ('Archief', 14.0, 0, 0, 0, 1, 0, 0, 0, 1, 0, '', 1)")
    cur.execute(
        """CREATE TABLE messages_3 (
            uid TEXT PRIMARY KEY,
            flags INTEGER,
            msg_type INTEGER,
            dirty INTEGER,
            size INTEGER,
            dsent INTEGER,
            dreceived INTEGER,
            subject TEXT,
            mail_from TEXT,
            mail_to TEXT,
            mail_cc TEXT,
            mlist TEXT,
            part TEXT,
            labels TEXT,
            usertags TEXT,
            cinfo TEXT,
            bdata TEXT,
            userheaders TEXT,
            preview TEXT,
            deleted INTEGER
        )"""
    )
    cur.execute(
        """INSERT INTO messages_3 VALUES (
            '101', 0, 0, 0, 1200, 1700000000, 1700000000,
            'Modern Schema Test', 'sender@example.com', 'me@example.com',
            NULL, NULL, '', '', '', NULL, '', '', 'Preview text modern', 0
        )"""
    )
    conn.commit()
    conn.close()
    return str(db_file)


@pytest.mark.asyncio
async def test_get_and_search_emails_modern_messages_folder_id_schema(
    mocker: Any, modern_mail_db: str
) -> None:
    """Modern schema (messages_<folder_id>) works seamlessly in get_emails and search_emails."""
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=modern_mail_db)

    # get_emails on INBOX -> resolves to messages_3
    get_res = json.loads(await get_emails_logic("acc1", "INBOX"))
    assert len(get_res["items"]) == 1
    assert get_res["items"][0]["uid"] == "101"
    assert get_res["items"][0]["subject"] == "Modern Schema Test"

    # search_emails on INBOX -> resolves to messages_3
    search_res = json.loads(await search_emails_logic("acc1", query="Modern", folder_name="INBOX"))
    assert len(search_res["items"]) == 1
    assert search_res["items"][0]["uid"] == "101"

    # search_emails across all folders -> finds message in INBOX
    search_all = json.loads(await search_emails_logic("acc1", query="Modern"))
    assert len(search_all["items"]) == 1
    assert search_all["items"][0]["uid"] == "101"


@pytest.mark.asyncio
async def test_search_emails_fails_loudly_on_database_error(mocker: Any, fake_mail_db: str) -> None:
    """search_emails raises DatabaseError on genuine SQLite corruption/errors."""
    mocker.patch("eds_mcp.mail.get_mail_db_path", return_value=fake_mail_db)
    mocker.patch(
        "eds_mcp.mail_db.execute_folder_search",
        side_effect=DatabaseError("SQLite disk I/O error"),
    )
    res = json.loads(await search_emails_logic("acc1", query="anything"))
    assert "error" in res
    assert res["error"]["code"] == "DATABASE_ERROR"
    assert "SQLite disk I/O error" in res["error"]["message"]

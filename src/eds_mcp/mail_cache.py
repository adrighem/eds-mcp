"""Evolution CamelDataCache path lookup and cached message reads."""

from __future__ import annotations

import glob
import hashlib
import logging
import os

from .mail_db import get_mail_roots, validate_safe_identifier

logger = logging.getLogger(__name__)


def _candidate_folder_dirs(base_folders_dir: str, folder_name: str) -> list[str]:
    """Return candidate on-disk directories for an Evolution mail folder."""
    parts = [p for p in folder_name.split("/") if p]
    if not parts:
        return []
    candidates = [os.path.join(base_folders_dir, *parts)]
    if len(parts) > 1:
        sub_parts = [parts[0]]
        for seg in parts[1:]:
            sub_parts.extend(["subfolders", seg])
        candidates.append(os.path.join(base_folders_dir, *sub_parts))

    resolved = [cand for cand in candidates if os.path.isdir(cand)]
    if resolved or not os.path.isdir(base_folders_dir):
        return resolved

    for use_subfolders in (False, True):
        cur = base_folders_dir
        ok = True
        for idx, seg in enumerate(parts):
            if idx > 0 and use_subfolders:
                cur = os.path.join(cur, "subfolders")
            try:
                entries = os.listdir(cur)
            except OSError:
                ok = False
                break
            match = next((e for e in entries if e.casefold() == seg.casefold()), None)
            if not match or not os.path.isdir(os.path.join(cur, match)):
                ok = False
                break
            cur = os.path.join(cur, match)
        if ok and cur not in resolved:
            resolved.append(cur)
    return resolved


def get_cached_message_path(
    account_uid: str,
    message_uid: str,
    folder_name: str = "Inbox",
) -> str | None:
    """Return cached RFC822 message path supporting SHA-256 EWS and raw IMAP UIDs."""
    if not message_uid or "\x00" in message_uid:
        return None
    effective_folder = (folder_name or "Inbox").strip() or "Inbox"
    validate_safe_identifier(effective_folder, "folder_name")

    uid_sha256 = hashlib.sha256(message_uid.encode("utf-8")).hexdigest()
    hash_bucket = uid_sha256[:2]
    is_safe_raw = (
        "/" not in message_uid and "\\" not in message_uid and message_uid not in {".", ".."}
    )

    for root in get_mail_roots(account_uid):
        folders_dir = os.path.join(root, "folders")
        for folder_dir in _candidate_folder_dirs(folders_dir, effective_folder):
            for state_dir in ("cur", "new"):
                hashed_path = os.path.join(folder_dir, state_dir, hash_bucket, uid_sha256)
                if os.path.isfile(hashed_path):
                    return hashed_path

            for state_dir in ("cur", "new"):
                state_path = os.path.join(folder_dir, state_dir)
                if not os.path.isdir(state_path):
                    continue
                if is_safe_raw:
                    direct_raw = os.path.join(state_path, message_uid)
                    if os.path.isfile(direct_raw):
                        return direct_raw
                    raw_matches = glob.glob(os.path.join(state_path, "*", glob.escape(message_uid)))
                    if raw_matches:
                        return raw_matches[0]
                hash_matches = glob.glob(os.path.join(state_path, "*", uid_sha256))
                if hash_matches:
                    return hash_matches[0]
    return None


def read_cached_message(
    account_uid: str,
    message_uid: str,
    folder_name: str = "Inbox",
) -> str | None:
    """Read locally cached RFC822 message if Evolution cached it on disk."""
    message_path = get_cached_message_path(account_uid, message_uid, folder_name)
    if not message_path:
        return None
    try:
        with open(message_path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError as exc:
        logger.warning("Failed to read cached message at %s: %s", message_path, exc)
        return None

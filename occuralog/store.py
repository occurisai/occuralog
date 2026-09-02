"""
occuralog.store
---------------
Session storage for ingested WhatsApp exports.

A session is one uploaded export. Ingesting it parses the file once and writes
three things to disk under the session's directory:

    export.txt   the original upload, kept verbatim
    events.json  parser output
    meta.json    session metadata and parser stats

The source export is kept because citations point at verbatim messages. If the
raw text is discarded there is no longer anything to check an answer against.

Storage is the filesystem rather than a database because there is nothing here
a database would do better yet, and a directory of JSON is inspectable by hand.
Set OCCURALOG_DATA_DIR to relocate it; the default is ./data/sessions.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from occuralog.parser import WhatsAppParser

SESSION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class SessionNotFound(LookupError):
    """No session with that id."""


class EmptyExport(ValueError):
    """The uploaded file contained no messages the parser recognised."""


def data_dir() -> Path:
    """Read at call time so tests and deployments can point it elsewhere."""
    return Path(os.getenv("OCCURALOG_DATA_DIR", "./data/sessions"))


def _session_dir(session_id: str) -> Path:
    """
    Resolve a session directory, rejecting anything that is not a plain uuid
    hex. The id arrives from the URL and is used to build a path, so it is
    validated rather than trusted — otherwise '../..' walks out of the store.
    """
    if not SESSION_ID_PATTERN.match(session_id or ""):
        raise SessionNotFound(f"Not a valid session id: {session_id!r}")
    return data_dir() / session_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_session(filename: str, raw_bytes: bytes) -> dict:
    """
    Ingest one WhatsApp export and return the session metadata.

    Raises EmptyExport when the file parses to zero messages — that is a failed
    upload, not a session with nothing in it, and the caller is told so rather
    than being handed an empty session that looks successful.
    """
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EmptyExport(
            "The file is not UTF-8 text. Export the chat from WhatsApp as a .txt file."
        ) from exc

    session_id = uuid.uuid4().hex
    directory = _session_dir(session_id)
    directory.mkdir(parents=True, exist_ok=True)

    try:
        export_path = directory / "export.txt"
        # Write the original bytes, not the decoded text. write_text() applies
        # newline translation, which on Windows turns each CRLF in the upload
        # into CRCRLF — the stored "verbatim" export would not match what was
        # uploaded, and citations are checked against this file.
        export_path.write_bytes(raw_bytes)

        parser = WhatsAppParser(str(export_path))
        events = parser.parse()

        if not events:
            raise EmptyExport(
                "No WhatsApp messages were recognised in this file. Expected lines "
                "like '[1/8/2024, 9:02 AM] Name: message'. "
                f"Read {len(text.splitlines())} lines and matched none."
            )

        meta = {
            "session_id": session_id,
            "original_filename": filename or "export.txt",
            "created_at": _now(),
            "event_count": len(events),
            "stats": parser.stats,
        }
        (directory / "events.json").write_text(
            json.dumps(events, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (directory / "meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return meta
    except Exception:
        # Never leave a half-written session behind for a later read to trip on.
        shutil.rmtree(directory, ignore_errors=True)
        raise


def get_meta(session_id: str) -> dict:
    path = _session_dir(session_id) / "meta.json"
    if not path.exists():
        raise SessionNotFound(f"No session {session_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_events(session_id: str) -> list[dict]:
    path = _session_dir(session_id) / "events.json"
    if not path.exists():
        raise SessionNotFound(f"No session {session_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_events(session_id: str, events: list[dict]) -> None:
    """Overwrite a session's events, e.g. after attribution resolution."""
    directory = _session_dir(session_id)
    if not (directory / "events.json").exists():
        raise SessionNotFound(f"No session {session_id}")
    (directory / "events.json").write_text(
        json.dumps(events, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def update_meta(session_id: str, **fields) -> dict:
    """Merge fields into a session's metadata."""
    meta = get_meta(session_id)
    meta.update(fields)
    (_session_dir(session_id) / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return meta


def list_sessions() -> list[dict]:
    """All sessions, newest first."""
    root = data_dir()
    if not root.exists():
        return []

    sessions = []
    for directory in root.iterdir():
        if not directory.is_dir() or not SESSION_ID_PATTERN.match(directory.name):
            continue
        meta_path = directory / "meta.json"
        if meta_path.exists():
            sessions.append(json.loads(meta_path.read_text(encoding="utf-8")))

    sessions.sort(key=lambda s: s.get("created_at") or "", reverse=True)
    return sessions


def delete_session(session_id: str) -> None:
    directory = _session_dir(session_id)
    if not directory.exists():
        raise SessionNotFound(f"No session {session_id}")
    shutil.rmtree(directory)

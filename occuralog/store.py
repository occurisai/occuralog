"""
occuralog.store
---------------
Session storage for ingested WhatsApp exports.

A session is one uploaded export. Ingesting it parses the file once and writes
three things to disk under the session's directory:

    export.txt   the original upload, kept verbatim
    events.json  parser output
    meta.json    session metadata and parser stats

A session can then take more sources — an Excel order tracker, a CSV delivery
log — with add_source. Each is kept verbatim under sources/, and its rows are
appended to events.json after the chat, so the chat stays one contiguous
sequence for thread-context attribution.

The source export is kept because citations point at verbatim messages. If the
raw text is discarded there is no longer anything to check an answer against.

Storage is the filesystem rather than a database because there is nothing here
a database would do better yet, and a directory of JSON is inspectable by hand.
Set OCCURALOG_DATA_DIR to relocate it; the default is ./data/sessions.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from occuralog.excel import ExcelParser, SheetError
from occuralog.parser import WhatsAppParser

SHEET_SUFFIXES = (".xlsx", ".xlsm", ".csv")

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


class UnsupportedSource(ValueError):
    """An added source could not be read as a sheet."""


class DuplicateSource(ValueError):
    """This exact file has already been added to the session."""


# Serialises read-modify-write of one session's events within this process.
# Without it, a sheet added while /resolve is waiting on the model would be
# overwritten when resolve saves the events it loaded before the sheet arrived.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def session_lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(session_id, threading.Lock())


def add_source(
    session_id: str, filename: str, raw_bytes: bytes, sheet: str | None = None, date_order: str = "DMY"
) -> dict:
    """
    Add an Excel or CSV file to an existing session and return the updated metadata.

    The file is stored byte-for-byte, its rows become events appended after the
    existing ones, and the parse stats go into meta.json under "sources". A file
    that yields no rows raises UnsupportedSource and leaves the session as it was.
    """
    with session_lock(session_id):
        return _add_source(session_id, filename, raw_bytes, sheet, date_order)


def _add_source(session_id, filename, raw_bytes, sheet, date_order) -> dict:
    meta = get_meta(session_id)
    name = Path(filename or "sheet.xlsx").name
    digest = hashlib.sha256(raw_bytes).hexdigest()
    for existing in meta.get("sources") or []:
        if existing.get("sha256") == digest:
            raise DuplicateSource(
                f"This file was already added as {existing['stored_as']}; adding it again "
                "would put every row on the timelines twice."
            )
    if Path(name).suffix.lower() not in SHEET_SUFFIXES:
        raise UnsupportedSource(f"Expected an .xlsx or .csv file, got {name!r}.")

    try:
        parser = ExcelParser(name, sheet=sheet, date_order=date_order, raw=raw_bytes)
        new_events = parser.parse()
    except (SheetError, ValueError) as exc:
        raise UnsupportedSource(str(exc)) from exc
    if not new_events:
        raise UnsupportedSource(
            f"No dated rows were found in {name}. Rows need a readable date to go on a timeline."
        )

    sources = meta.get("sources") or []
    stored_as = f"sources/{len(sources) + 1:02d}_{name}"
    directory = _session_dir(session_id)
    (directory / "sources").mkdir(exist_ok=True)
    (directory / stored_as).write_bytes(raw_bytes)
    for event in new_events:
        event["source_ref"]["stored_as"] = stored_as

    save_events(session_id, load_events(session_id) + new_events)
    sources.append(
        {"filename": name, "stored_as": stored_as, "sha256": digest, "added_at": _now(), "stats": parser.stats}
    )
    return update_meta(
        session_id, sources=sources, event_count=meta.get("event_count", 0) + len(new_events)
    )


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


def save_resolved(session_id: str, resolved: list[dict]) -> None:
    """
    Save events after an attribution pass, keeping anything added meanwhile.

    `resolved` is the event list as loaded before the pass, now annotated.
    Sources are only ever appended, so events past its length arrived during
    the pass; they are kept, with the attribution a sheet row always gets.
    """
    with session_lock(session_id):
        current = load_events(session_id)
        for event in current[len(resolved):]:
            event.setdefault("attribution", "explicit" if event.get("order_numbers") else "unattributed")
            event.setdefault("inferred_order_numbers", [])
            event.setdefault("inference", None)
        save_events(session_id, resolved + current[len(resolved):])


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

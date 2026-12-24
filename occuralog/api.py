"""
occuralog.api
-------------
HTTP interface over the parser and timeline modules.

    POST   /sessions                          ingest a WhatsApp export
    GET    /sessions                          list sessions, newest first
    GET    /sessions/{sid}                    session metadata
    DELETE /sessions/{sid}                    remove a session
    POST   /sessions/{sid}/sources            add an Excel (.xlsx) or CSV sheet
    GET    /sessions/{sid}/orders             every order, most recent first
    GET    /sessions/{sid}/orders/{order_no}  timeline, citations, prompt_context
    POST   /sessions/{sid}/ask                a plain-language question, answered with citations
    GET    /health

The two order endpoints return exactly what occuralog.timeline computes. This
module adds no derived numbers of its own: if a value is not in the event
stream it is absent from the response rather than estimated. `open_delay` comes
from timeline.has_open_delay, which is the single canonical implementation of
that rule.

Run:
    uvicorn occuralog.api:app --port 8010
"""

from __future__ import annotations

import os

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from pydantic import BaseModel, Field

from occuralog import store
from occuralog.ask import ask
from occuralog.store import DuplicateSource, EmptyExport, SessionNotFound, UnsupportedSource
from occuralog.resolve import OllamaUnavailable, annotate
from occuralog.timeline import list_orders, order_detail, order_numbers

# 25 MB. A WhatsApp text export of a busy group over a year is a few MB; well
# past that and it is not a chat export.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024

app = FastAPI(
    title="occuralog",
    description="Parses WhatsApp operations exports into per-order event timelines.",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        o.strip()
        for o in os.getenv(
            "OCCURALOG_CORS_ORIGINS",
            "http://localhost:5173,http://localhost:3000,http://localhost:8000",
        ).split(",")
        if o.strip()
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "occuralog",
        "parser_version": "0.1.0",
        "data_dir": str(store.data_dir()),
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
@router.post("/sessions", status_code=201)
async def create_session(file: UploadFile = File(...)) -> dict:
    """
    Ingest a WhatsApp export and return the new session.

    A file that parses to zero messages is a 422, not a session containing
    nothing — the difference matters, because an empty session looks like a
    successful upload of a chat with no activity.
    """
    raw = await file.read()

    if not raw:
        raise HTTPException(status_code=422, detail="The uploaded file is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"File is {len(raw) / 1e6:.1f} MB; the limit is "
                f"{MAX_UPLOAD_BYTES / 1e6:.0f} MB."
            ),
        )

    try:
        return store.create_session(file.filename or "export.txt", raw)
    except EmptyExport as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/sessions")
def get_sessions() -> dict:
    sessions = store.list_sessions()
    return {"count": len(sessions), "sessions": sessions}


@router.get("/sessions/{session_id}")
def get_session(session_id: str) -> dict:
    try:
        return store.get_meta(session_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/sessions/{session_id}", status_code=204)
def remove_session(session_id: str):
    # No return annotation: FastAPI would read `-> None` as a response model,
    # and a 204 must not declare a body.
    try:
        store.delete_session(session_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/sources", status_code=201)
async def add_source(
    session_id: str,
    file: UploadFile = File(...),
    sheet: str | None = Form(None),
    date_order: str = Form("DMY"),
) -> dict:
    """
    Add an Excel or CSV sheet (an order tracker, a delivery log) to a session.

    Its rows join the same per-order timelines as the chat. date_order says how
    to read dates typed as text: "DMY" (default) or "MDY".
    """
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=422, detail="The uploaded file is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File is {len(raw) / 1e6:.1f} MB; the limit is {MAX_UPLOAD_BYTES / 1e6:.0f} MB.",
        )
    if date_order not in ("DMY", "MDY"):
        raise HTTPException(status_code=422, detail="date_order must be DMY or MDY.")
    try:
        return store.add_source(session_id, file.filename or "sheet.xlsx", raw, sheet, date_order)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DuplicateSource as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UnsupportedSource as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------
def _events_or_404(session_id: str) -> list[dict]:
    try:
        return store.load_events(session_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/resolve")
def resolve_attributions(session_id: str) -> dict:
    """
    Run thread-context attribution over the session's unattributed messages.

    Not part of ingest: a pass over a few hundred messages takes minutes, and
    an upload that hangs for that long is worse than an explicit second step.
    Inferred attributions are stored separately from explicit ones — see
    occuralog.resolve.
    """
    events = _events_or_404(session_id)
    try:
        stats = annotate(events)
    except OllamaUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Attribution needs a local Ollama model: {exc}. "
                "Start Ollama, or leave the session with explicit attribution only."
            ),
        ) from exc

    store.save_resolved(session_id, events)
    return store.update_meta(session_id, attribution=stats)


@router.get("/sessions/{session_id}/orders")
def get_orders(
    session_id: str,
    include_inferred: bool = Query(
        False,
        description=(
            "Include model-inferred attributions in the timelines. Off by "
            "default: an inferred attribution is a guess and is opt-in."
        ),
    ),
) -> dict:
    """
    Every order in the session, most recent activity first.

    Each entry carries event_count and open_delay computed from explicitly
    attributed events only, so their meaning does not shift when a model pass
    has run, alongside inferred_event_count and open_delay_including_inferred.
    last_activity is null when no event carries a parseable timestamp — never
    guessed.
    """
    events = _events_or_404(session_id)
    orders = list_orders(events)
    return {
        "session_id": session_id,
        "count": len(orders),
        "include_inferred": include_inferred,
        "orders": orders,
    }


@router.get("/sessions/{session_id}/orders/{order_no}")
def get_order(
    session_id: str,
    order_no: str,
    include_inferred: bool = Query(
        False,
        description="Include model-inferred attributions in the timeline.",
    ),
) -> dict:
    """
    One order's timeline, citations and prompt_context.

    Citation `n` is a 1-based index into `timeline`, so citation 3 and
    timeline[2] are the same message. `prompt_context` renders the same
    markers, which is what makes an answer citing [3] checkable.
    """
    events = _events_or_404(session_id)

    if order_no not in order_numbers(events):
        raise HTTPException(
            status_code=404,
            detail=f"Order {order_no} does not appear in session {session_id}.",
        )

    detail = order_detail(events, order_no, include_inferred=include_inferred)
    detail["session_id"] = session_id
    return detail


class Question(BaseModel):
    question: str = Field(..., max_length=500)
    include_inferred: bool = False
    use_model: bool = Field(
        False,
        description=(
            "Let a local Ollama model write the answer for a single-order question. "
            "Its citations are checked; if they fail, or the model is unreachable, the "
            "rules answer is returned with a warning saying why."
        ),
    )


@router.post("/sessions/{session_id}/ask")
def ask_question(session_id: str, body: Question) -> dict:
    """
    Answer a question about the session, citing the messages behind it.

    Every [n] in `answer` resolves to an entry in `citations` with the verbatim
    message or sheet row. `kind` says how the question was read; `method` says
    whether rules or the model wrote the answer.
    """
    events = _events_or_404(session_id)
    result = ask(
        events, body.question, include_inferred=body.include_inferred, use_model=body.use_model
    )
    result["session_id"] = session_id
    return result


app.include_router(router)

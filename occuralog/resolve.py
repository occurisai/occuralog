"""
occuralog.resolve
-----------------
Thread-context order attribution.

The regex in parser.py only attributes a message to an order when the message
says the order number out loud. In the synthetic fixture that is 43 of 192
messages; the other 149 are replies, acknowledgements and follow-ups that a
human reads in context ("aa gaya bhai. unloading ho rahi hai" is obviously
about whatever order was just discussed).

Attribution happens in two steps, split this way on measurement:

    PROPOSE   a heuristic picks the most recently discussed order.
    DECIDE    a local model says whether the message is about that order at
              all, or is general chatter belonging to no order.

An earlier version asked the model to choose the order itself. On the fixture,
125 of its 133 choices (94%) were identical to the heuristic below, and on
inspection most of the 8 disagreements were worse — it reached one order too
far back. What the model was actually contributing was the 16 refusals:
greetings, holiday notices and general announcements that the heuristic alone
would have misattributed. So the model now does only that job.

This is faster, deterministic in its proposal, and the part that is guessed is
narrowed to a yes/no.

Two rules govern the output, and both exist because an inferred attribution is
still a guess:

1. Inferred attributions are never written into `order_numbers`. They go in
   `inferred_order_numbers`, and every event carries an `attribution` field of
   "explicit", "inferred" or "unattributed". Nothing downstream can merge the
   two without choosing to.

2. The model's own confidence is recorded as `self_reported_confidence` and is
   NOT a calibrated probability. An 8B model asked how sure it is produces a
   number that correlates only loosely with being right — across a full pass it
   returned essentially three distinct values and never expressed real doubt.
   It is stored so a reader can sort and spot-check, not so a threshold can be
   trusted. The proposal and context window are stored alongside it so any
   attribution can be re-examined by hand.

Runs against Ollama locally, so a pass costs nothing.
"""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import httpx

# How many preceding messages the model sees. Long enough to carry a thread,
# short enough that the order under discussion has not changed.
CONTEXT_WINDOW = 8

# The heuristic looks back at most this far for an explicitly mentioned order.
# Beyond it, a message is treated as belonging to no current thread rather than
# being attached to an order last discussed months earlier.
CANDIDATE_WINDOW = 12

DEFAULT_TIMEOUT = 120.0

ATTRIBUTION_EXPLICIT = "explicit"
ATTRIBUTION_INFERRED = "inferred"
ATTRIBUTION_NONE = "unattributed"

METHOD = "heuristic_proposal_llm_gate"

SYSTEM_PROMPT = (
    "You judge whether a WhatsApp message from a steel fabrication operations "
    "group belongs to the ongoing conversation about a particular order.\n"
    "You are given earlier messages for context, a proposed order number (the "
    "order most recently under discussion), and a target message.\n"
    "\n"
    "The question is NOT whether the message mentions the order number. Almost "
    "none of them do. The question is whether it continues that thread.\n"
    "\n"
    "Answer yes if it is any part of that conversation: a reply, an "
    "acknowledgement, a date or time, a question about progress, an "
    "instruction, or a status update that follows on from what was just being "
    "discussed.\n"
    "\n"
    "Answer no only when the message concerns the whole factory rather than "
    "one order — a greeting, a holiday or shutdown notice, a utility or power "
    "outage, staffing news, a safety announcement — or when it clearly starts "
    "a different subject.\n"
    "\n"
    "Answer with JSON only: "
    '{"about_this_order": true|false, "confidence": <0.0-1.0>, '
    '"reason": "<one short sentence>"}'
)


class OllamaUnavailable(RuntimeError):
    """The local model could not be reached."""


def ollama_config() -> dict:
    return {
        "base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
        "model": os.getenv("OLLAMA_MODEL", "llama3.1:8b"),
    }


CHAT_SOURCE = "whatsapp_export"


def is_chat(event: dict) -> bool:
    """Events from a chat export. Older events predate the source field."""
    return event.get("source", CHAT_SOURCE) == CHAT_SOURCE


def propose_order(events: list[dict], index: int) -> str | None:
    """
    The heuristic: the most recent explicitly mentioned order, within
    CANDIDATE_WINDOW messages. Deterministic, and on the fixture it reproduces
    94% of what a model chose when asked to pick the order itself.
    """
    start = max(0, index - CANDIDATE_WINDOW)
    for event in reversed(events[start:index]):
        explicit = event.get("order_numbers") or []
        if explicit:
            return explicit[0]
    return None


def _context_lines(events: list[dict], index: int) -> list[str]:
    start = max(0, index - CONTEXT_WINDOW)
    lines = []
    for event in events[start:index]:
        explicit = event.get("order_numbers") or []
        tag = f"[order {explicit[0]}]" if explicit else "[order unknown]"
        lines.append(f"{tag} {event.get('sender')}: {event.get('text')}")
    return lines


def _build_prompt(events: list[dict], index: int, proposed: str) -> str:
    target = events[index]
    context = "\n".join(_context_lines(events, index)) or "(no earlier messages)"
    return (
        f"Earlier messages:\n{context}\n\n"
        f"Proposed order: {proposed}\n\n"
        f"Target message from {target.get('sender')}:\n{target.get('text')}\n\n"
        f"Is the target message about order {proposed}?"
    )


def _ask(prompt: str, config: dict) -> dict:
    try:
        response = httpx.post(
            f"{config['base_url']}/api/chat",
            json={
                "model": config["model"],
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "format": "json",
                # Deterministic enough to re-run and get the same answers.
                "options": {"temperature": 0},
            },
            timeout=DEFAULT_TIMEOUT,
        )
    except Exception as exc:
        raise OllamaUnavailable(f"could not reach Ollama: {exc}") from exc

    if response.status_code != 200:
        raise OllamaUnavailable(f"Ollama returned {response.status_code}: {response.text[:200]}")

    content = ((response.json().get("message") or {}).get("content") or "").strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
        # An unparseable answer is a refusal, not an acceptance. Defaulting the
        # other way would attach messages to orders on the strength of noise.
        return {
            "about_this_order": False,
            "confidence": 0.0,
            "reason": "model did not return JSON",
        }


def _coerce(answer: dict) -> tuple[bool, float, str]:
    raw = answer.get("about_this_order")
    if isinstance(raw, str):
        accepted = raw.strip().lower() in ("true", "yes", "y", "1")
    else:
        accepted = bool(raw)

    try:
        confidence = float(answer.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    return accepted, confidence, str(answer.get("reason") or "")[:300]


def resolve_event(events: list[dict], index: int, config: dict) -> dict:
    """Resolve one unattributed message. Returns the fields to attach to it."""
    proposed = propose_order(events, index)

    if proposed is None:
        return {
            "attribution": ATTRIBUTION_NONE,
            "inferred_order_numbers": [],
            "inference": {
                "resolved": False,
                "method": METHOD,
                "proposed_order": None,
                "reason": "no order was mentioned in the preceding messages",
            },
        }

    answer = _ask(_build_prompt(events, index, proposed), config)
    accepted, confidence, reason = _coerce(answer)

    inference = {
        "resolved": accepted,
        "method": METHOD,
        "proposed_order": proposed,
        "reason": reason,
        # Self-reported by the model. Not calibrated; see module docstring.
        "self_reported_confidence": confidence,
        "model": config["model"],
        "provider": "ollama",
        "context_window": CONTEXT_WINDOW,
    }

    if not accepted:
        return {
            "attribution": ATTRIBUTION_NONE,
            "inferred_order_numbers": [],
            "inference": inference,
        }

    return {
        "attribution": ATTRIBUTION_INFERRED,
        "inferred_order_numbers": [proposed],
        "inference": inference,
    }


def annotate(events: list[dict], max_workers: int = 6, progress=None) -> dict:
    """
    Attach attribution fields to every event, in place.

    Messages that state an order number are marked "explicit" and are never
    sent to the model. Everything else gets a heuristic proposal, which the
    model then accepts or rejects.

    Returns a stats dict. Raises OllamaUnavailable if the model cannot be
    reached — a pass that silently attributed nothing would be worse than a
    failed one.
    """
    config = ollama_config()

    # Thread context only exists inside a chat. A spreadsheet row is not a
    # reply to the message before it, so rows from other sources are never
    # sent to the model and never used as context: their attribution is
    # whatever order the row itself names. The chat is resolved as its own
    # sequence, so a sheet merged into the same session cannot sit between a
    # message and the thread it belongs to.
    for event in events:
        if not is_chat(event):
            event["attribution"] = (
                ATTRIBUTION_EXPLICIT if event.get("order_numbers") else ATTRIBUTION_NONE
            )
            event["inferred_order_numbers"] = []
            event["inference"] = None
    chat = [event for event in events if is_chat(event)]
    all_events, events = events, chat

    pending = []
    for index, event in enumerate(events):
        if event.get("order_numbers"):
            event["attribution"] = ATTRIBUTION_EXPLICIT
            event["inferred_order_numbers"] = []
            event["inference"] = None
        else:
            pending.append(index)

    def work(index: int):
        return index, resolve_event(events, index, config)

    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for index, fields in pool.map(work, pending):
            events[index].update(fields)
            done += 1
            if progress:
                progress(done, len(pending))

    events = all_events
    rejected = sum(
        1
        for e in events
        if e.get("attribution") == ATTRIBUTION_NONE
        and (e.get("inference") or {}).get("proposed_order")
    )
    return {
        "total_events": len(events),
        "explicit": sum(1 for e in events if e.get("attribution") == ATTRIBUTION_EXPLICIT),
        "inferred": sum(1 for e in events if e.get("attribution") == ATTRIBUTION_INFERRED),
        "unattributed": sum(1 for e in events if e.get("attribution") == ATTRIBUTION_NONE),
        "considered": len(pending),
        "other_sources_not_sent_to_model": len(all_events) - len(chat),
        "proposals_rejected_by_model": rejected,
        "method": METHOD,
        "model": config["model"],
        "provider": "ollama",
    }

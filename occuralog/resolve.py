"""
occuralog.resolve
-----------------
Thread-context order attribution.

The regex in parser.py only attributes a message to an order when the message
says the order number out loud. In the synthetic fixture that is 43 of 192
messages; the other 149 are replies, acknowledgements and follow-ups that a
human reads in context ("aa gaya bhai. unloading ho rahi hai" is obviously
about whatever order was just discussed).

This module asks a local model which order such a message refers to, given the
messages immediately before it.

Two rules govern the output, and both exist because an inferred attribution is
a guess:

1. Inferred attributions are never written into `order_numbers`. They go in
   `inferred_order_numbers`, and every event carries an `attribution` field of
   "explicit", "inferred" or "unattributed". Nothing downstream can merge the
   two without choosing to.

2. The model's own confidence is recorded as `self_reported_confidence` and is
   NOT a calibrated probability. An 8B model asked how sure it is produces a
   number that correlates only loosely with being right. It is stored so a
   reader can sort and spot-check, not so a threshold can be trusted. The
   candidate list and the context window are stored alongside it so any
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

# Only orders mentioned within this many messages before the target are offered
# as candidates. Attribution to an order last discussed months earlier is
# almost always wrong, and constraining the choice keeps the answer checkable.
CANDIDATE_WINDOW = 12

DEFAULT_TIMEOUT = 120.0

ATTRIBUTION_EXPLICIT = "explicit"
ATTRIBUTION_INFERRED = "inferred"
ATTRIBUTION_NONE = "unattributed"

SYSTEM_PROMPT = (
    "You resolve which order a WhatsApp message from a steel fabrication "
    "operations group refers to.\n"
    "You are given earlier messages, each tagged with its order number when it "
    "states one, then a target message that does not state one.\n"
    "Decide which order the target message is about, using the conversation "
    "flow.\n"
    "You must answer with JSON only: "
    '{"order": "<order number or null>", "confidence": <0.0-1.0>, '
    '"reason": "<one short sentence>"}\n'
    "Choose only from the candidate order numbers given. If the message is "
    "general chatter, a greeting, or about no particular order, answer with "
    "order null. Do not invent an order number."
)


class OllamaUnavailable(RuntimeError):
    """The local model could not be reached."""


def ollama_config() -> dict:
    return {
        "base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
        "model": os.getenv("OLLAMA_MODEL", "llama3.1:8b"),
    }


def _candidates(events: list[dict], index: int) -> list[str]:
    """Order numbers explicitly mentioned shortly before this message."""
    start = max(0, index - CANDIDATE_WINDOW)
    seen: list[str] = []
    for event in events[start:index]:
        for order_no in event.get("order_numbers") or []:
            if order_no not in seen:
                seen.append(order_no)
    return seen


def _context_lines(events: list[dict], index: int) -> list[str]:
    start = max(0, index - CONTEXT_WINDOW)
    lines = []
    for event in events[start:index]:
        explicit = event.get("order_numbers") or []
        tag = f"[order {explicit[0]}]" if explicit else "[order unknown]"
        lines.append(f"{tag} {event.get('sender')}: {event.get('text')}")
    return lines


def _build_prompt(events: list[dict], index: int, candidates: list[str]) -> str:
    target = events[index]
    context = "\n".join(_context_lines(events, index)) or "(no earlier messages)"
    return (
        f"Earlier messages:\n{context}\n\n"
        f"Candidate order numbers: {', '.join(candidates)}\n\n"
        f"Target message from {target.get('sender')}:\n{target.get('text')}\n\n"
        "Which order is the target message about?"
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
        # The model ignored the JSON instruction. Salvage the first object if
        # there is one; otherwise treat it as no answer rather than guessing.
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
        return {"order": None, "confidence": 0.0, "reason": "model did not return JSON"}


def _coerce(answer: dict, candidates: list[str]) -> tuple[str | None, float, str]:
    """
    Accept the model's answer only if it named a candidate.

    A model that invents an order number, or names one that was not offered, is
    discarded rather than trusted — that is the failure this whole module has
    to avoid.
    """
    raw = answer.get("order")
    order_no = None
    if raw is not None:
        text = str(raw).strip()
        digits = re.search(r"\d{3,5}", text)
        if digits and digits.group(0) in candidates:
            order_no = digits.group(0)

    try:
        confidence = float(answer.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    reason = str(answer.get("reason") or "")[:300]
    return order_no, confidence, reason


def resolve_event(events: list[dict], index: int, config: dict) -> dict:
    """Resolve one unattributed message. Returns the fields to attach to it."""
    candidates = _candidates(events, index)
    if not candidates:
        return {
            "attribution": ATTRIBUTION_NONE,
            "inferred_order_numbers": [],
            "inference": {
                "resolved": False,
                "reason": "no candidate orders were mentioned nearby",
                "candidates": [],
            },
        }

    answer = _ask(_build_prompt(events, index, candidates), config)
    order_no, confidence, reason = _coerce(answer, candidates)

    if order_no is None:
        return {
            "attribution": ATTRIBUTION_NONE,
            "inferred_order_numbers": [],
            "inference": {
                "resolved": False,
                "reason": reason or "model declined to attribute",
                "candidates": candidates,
                "self_reported_confidence": confidence,
                "model": config["model"],
                "provider": "ollama",
            },
        }

    return {
        "attribution": ATTRIBUTION_INFERRED,
        "inferred_order_numbers": [order_no],
        "inference": {
            "resolved": True,
            "reason": reason,
            "candidates": candidates,
            # Self-reported by the model. Not calibrated; see module docstring.
            "self_reported_confidence": confidence,
            "model": config["model"],
            "provider": "ollama",
            "context_window": CONTEXT_WINDOW,
        },
    }


def annotate(events: list[dict], max_workers: int = 4, progress=None) -> dict:
    """
    Attach attribution fields to every event, in place.

    Messages that state an order number are marked "explicit" and are never
    sent to the model. Everything else is resolved against its thread context.

    Returns a stats dict. Raises OllamaUnavailable if the model cannot be
    reached — a pass that silently attributed nothing would be worse than a
    failed one.
    """
    config = ollama_config()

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

    inferred = sum(1 for e in events if e.get("attribution") == ATTRIBUTION_INFERRED)
    return {
        "total_events": len(events),
        "explicit": sum(1 for e in events if e.get("attribution") == ATTRIBUTION_EXPLICIT),
        "inferred": inferred,
        "unattributed": sum(1 for e in events if e.get("attribution") == ATTRIBUTION_NONE),
        "considered": len(pending),
        "model": config["model"],
        "provider": "ollama",
    }

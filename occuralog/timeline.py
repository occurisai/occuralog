"""
occuralog.timeline
------------------
Per-order timelines and open-delay detection over parsed events.

This module is the canonical implementation of the open-delay rule. Anything
else that computes it — the Command dashboard, the static demo site's demo.js —
is a port of this file and must produce identical results on identical input.

Everything here is derived from the event stream alone. Nothing is estimated,
and no figure is invented when the data cannot support it.

Usage:
    from occuralog.parser import WhatsAppParser
    from occuralog.timeline import build_timeline, has_open_delay, list_orders

    events = WhatsAppParser("export.txt").parse()
    list_orders(events)                 # every order, most recent activity first
    build_timeline(events, "4821")      # one order's messages, oldest first
"""

from __future__ import annotations


# ---------------------------------------------------------------------------
# The open-delay rule
#
#   An order has an OPEN DELAY when its most recent delay event is not
#   followed by a dispatch event.
#
# A payment does not close a delay. Neither does a production update, a QC
# note, or an acknowledgement. Only a dispatch closes a delay, because only a
# dispatch means the material actually moved.
#
# The rule is decidable from the timeline alone — there is no guessing and no
# threshold to tune. If an order has no delay event at all, it has no open
# delay.
# ---------------------------------------------------------------------------
DELAY_EVENT = "delivery_delay"
DISPATCH_EVENT = "dispatch_confirmation"


def _sort_key(event: dict) -> tuple:
    """
    Order events chronologically.

    `timestamp` is an ISO-8601 string, so lexicographic ordering is also
    chronological ordering. Events whose timestamp failed to parse sort last
    rather than crashing the comparison, and keep their relative input order.
    """
    timestamp = event.get("timestamp")
    return (timestamp is None, timestamp or "")


def build_timeline(events: list[dict], order_no: str) -> list[dict]:
    """
    Every event attributed to `order_no`, oldest first.

    Matching is on the parser's `order_numbers` list — an explicit order-number
    match in the message text. Events that mention no order number are not
    attributed to any order here.
    """
    order_no = str(order_no)
    matched = [e for e in events if order_no in (e.get("order_numbers") or [])]
    return sorted(matched, key=_sort_key)


def has_open_delay(timeline: list[dict]) -> bool:
    """
    True when the most recent delay in this timeline is not followed by a
    dispatch.

    `timeline` must already be sorted oldest-first (as `build_timeline`
    returns it).
    """
    last_delay_index = None
    last_dispatch_index = None

    for index, event in enumerate(timeline):
        event_types = event.get("event_types") or []
        if DELAY_EVENT in event_types:
            last_delay_index = index
        if DISPATCH_EVENT in event_types:
            last_dispatch_index = index

    if last_delay_index is None:
        return False
    if last_dispatch_index is None:
        return True
    return last_dispatch_index < last_delay_index


def order_numbers(events: list[dict]) -> list[str]:
    """Every distinct order number appearing in the event stream, sorted."""
    found: set[str] = set()
    for event in events:
        found.update(event.get("order_numbers") or [])
    return sorted(found)


def summarise_order(events: list[dict], order_no: str) -> dict:
    """
    Headline facts for one order, derived from its timeline.

    `last_activity` is the timestamp of the most recent attributed event, or
    None when no event carries a parseable timestamp. It is never guessed.
    """
    timeline = build_timeline(events, order_no)
    last_activity = None
    for event in reversed(timeline):
        if event.get("timestamp"):
            last_activity = event["timestamp"]
            break

    return {
        "order_no": str(order_no),
        "event_count": len(timeline),
        "last_activity": last_activity,
        "open_delay": has_open_delay(timeline),
    }


def list_orders(events: list[dict]) -> list[dict]:
    """
    Every order in the stream, most recent activity first.

    Orders whose events all lack a parseable timestamp sort last; ties break on
    order number so the ordering is stable.
    """
    summaries = [summarise_order(events, order_no) for order_no in order_numbers(events)]
    summaries.sort(
        key=lambda s: (
            s["last_activity"] is not None,
            s["last_activity"] or "",
            s["order_no"],
        ),
        reverse=True,
    )
    return summaries


# ---------------------------------------------------------------------------
# Citations
#
# A citation marker [n] in an answer must resolve to exactly one message, with
# its verbatim text, its author, and its timestamp. Markers are 1-based indices
# into the order's timeline, so [3] is the third message about that order.
#
# A citation that resolves to the wrong message is worse than no citation, so
# the index is the only thing an answer is allowed to carry — the text is
# always read back out of the timeline, never restated.
# ---------------------------------------------------------------------------
def build_citations(timeline: list[dict]) -> list[dict]:
    """One citation per timeline row, numbered from 1."""
    return [
        {
            "n": index,
            "sender": event.get("sender"),
            "timestamp": event.get("timestamp"),
            "timestamp_raw": event.get("timestamp_raw"),
            "text": event.get("text"),
            "event_types": event.get("event_types") or [],
        }
        for index, event in enumerate(timeline, start=1)
    ]


def build_prompt_context(timeline: list[dict]) -> str:
    """
    The timeline rendered for an LLM prompt, with citation markers.

    Each line carries the marker the model should cite, so an answer saying
    "the truck broke down [3]" can be checked against citation 3.
    """
    lines = []
    for index, event in enumerate(timeline, start=1):
        stamp = event.get("timestamp") or event.get("timestamp_raw") or "unknown time"
        lines.append(f"[{index}] {stamp} — {event.get('sender')}: {event.get('text')}")
    return "\n".join(lines)


def order_detail(events: list[dict], order_no: str) -> dict:
    """
    Everything the UI needs for one order: its timeline, its citations, its
    prompt context, and its open-delay state.
    """
    timeline = build_timeline(events, order_no)
    summary = summarise_order(events, order_no)
    return {
        **summary,
        "timeline": timeline,
        "citations": build_citations(timeline),
        "prompt_context": build_prompt_context(timeline),
    }

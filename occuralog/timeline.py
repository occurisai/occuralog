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

# Attribution provenance. An event is attributed to an order either because the
# message stated the order number (explicit) or because a model inferred it
# from thread context (inferred). The two are never combined into one field:
# an inferred attribution is a guess, and a reader has to be able to see which
# rows are guesses. See occuralog.resolve.
ATTR_EXPLICIT = "explicit"
ATTR_INFERRED = "inferred"
ATTR_NONE = "unattributed"


def attribution_of(event: dict) -> str:
    """
    An event's provenance, defaulting sensibly when resolve.annotate has not
    been run — in that case every attributed event is explicit.
    """
    recorded = event.get("attribution")
    if recorded in (ATTR_EXPLICIT, ATTR_INFERRED, ATTR_NONE):
        return recorded
    return ATTR_EXPLICIT if event.get("order_numbers") else ATTR_NONE


def _sort_key(event: dict) -> tuple:
    """
    Order events chronologically.

    `timestamp` is an ISO-8601 string, so lexicographic ordering is also
    chronological ordering. Events whose timestamp failed to parse sort last
    rather than crashing the comparison, and keep their relative input order.
    """
    timestamp = event.get("timestamp")
    return (timestamp is None, timestamp or "")


def build_timeline(
    events: list[dict], order_no: str, include_inferred: bool = False
) -> list[dict]:
    """
    Every event attributed to `order_no`, oldest first.

    By default this is explicit attribution only: the message stated the order
    number. With include_inferred=True, model-inferred events are added as
    well, and every returned row carries an `attribution` field so the two can
    be told apart. Inferred rows are never merged into the explicit set
    without the caller asking for them.
    """
    order_no = str(order_no)
    matched = []
    for event in events:
        provenance = attribution_of(event)
        if order_no in (event.get("order_numbers") or []):
            matched.append({**event, "attribution": ATTR_EXPLICIT})
        elif (
            include_inferred
            and provenance == ATTR_INFERRED
            and order_no in (event.get("inferred_order_numbers") or [])
        ):
            matched.append({**event, "attribution": ATTR_INFERRED})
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


def open_delay_uncertain(timeline: list[dict]) -> bool:
    """
    True when has_open_delay's verdict depends on an ordering the data does not fix.

    A sheet row with a date but no time of day sorts at midnight. Its real
    position among that day's timed messages is unknown, so placing it at the
    end of the day instead is just as defensible. If the verdict changes when
    every date-only event is moved to the end of its day, the verdict is a
    product of where midnight was chosen, not of the data, and is flagged.

    Not part of the open-delay rule itself, and not ported to demo.js: the
    demo's data has no date-only events.
    """
    if not any(e.get("timestamp_precision") == "date" for e in timeline):
        return False

    def end_of_day_key(item: tuple[int, dict]) -> tuple:
        index, event = item
        stamp = event.get("timestamp")
        if stamp and event.get("timestamp_precision") == "date":
            stamp = stamp[:10] + "T23:59:59.999999"
        return (stamp is None, stamp or "", index)

    moved = [event for _, event in sorted(enumerate(timeline), key=end_of_day_key)]
    return has_open_delay(moved) != has_open_delay(timeline)


def order_numbers(events: list[dict], include_inferred: bool = False) -> list[str]:
    """Every distinct order number appearing in the event stream, sorted."""
    found: set[str] = set()
    for event in events:
        found.update(event.get("order_numbers") or [])
        if include_inferred and attribution_of(event) == ATTR_INFERRED:
            found.update(event.get("inferred_order_numbers") or [])
    return sorted(found)


def summarise_order(events: list[dict], order_no: str) -> dict:
    """
    Headline facts for one order.

    `event_count` and `open_delay` are computed from explicitly attributed
    events only, so their meaning never changes depending on whether a model
    pass has run. The inferred figures sit beside them under their own names:
    `inferred_event_count` and `open_delay_including_inferred`. Where those two
    open_delay values disagree, the difference is visible rather than absorbed.

    `last_activity` is the timestamp of the most recent explicitly attributed
    event, or None when none carries a parseable timestamp. It is never guessed.
    """
    explicit = build_timeline(events, order_no)
    combined = build_timeline(events, order_no, include_inferred=True)

    last_activity = None
    for event in reversed(explicit):
        if event.get("timestamp"):
            last_activity = event["timestamp"]
            break

    return {
        "order_no": str(order_no),
        "event_count": len(explicit),
        "inferred_event_count": len(combined) - len(explicit),
        "last_activity": last_activity,
        "open_delay": has_open_delay(explicit),
        "open_delay_including_inferred": has_open_delay(combined),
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
    """
    One citation per timeline row, numbered from 1.

    Each citation carries its `attribution`, so a UI can mark a cited message
    that was attached to this order by inference rather than by the message
    saying so. A reader checking [3] can see whether [3] is even certainly
    about this order.
    """
    return [
        {
            "n": index,
            "sender": event.get("sender"),
            "timestamp": event.get("timestamp"),
            "timestamp_raw": event.get("timestamp_raw"),
            "text": event.get("text"),
            "event_types": event.get("event_types") or [],
            "attribution": attribution_of(event),
            # Where to check it: a chat message, or a row in a named sheet.
            "source": event.get("source", "whatsapp_export"),
            "source_ref": event.get("source_ref"),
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
        # Inferred rows are marked in the prompt too. A model answering over
        # this context must be able to tell which lines are certainly about
        # this order and which were attached to it by inference.
        marker = " (inferred)" if attribution_of(event) == ATTR_INFERRED else ""
        ref = event.get("source_ref")
        if ref:
            # A sheet row is not something someone said; label it as a row.
            marker += f" (sheet {ref.get('file')} › {ref.get('sheet')}, row {ref.get('row')})"
        lines.append(
            f"[{index}]{marker} {stamp} — {event.get('sender')}: {event.get('text')}"
        )
    return "\n".join(lines)


def order_detail(
    events: list[dict], order_no: str, include_inferred: bool = False
) -> dict:
    """
    Everything the UI needs for one order: its timeline, its citations, its
    prompt context, and its open-delay state.

    With include_inferred=True the timeline also carries model-attributed
    events, each tagged `attribution: "inferred"`.
    """
    timeline = build_timeline(events, order_no, include_inferred=include_inferred)
    summary = summarise_order(events, order_no)
    summary["includes_inferred"] = include_inferred
    # Beside open_delay, which it qualifies: see open_delay_uncertain.
    summary["open_delay_uncertain"] = open_delay_uncertain(build_timeline(events, order_no))
    return {
        **summary,
        "timeline": timeline,
        "citations": build_citations(timeline),
        "prompt_context": build_prompt_context(timeline),
    }

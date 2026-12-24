"""
occuralog.ask
-------------
Answer a plain-language question about the event stream, with citations.

"Where is order 4821?" "Kaun se orders delayed hain?" "Which orders had
quality rejections?" The question is routed to one of four kinds:

    order          names an order number      -> that order's story
    open_delays    asks what is delayed now   -> every order with an open delay
    event_search   asks about a kind of event -> every order where it happened
    unanswerable   none of the above          -> says so, and what it can answer

Two rules hold for every answer, because an answer someone acts on without
checking is the failure this project exists to prevent:

1. EVERY CLAIM CITES A MESSAGE. Citations are numbered markers [n] that
   resolve to one message or sheet row, with its verbatim text, author, time
   and source. The text is always read back out of the timeline, never
   restated by a model.

2. NOTHING IS ANSWERED THAT THE DATA DOES NOT SUPPORT. A question about an
   order that is not in the data says so. A question the router cannot place
   is refused, with the questions it can answer.

The fleet questions, and a status summary for an order, are answered by rules
over timeline.py, deterministically and without a model — so they work with
no setup and are covered by tests. For an order question, a local model
(Ollama, the same one resolve.py uses) can instead write the answer from the
order's numbered timeline. Its answer is checked before it is returned: every
[n] it cites must exist, and it must cite at least one. An answer that fails
the check is discarded and the rules answer is returned instead, with a
warning saying why. A model answer that passes is marked method="model": its
citations are real messages, but whether each sentence is a fair reading of
the message it cites is for the reader to check.

Usage:
    from occuralog.ask import ask

    ask(events, "where is order 4821?")
    ask(events, "which orders are delayed?")
"""

from __future__ import annotations

import re
from datetime import datetime

import httpx

from occuralog.resolve import OllamaUnavailable, ollama_config
from occuralog.timeline import (
    ATTR_INFERRED,
    DELAY_EVENT,
    DISPATCH_EVENT,
    attribution_of,
    build_citations,
    build_prompt_context,
    build_timeline,
    has_open_delay,
    open_delay_uncertain,
    order_numbers,
)

ORDER_IN_QUESTION = re.compile(r"(?<!\d)(\d{3,5})(?!\d)")
# A number the question explicitly calls an order: "order 9999", "#9999", "PO 9999".
NAMED_ORDER = re.compile(r"(?:\border|\bpo|\bjob|#)\s*(?:no\.?|number)?\s*#?\s*(\d{3,5})(?!\d)", re.IGNORECASE)

# Words that name an event type in a question. English and Roman Urdu, as an
# ops manager would ask it. Matched on word boundaries.
EVENT_WORDS = {
    "delivery_delay": ["delay", "delays", "delayed", "late", "stuck", "atka", "atki", "ruka", "ruki"],
    # Not "short": "short summary of 4821" is not a question about shortages.
    "material_shortage": ["shortage", "shortages", "khatam", "out of stock"],
    "quality_rejection": ["rejection", "rejections", "rejected", "reject", "rework", "ncr", "defect", "defects", "quality"],
    # Not "delivery": "late delivery" is a delay, and would otherwise also
    # search for every dispatch.
    "dispatch_confirmation": ["dispatch", "dispatched", "shipped", "delivered", "bheja"],
    "production_status": ["production", "fabrication", "progress"],
    "payment_event": ["payment", "payments", "paid", "advance", "invoice", "paisa", "paise"],
    "safety_incident": ["safety", "injury", "injuries", "accident", "accidents", "incident", "incidents"],
    "design_change": ["design", "drawing", "drawings", "revision", "revisions", "variation", "change order", "scope"],
    "vendor_event": ["vendor", "vendors", "supplier", "suppliers", "price", "rate", "rates"],
    "qc_inspection": ["qc", "inspection", "inspections", "inspected", "punch list", "site visit"],
}

# Cues that a delay question is about now ("which orders are delayed?"),
# rather than history ("which orders ever had a delay?"). With neither, a
# delay question is read as about now: that is what a manager asking means.
# Strong cues win outright. Otherwise a history cue wins, so "delay hua tha"
# (past tense) is not read as "delayed now" just because it also says "hai".
STRONG_NOW_CUES = ["now", "currently", "still", "open", "abhi", "pending", "right now"]
HISTORY_CUES = [
    "had", "ever", "history", "past", "kab kab", "pehle", "previously", "happened",
    "was", "were", "tha", "thi", "thay", "hua", "hui", "huay",
]

TYPE_NAMES = {
    "delivery_delay": "a delay",
    "material_shortage": "a material shortage",
    "quality_rejection": "a quality rejection",
    "dispatch_confirmation": "a dispatch or delivery",
    "production_status": "a production update",
    "payment_event": "a payment event",
    "safety_incident": "a safety incident",
    "design_change": "a design change",
    "vendor_event": "a vendor event",
    "qc_inspection": "a QC inspection",
}

CAPABILITIES = [
    "Where is order 4821?  (any order number in the data)",
    "Which orders are delayed right now?",
    "Which orders had quality rejections / payment issues / safety incidents?",
]

MODEL_SYSTEM_PROMPT = (
    "You answer questions about one order at a steel fabrication company, using "
    "only the numbered messages you are given. Messages are WhatsApp chat in "
    "Urdu, Roman Urdu and English, plus rows from spreadsheets.\n"
    "\n"
    "Rules:\n"
    "- Use only what the messages say. Do not add dates, causes, quantities or "
    "names that are not in them.\n"
    "- After every sentence that states a fact, cite the message it comes from "
    "as [n], using the number at the start of that message's line.\n"
    "- Lines marked (inferred) were attached to this order by guesswork. If you "
    "rely on one, say that it may not be about this order.\n"
    "- If the messages do not answer the question, say exactly that, and cite "
    "the most recent message.\n"
    "- Answer in English, in at most four short sentences."
)

CITATION_MARKER = re.compile(r"\[(\d+)\]")


def _has_word(text: str, word: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) is not None


def mentioned_types(question: str) -> list[str]:
    text = question.lower()
    return [t for t, words in EVENT_WORDS.items() if any(_has_word(text, w) for w in words)]


def _stamp(event: dict) -> str:
    raw = event.get("timestamp")
    if not raw:
        return event.get("timestamp_raw") or "unknown time"
    moment = datetime.fromisoformat(raw)
    if event.get("timestamp_precision") == "date":
        return moment.strftime("%-d %b %Y")
    return moment.strftime("%-d %b %Y, %-I:%M %p")


def _quote(event: dict, limit: int = 120) -> str:
    text = " ".join((event.get("text") or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------
def route(question: str, events: list[dict]) -> dict:
    """Decide what kind of question this is. Pure, so it can be tested alone."""
    text = question.lower()
    known = set(order_numbers(events, include_inferred=True))
    types = mentioned_types(question)

    # A number is an order when the data has that order, or when the question
    # calls it one ("order 9999"). Any other number — "in 2025", "100 days" —
    # is just a number.
    named = set(NAMED_ORDER.findall(question))
    numbers = list(dict.fromkeys(ORDER_IN_QUESTION.findall(question)))
    found = [n for n in numbers if n in known]
    missing = [n for n in numbers if n not in known and n in named]
    if found or missing:
        return {"kind": "order", "orders": found, "missing_orders": missing, "types": types}

    if "delivery_delay" in types:
        strong_now = any(_has_word(text, cue) for cue in STRONG_NOW_CUES)
        history = any(_has_word(text, cue) for cue in HISTORY_CUES)
        if strong_now or not history:
            return {"kind": "open_delays", "types": types}

    if types:
        return {"kind": "event_search", "types": types}
    return {"kind": "unanswerable", "types": []}


# ---------------------------------------------------------------------------
# Rules answers
# ---------------------------------------------------------------------------
class _Citer:
    """Collects citations for one answer, numbering them in order of first use."""

    def __init__(self, keep_timeline_numbers: bool = False):
        self.keep = keep_timeline_numbers
        self.citations: list[dict] = []
        self._seen: dict[tuple, int] = {}

    def cite(self, order_no: str, timeline_citation: dict) -> str:
        key = (order_no, timeline_citation["n"])
        if key not in self._seen:
            n = timeline_citation["n"] if self.keep else len(self.citations) + 1
            self._seen[key] = n
            self.citations.append({**timeline_citation, "n": n, "order_no": order_no, "timeline_n": timeline_citation["n"]})
        return f"[{self._seen[key]}]"


def _last_index(timeline: list[dict], event_type: str) -> int | None:
    found = None
    for index, event in enumerate(timeline):
        if event_type in (event.get("event_types") or []):
            found = index
    return found


def _order_story(events, order_no, types, include_inferred, citer) -> list[str]:
    timeline = build_timeline(events, order_no, include_inferred=include_inferred)
    if not timeline:
        return [
            f"Order {order_no} is only mentioned in messages attached to it by inference; "
            "ask again with inferred messages included to see them."
        ]
    cites = build_citations(timeline)
    first, last = timeline[0], timeline[-1]
    quoted: set[int] = set()  # timeline indices already quoted, so none is quoted twice
    if len(timeline) == 1:
        sentences = [f"Order {order_no} has 1 message, on {_stamp(first)} {citer.cite(order_no, cites[0])}."]
    else:
        sentences = [
            f"Order {order_no} has {len(timeline)} messages, "
            f"from {_stamp(first)} {citer.cite(order_no, cites[0])} to {_stamp(last)} "
            f"{citer.cite(order_no, cites[-1])}."
        ]

    delay_i, dispatch_i = _last_index(timeline, DELAY_EVENT), _last_index(timeline, DISPATCH_EVENT)
    if has_open_delay(timeline):
        quoted.add(delay_i)
        sentences.append(
            f"It has an open delay: the most recent delay, \"{_quote(timeline[delay_i])}\" "
            f"{citer.cite(order_no, cites[delay_i])}, has no dispatch or arrival recorded after it."
        )
    elif delay_i is not None:
        quoted.add(dispatch_i)
        sentences.append(
            f"Its last delay {citer.cite(order_no, cites[delay_i])} was followed by "
            f"\"{_quote(timeline[dispatch_i])}\" {citer.cite(order_no, cites[dispatch_i])}, "
            "so no delay is open."
        )
    else:
        sentences.append("No delay is recorded for it.")

    if open_delay_uncertain(timeline):
        sentences.append(
            "That depends on the order of same-day entries: a spreadsheet row here has a date "
            "but no time, and placed at the end of its day instead of the start, the answer "
            "would be the opposite."
        )

    for event_type in types:
        if event_type == DELAY_EVENT:
            continue
        hits = [i for i, e in enumerate(timeline) if event_type in (e.get("event_types") or [])]
        name = TYPE_NAMES[event_type]
        if hits:
            marks = " ".join(citer.cite(order_no, cites[i]) for i in hits)
            latest = timeline[hits[-1]]
            quoted.add(hits[-1])
            sentences.append(
                f"{name[0].upper() + name[1:]} appears in {len(hits)} message"
                f"{'s' if len(hits) != 1 else ''} {marks}; the latest says \"{_quote(latest)}\"."
            )
        else:
            sentences.append(f"No message about it is tagged as {name}.")

    if len(timeline) - 1 not in quoted:
        sentences.append(
            f"The latest message, from {last.get('sender')}, says \"{_quote(last)}\" "
            f"{citer.cite(order_no, cites[-1])}."
        )

    if not include_inferred:
        hidden = len(build_timeline(events, order_no, include_inferred=True)) - len(timeline)
        if hidden:
            sentences.append(
                f"{hidden} more message{'s were' if hidden != 1 else ' was'} attached to this order "
                "by inference and left out; include inferred messages to see "
                f"{'them' if hidden != 1 else 'it'}."
            )
    return sentences


def _answer_order(events, routed, include_inferred) -> dict:
    sentences, warnings = [], []
    single = len(routed["orders"]) == 1
    citer = _Citer(keep_timeline_numbers=single)
    for missing in routed["missing_orders"]:
        sentences.append(f"Order {missing} does not appear in this data.")
    for order_no in routed["orders"]:
        sentences.extend(_order_story(events, order_no, routed["types"], include_inferred, citer))
    if not routed["orders"]:
        warnings.append("none of the order numbers in the question appear in the data")
    return {"answer": " ".join(sentences), "citations": citer.citations, "warnings": warnings}


def _answer_open_delays(events, include_inferred) -> dict:
    citer = _Citer()
    open_orders, uncertain = [], []
    # Every order this answer can see — including, with include_inferred, orders
    # known only by inference — so it agrees with the single-order answer.
    for order_no in order_numbers(events, include_inferred=include_inferred):
        timeline = build_timeline(events, order_no, include_inferred=include_inferred)
        if has_open_delay(timeline):
            open_orders.append((order_no, timeline))
        if open_delay_uncertain(timeline):
            uncertain.append(order_no)
    # Most recent delay first.
    open_orders.sort(
        key=lambda item: item[1][_last_index(item[1], DELAY_EVENT)].get("timestamp") or "",
        reverse=True,
    )

    if not open_orders:
        answer = "No order has an open delay: every recorded delay is followed by a dispatch or arrival."
        warnings = [f"for order {o}, that depends on where an untimed spreadsheet row falls in its day" for o in uncertain]
        return {"answer": answer, "citations": [], "warnings": warnings}

    parts = []
    for order_no, timeline in open_orders:
        cites = build_citations(timeline)
        delay_i = _last_index(timeline, DELAY_EVENT)
        parts.append(
            f"order {order_no} (\"{_quote(timeline[delay_i], 80)}\" {citer.cite(order_no, cites[delay_i])})"
        )
    count = len(open_orders)
    answer = (
        f"{count} order{'s have' if count != 1 else ' has'} an open delay, meaning the latest delay "
        f"has no dispatch or arrival after it: " + "; ".join(parts) + "."
    )
    warnings = []
    if uncertain:
        warnings.append(
            f"the open-delay verdict for order{'s' if len(uncertain) > 1 else ''} {', '.join(uncertain)} "
            "depends on where a dated-but-untimed spreadsheet row falls within its day"
        )
    return {"answer": answer, "citations": citer.citations, "warnings": warnings}


def _answer_event_search(events, types, include_inferred) -> dict:
    citer = _Citer()
    sentences = []
    for event_type in types:
        hits = []
        for order_no in order_numbers(events, include_inferred=include_inferred):
            timeline = build_timeline(events, order_no, include_inferred=include_inferred)
            cites = build_citations(timeline)
            matched = [i for i, e in enumerate(timeline) if event_type in (e.get("event_types") or [])]
            if matched:
                # Cite the first: "which orders had a rejection" is answered by
                # the rejection, not by the rework finishing later.
                hits.append((order_no, timeline, cites, matched[0]))
        name = TYPE_NAMES[event_type]
        if not hits:
            sentences.append(f"No order has a message tagged as {name}.")
            continue
        parts = [
            f"{order_no} {citer.cite(order_no, cites[i])}" for order_no, _, cites, i in hits
        ]
        sentences.append(
            f"{len(hits)} order{'s' if len(hits) != 1 else ''} had {name}: " + ", ".join(parts) + "."
        )
    untagged = sum(
        1 for e in events
        if not (e.get("order_numbers") or (include_inferred and e.get("inferred_order_numbers")))
        and any(t in (e.get("event_types") or []) for t in types)
    )
    if untagged:
        sentences.append(
            f"{untagged} more matching message{'s are' if untagged != 1 else ' is'} not attached to any order."
        )
    return {"answer": " ".join(sentences), "citations": citer.citations, "warnings": []}


# ---------------------------------------------------------------------------
# Model answers for a single order
# ---------------------------------------------------------------------------
def _ask_model(question: str, context: str, config: dict) -> str:
    try:
        response = httpx.post(
            f"{config['base_url']}/api/chat",
            json={
                "model": config["model"],
                "messages": [
                    {"role": "system", "content": MODEL_SYSTEM_PROMPT},
                    {"role": "user", "content": f"Messages:\n{context}\n\nQuestion: {question}"},
                ],
                "stream": False,
                "options": {"temperature": 0},
            },
            timeout=120.0,
        )
    except Exception as exc:
        raise OllamaUnavailable(f"could not reach Ollama: {exc}") from exc
    if response.status_code != 200:
        raise OllamaUnavailable(f"Ollama returned {response.status_code}: {response.text[:200]}")
    return ((response.json().get("message") or {}).get("content") or "").strip()


def check_model_answer(answer: str, timeline_length: int) -> list[str]:
    """Problems that disqualify a model answer. Empty means it may be used."""
    if not answer:
        return ["the model returned an empty answer"]
    cited = [int(n) for n in CITATION_MARKER.findall(answer)]
    if not cited:
        return ["the model's answer cited no message"]
    invalid = sorted({n for n in cited if not 1 <= n <= timeline_length})
    if invalid:
        return [f"the model cited message{'s' if len(invalid) > 1 else ''} "
                f"{', '.join(f'[{n}]' for n in invalid)}, which do not exist"]
    return []


def _model_order_answer(events, question, order_no, include_inferred) -> tuple[dict | None, list[str]]:
    timeline = build_timeline(events, order_no, include_inferred=include_inferred)
    if not timeline:
        return None, []
    config = ollama_config()
    try:
        answer = _ask_model(question, build_prompt_context(timeline), config)
    except OllamaUnavailable as exc:
        return None, [f"model unavailable, answered by rules instead ({exc})"]

    problems = check_model_answer(answer, len(timeline))
    if problems:
        return None, [f"model answer discarded: {p}" for p in problems]

    cites = build_citations(timeline)
    used = sorted({int(n) for n in CITATION_MARKER.findall(answer)})
    citations = [{**cites[n - 1], "order_no": order_no, "timeline_n": n} for n in used]
    warnings = []
    if any(c["attribution"] == ATTR_INFERRED for c in citations):
        warnings.append("the answer cites messages attached to this order by inference")
    return {
        "answer": answer,
        "citations": citations,
        "warnings": warnings,
        "model": config["model"],
        "provider": "ollama",
    }, []


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def ask(
    events: list[dict],
    question: str,
    include_inferred: bool = False,
    use_model: bool = False,
) -> dict:
    """
    Answer `question` from `events`.

    The returned dict carries the answer text with [n] markers, a `citations`
    list resolving every marker, `kind` (how the question was read), `method`
    ("rules" or "model"), and `warnings` for anything the reader should know
    before trusting it.
    """
    question = (question or "").strip()
    base = {"question": question, "include_inferred": include_inferred}
    if not question:
        return {**base, "kind": "unanswerable", "method": "rules", "orders": [],
                "answer": "Ask a question, for example: " + CAPABILITIES[0],
                "citations": [], "warnings": [], "can_answer": CAPABILITIES}

    routed = route(question, events)
    kind = routed["kind"]

    if kind == "unanswerable":
        return {**base, "kind": kind, "method": "rules", "orders": [],
                "answer": (
                    "I can't answer that from this data. I can answer questions about a "
                    "specific order number, which orders are delayed, and which orders had "
                    "a particular kind of event."
                ),
                "citations": [], "warnings": [], "can_answer": CAPABILITIES}

    warnings: list[str] = []
    if kind == "order":
        if use_model and len(routed["orders"]) == 1 and not routed["missing_orders"]:
            answered, model_warnings = _model_order_answer(
                events, question, routed["orders"][0], include_inferred
            )
            if answered is not None:
                return {**base, "kind": kind, "method": "model", "orders": routed["orders"],
                        **answered}
            warnings.extend(model_warnings)
        result = _answer_order(events, routed, include_inferred)
        orders = routed["orders"]
    elif kind == "open_delays":
        result = _answer_open_delays(events, include_inferred)
        orders = sorted({c["order_no"] for c in result["citations"]})
    else:
        result = _answer_event_search(events, routed["types"], include_inferred)
        orders = sorted({c["order_no"] for c in result["citations"]})

    if kind in ("open_delays", "event_search"):
        warnings.append(
            "event types come from keyword rules, which mislabel some messages "
            "(see the measured accuracy in the README); check each cited message before acting on it"
        )
    if use_model and kind != "order":
        warnings.append("questions across all orders are answered by rules; the model was not used")
    return {
        **base,
        "kind": kind,
        "method": "rules",
        "orders": orders,
        "answer": result["answer"],
        "citations": sorted(result["citations"], key=lambda c: c["n"]),
        "warnings": warnings + result["warnings"],
    }


def format_answer(result: dict) -> str:
    """The answer and its sources, for a terminal."""
    lines = [result["answer"]]
    if result["citations"]:
        lines.append("")
        for c in result["citations"]:
            where = ""
            ref = c.get("source_ref")
            if ref:
                where = f"  ({ref.get('file')} › {ref.get('sheet')}, row {ref.get('row')})"
            inferred = "  (inferred)" if c.get("attribution") == ATTR_INFERRED else ""
            lines.append(
                f"[{c['n']}] {c.get('timestamp_raw') or c.get('timestamp')} — {c.get('sender')}: "
                f"{c.get('text')}{where}{inferred}"
            )
    for warning in result.get("warnings") or []:
        lines.append(f"\nnote: {warning}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    import argparse

    from occuralog.excel import ExcelParser
    from occuralog.parser import WhatsAppParser

    cli = argparse.ArgumentParser(description="Ask a question about a WhatsApp export (and sheets).")
    cli.add_argument("export", help="WhatsApp .txt export")
    cli.add_argument("question")
    cli.add_argument("--sheet", action="append", default=[], help="an .xlsx or .csv to include; repeatable")
    cli.add_argument("--model", action="store_true", help="let a local Ollama model write order answers")
    args = cli.parse_args(argv)

    events = WhatsAppParser(args.export).parse()
    for sheet in args.sheet:
        events += ExcelParser(sheet).parse()
    print(format_answer(ask(events, args.question, use_model=args.model)))


if __name__ == "__main__":
    main()

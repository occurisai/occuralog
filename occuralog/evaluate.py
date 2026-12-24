"""
occuralog.evaluate
------------------
Score the parser and the attribution step against hand-labelled ground truth.

Until this existed the only figure available was the keyword-match rate — the
share of messages on which some rule fired. That says nothing about whether
the label was right. This module compares output against gold labels and
reports three things:

1. CLASSIFICATION. Per event type: precision, recall and F1 over
   (message, type) pairs. A parser "unknown" counts as predicting no type, and
   a gold message with no type (an acknowledgement, a greeting, a question with
   no new fact) counts as needing none — so a rule that fires on "ok 👍" is a
   false positive, not a free hit.

2. ATTRIBUTION. Which order a message is about.
     explicit   the regex in parser.py: is the order it finds right, and how
                many order-bearing messages does it find at all?
     heuristic  resolve.propose_order accepted unconditionally — the floor the
                model gate has to beat.
     oracle     the same proposal with a perfect yes/no gate — the ceiling a
                model gate can reach without changing the proposal.
     inferred   the actual output of resolve.annotate, when a resolved events
                file is passed in. Needs Ollama to produce; not run in CI.
   Messages whose gold attribution is marked ambiguous are left out of every
   attribution figure, and the count left out is reported.

3. OPEN DELAY. The open-delay verdict per order, computed with
   timeline.has_open_delay over the gold labels, versus over parser output.
   This is the number a user actually sees.

The labels are in tests/fixtures/*.labels.json and the guide used to make them
is docs/labelling.md. Each labelled message carries its verbatim text; if the
fixture and the labels drift apart, evaluation refuses to run rather than
scoring messages against the wrong labels.

Usage:
    python -m occuralog.evaluate                      # parser on the fixture
    python -m occuralog.evaluate --events resolved.json
    python -m occuralog.evaluate --json report.json
    python -m occuralog.evaluate --update-readme       # refresh the README table
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from occuralog.parser import WhatsAppParser
from occuralog.resolve import propose_order
from occuralog.timeline import (
    ATTR_INFERRED,
    attribution_of,
    build_timeline,
    has_open_delay,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LABELS = ROOT / "tests" / "fixtures" / "manufacturing_whatsapp_sample.labels.json"

# The event types the gold labels use. "unknown" is not one of them: it is the
# parser's way of saying it predicts nothing.
EVENT_TYPES = [
    "delivery_delay",
    "material_shortage",
    "quality_rejection",
    "dispatch_confirmation",
    "production_status",
    "payment_event",
    "safety_incident",
    "design_change",
    "vendor_event",
    "qc_inspection",
    "document_attachment",
]


class LabelMismatch(ValueError):
    """The labels do not describe the events being scored."""


def load_labels(path: str | Path = DEFAULT_LABELS) -> dict:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    for message in payload["messages"]:
        unknown = set(message["event_types"]) - set(EVENT_TYPES)
        if unknown:
            raise LabelMismatch(f"message {message['i']}: unknown event types {sorted(unknown)}")
    return payload


def check_alignment(events: list[dict], gold: list[dict]) -> None:
    """Refuse to score when message i in the events is not message i in the labels."""
    if len(events) != len(gold):
        raise LabelMismatch(f"{len(events)} events but {len(gold)} labelled messages")
    for index, (event, label) in enumerate(zip(events, gold)):
        if (event.get("text"), event.get("sender")) != (label["text"], label["sender"]):
            raise LabelMismatch(
                f"message {index} differs: events have {event.get('text')!r}, "
                f"labels have {label['text']!r}"
            )


def predicted_types(event: dict) -> set[str]:
    return {t for t in (event.get("event_types") or []) if t != "unknown"}


def _ratio(numerator: int, denominator: int) -> float | None:
    """None, not 0, when there is nothing to divide by: an undefined score is not a bad one."""
    return round(numerator / denominator, 3) if denominator else None


def _f1(precision: float | None, recall: float | None) -> float | None:
    if recall is None:
        return None  # nothing to find: undefined
    if not recall:
        return 0.0  # something to find and none found, whether or not it predicted any
    if precision is None or precision + recall == 0:
        return None
    return round(2 * precision * recall / (precision + recall), 3)


# ---------------------------------------------------------------------------
# 1. Classification
# ---------------------------------------------------------------------------
def score_classification(events: list[dict], gold: list[dict]) -> dict:
    per_type = {}
    total_tp = total_fp = total_fn = 0
    for event_type in EVENT_TYPES:
        tp = fp = fn = 0
        for event, label in zip(events, gold):
            predicted = event_type in predicted_types(event)
            actual = event_type in label["event_types"]
            tp += predicted and actual
            fp += predicted and not actual
            fn += actual and not predicted
        precision, recall = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
        per_type[event_type] = {
            "support": tp + fn,
            "true_positive": tp,
            "false_positive": fp,
            "false_negative": fn,
            "precision": precision,
            "recall": recall,
            "f1": _f1(precision, recall),
        }
        total_tp, total_fp, total_fn = total_tp + tp, total_fp + fp, total_fn + fn

    exact = sum(
        predicted_types(event) == set(label["event_types"]) for event, label in zip(events, gold)
    )
    gold_empty = [i for i, label in enumerate(gold) if not label["event_types"]]
    gold_typed = [i for i, label in enumerate(gold) if label["event_types"]]
    micro_p, micro_r = _ratio(total_tp, total_tp + total_fp), _ratio(total_tp, total_tp + total_fn)

    scored = [s["f1"] for s in per_type.values() if s["support"] and s["f1"] is not None]
    return {
        "messages": len(gold),
        "keyword_match_rate": _ratio(sum(bool(predicted_types(e)) for e in events), len(events)),
        "exact_match": _ratio(exact, len(gold)),
        "micro": {"precision": micro_p, "recall": micro_r, "f1": _f1(micro_p, micro_r)},
        "macro_f1": round(sum(scored) / len(scored), 3) if scored else None,
        "typed_left_unknown": sum(not predicted_types(events[i]) for i in gold_typed),
        "typed_messages": len(gold_typed),
        "untyped_given_a_type": sum(bool(predicted_types(events[i])) for i in gold_empty),
        "untyped_messages": len(gold_empty),
        "per_type": per_type,
    }


# ---------------------------------------------------------------------------
# 2. Attribution
# ---------------------------------------------------------------------------
def _scorable(gold: list[dict]) -> list[int]:
    return [i for i, label in enumerate(gold) if not label["order_ambiguous"]]


def _attribution_counts(predictions: dict[int, list[str]], gold: list[dict], indices: list[int]) -> dict:
    """
    Score a set of per-message order predictions.

    correct     the prediction is non-empty and every order in it is a gold order
    wrong       the prediction names an order that is not gold
    missed      gold has an order, prediction is empty
    abstained   gold has no order and prediction is empty (correctly)
    """
    correct = wrong = missed = abstained = 0
    for i in indices:
        predicted = set(predictions.get(i) or [])
        actual = set(gold[i]["orders"])
        if predicted and predicted <= actual:
            correct += 1
        elif predicted:
            wrong += 1
        elif actual:
            missed += 1
        else:
            abstained += 1
    attributed = correct + wrong
    order_bearing = sum(1 for i in indices if gold[i]["orders"])
    return {
        "messages": len(indices),
        "correct": correct,
        "wrong": wrong,
        "missed": missed,
        "correctly_unattributed": abstained,
        "precision": _ratio(correct, attributed),
        "recall": _ratio(correct, order_bearing),
        "accuracy": _ratio(correct + abstained, len(indices)),
    }


def score_attribution(events: list[dict], gold: list[dict]) -> dict:
    scorable = _scorable(gold)
    implicit = [i for i in scorable if not events[i].get("order_numbers")]

    explicit = {i: list(events[i].get("order_numbers") or []) for i in range(len(events))}

    proposals = {i: propose_order(events, i) for i in implicit}
    heuristic = {i: [p] if p else [] for i, p in proposals.items()}
    oracle = {
        i: [p] if p and p in gold[i]["orders"] else [] for i, p in proposals.items()
    }

    report = {
        "ambiguous_excluded": len(gold) - len(scorable),
        "explicit_regex": _attribution_counts(explicit, gold, scorable),
        "messages_without_explicit_order": len(implicit),
        "heuristic_accept_all": _attribution_counts(heuristic, gold, implicit),
        "oracle_gate": _attribution_counts(oracle, gold, implicit),
    }

    if any(attribution_of(e) == ATTR_INFERRED for e in events):
        inferred = {
            i: list(events[i].get("inferred_order_numbers") or [])
            if attribution_of(events[i]) == ATTR_INFERRED
            else []
            for i in implicit
        }
        report["inferred_model_gate"] = _attribution_counts(inferred, gold, implicit)
    return report


# ---------------------------------------------------------------------------
# 3. Open delay
# ---------------------------------------------------------------------------
def gold_events(gold: list[dict]) -> list[dict]:
    """The labels shaped like parser output, so timeline.py can run over them."""
    from occuralog.parser import parse_timestamp

    shaped = []
    for label in gold:
        date_str, _, time_str = label["timestamp_raw"].partition(" ")
        shaped.append(
            {
                "timestamp": parse_timestamp(date_str, time_str),
                "sender": label["sender"],
                "text": label["text"],
                "event_types": label["event_types"] or ["unknown"],
                "order_numbers": list(label["orders"]),
            }
        )
    return shaped


def score_open_delay(events: list[dict], gold: list[dict]) -> dict:
    truth_events = gold_events(gold)
    orders = sorted({o for label in gold for o in label["orders"]})

    heuristic_events = []
    for i, event in enumerate(events):
        shaped = dict(event)
        if not event.get("order_numbers"):
            proposal = propose_order(events, i)
            shaped["order_numbers"] = [proposal] if proposal else []
        heuristic_events.append(shaped)

    rows = []
    for order in orders:
        rows.append(
            {
                "order_no": order,
                "gold": has_open_delay(build_timeline(truth_events, order)),
                "explicit": has_open_delay(build_timeline(events, order)),
                "heuristic": has_open_delay(build_timeline(heuristic_events, order)),
            }
        )

    def agreement(column: str) -> dict:
        disagree = [r["order_no"] for r in rows if r[column] != r["gold"]]
        return {"agree": len(rows) - len(disagree), "orders": len(rows), "disagree_on": disagree}

    return {
        "gold_open_delays": [r["order_no"] for r in rows if r["gold"]],
        "explicit": agreement("explicit"),
        "heuristic": agreement("heuristic"),
        "per_order": rows,
    }


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def evaluate(events: list[dict], labels: dict) -> dict:
    gold = labels["messages"]
    check_alignment(events, gold)
    return {
        "labels": {
            "fixture": labels.get("fixture"),
            "labelled_by": labels.get("labelled_by"),
            "reviewed_by": labels.get("reviewed_by"),
        },
        "classification": score_classification(events, gold),
        "attribution": score_attribution(events, gold),
        "open_delay": score_open_delay(events, gold),
    }


def evaluate_fixture(labels_path: str | Path = DEFAULT_LABELS, events: list[dict] | None = None) -> dict:
    labels = load_labels(labels_path)
    if events is None:
        events = WhatsAppParser(str(ROOT / labels["fixture"])).parse()
    return evaluate(events, labels)


def _pct(value: float | None) -> str:
    return "  n/a" if value is None else f"{value * 100:5.1f}%"


def format_report(report: dict) -> str:
    c, a, d = report["classification"], report["attribution"], report["open_delay"]
    lines = []
    if not report["labels"]["reviewed_by"]:
        lines.append("NOTE: labels not yet reviewed by a person; figures are provisional.\n")

    lines.append(f"CLASSIFICATION  ({c['messages']} messages)")
    lines.append(f"  keyword-match rate      {_pct(c['keyword_match_rate'])}   (a rule fired; not accuracy)")
    lines.append(f"  exact label-set match   {_pct(c['exact_match'])}")
    m = c["micro"]
    lines.append(f"  micro P / R / F1        {_pct(m['precision'])} {_pct(m['recall'])} {_pct(m['f1'])}")
    lines.append(f"  macro F1                {_pct(c['macro_f1'])}")
    lines.append(
        f"  typed, left unknown     {c['typed_left_unknown']}/{c['typed_messages']}"
        f"    untyped, given a type  {c['untyped_given_a_type']}/{c['untyped_messages']}"
    )
    lines.append(f"\n  {'type':<24}{'n':>4}  {'prec':>6} {'recall':>6} {'f1':>6}   fp  fn")
    for name, s in c["per_type"].items():
        lines.append(
            f"  {name:<24}{s['support']:>4}  {_pct(s['precision'])} {_pct(s['recall'])} {_pct(s['f1'])}"
            f"  {s['false_positive']:>3} {s['false_negative']:>3}"
        )

    lines.append(f"\nATTRIBUTION  ({a['ambiguous_excluded']} ambiguous messages excluded)")
    lines.append(f"  {'method':<24}{'msgs':>5}  {'prec':>6} {'recall':>6} {'acc':>6}  wrong missed")
    for key, label in [
        ("explicit_regex", "explicit (regex)"),
        ("heuristic_accept_all", "heuristic, no gate"),
        ("inferred_model_gate", "heuristic + model gate"),
        ("oracle_gate", "heuristic + perfect gate"),
    ]:
        if key in a:
            s = a[key]
            lines.append(
                f"  {label:<24}{s['messages']:>5}  {_pct(s['precision'])} {_pct(s['recall'])}"
                f" {_pct(s['accuracy'])}  {s['wrong']:>5} {s['missed']:>6}"
            )
    lines.append("  (the last three are scored on messages with no explicit order number)")

    lines.append(f"\nOPEN DELAY  ({d['explicit']['orders']} orders)")
    lines.append(f"  gold open delays: {', '.join(d['gold_open_delays']) or 'none'}")
    for key, label in [("explicit", "explicit attribution"), ("heuristic", "heuristic attribution")]:
        s = d[key]
        wrong = f"  disagrees on {', '.join(s['disagree_on'])}" if s["disagree_on"] else ""
        lines.append(f"  {label:<24}{s['agree']}/{s['orders']} agree{wrong}")
    return "\n".join(lines)


README_START = "<!-- accuracy:start -->"
README_END = "<!-- accuracy:end -->"


def format_markdown(report: dict) -> str:
    """
    The headline figures as the README publishes them. tests/test_evaluate.py
    checks the README block against this, so a published number cannot go
    stale silently. Regenerate with:  python -m occuralog.evaluate --update-readme
    """
    c, a, d = report["classification"], report["attribution"], report["open_delay"]
    pct = lambda v: "n/a" if v is None else f"{v * 100:.1f}%"
    rows = [
        "| What | Figure |",
        "|---|---|",
        f"| Messages labelled | {c['messages']} |",
        f"| Keyword-match rate (a rule fired — not accuracy) | {pct(c['keyword_match_rate'])} |",
        f"| Event type: exact label-set match | {pct(c['exact_match'])} |",
        f"| Event type: micro precision / recall / F1 | {pct(c['micro']['precision'])} / "
        f"{pct(c['micro']['recall'])} / {pct(c['micro']['f1'])} |",
        f"| Messages with a real event left `unknown` | {c['typed_left_unknown']} of {c['typed_messages']} |",
        f"| Chatter given an event type anyway | {c['untyped_given_a_type']} of {c['untyped_messages']} |",
        f"| `delivery_delay` precision / recall | {pct(c['per_type']['delivery_delay']['precision'])} / "
        f"{pct(c['per_type']['delivery_delay']['recall'])} |",
        f"| Order attribution, explicit regex: precision / recall | "
        f"{pct(a['explicit_regex']['precision'])} / {pct(a['explicit_regex']['recall'])} |",
        f"| Order attribution, reply heuristic with no gate: precision | "
        f"{pct(a['heuristic_accept_all']['precision'])} |",
        f"| Open-delay verdict matches gold (explicit attribution) | "
        f"{d['explicit']['agree']} of {d['explicit']['orders']} orders |",
    ]
    return "\n".join(rows)


def update_readme(report: dict, readme: Path = ROOT / "README.md") -> bool:
    text = readme.read_text(encoding="utf-8")
    start, end = text.index(README_START) + len(README_START), text.index(README_END)
    updated = text[:start] + "\n" + format_markdown(report) + "\n" + text[end:]
    if updated != text:
        readme.write_text(updated, encoding="utf-8")
    return updated != text


def main(argv: list[str] | None = None) -> None:
    cli = argparse.ArgumentParser(description="Score occuralog against labelled ground truth.")
    cli.add_argument("--labels", default=str(DEFAULT_LABELS))
    cli.add_argument("--events", help="events JSON to score (e.g. after resolve); default: parse the fixture")
    cli.add_argument("--json", help="also write the full report here")
    cli.add_argument("--update-readme", action="store_true", help="rewrite the README accuracy table")
    args = cli.parse_args(argv)

    events = None
    if args.events:
        payload = json.loads(Path(args.events).read_text(encoding="utf-8"))
        events = payload["events"] if isinstance(payload, dict) else payload

    report = evaluate_fixture(args.labels, events)
    print(format_report(report))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.update_readme:
        print("\nREADME updated." if update_readme(report) else "\nREADME already current.")


if __name__ == "__main__":
    main()

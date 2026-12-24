"""
Tests for occuralog.evaluate.

The labels are only useful if they line up with the fixture message for
message, and the README figures are only honest if they are what the evaluator
actually computes. Both are checked here.
"""

from pathlib import Path

import pytest

from occuralog import evaluate
from occuralog.evaluate import (
    EVENT_TYPES,
    LabelMismatch,
    check_alignment,
    evaluate_fixture,
    format_markdown,
    load_labels,
    score_attribution,
    score_classification,
)
from occuralog.parser import WhatsAppParser

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def labels() -> dict:
    return load_labels()


@pytest.fixture(scope="module")
def events(labels) -> list[dict]:
    return WhatsAppParser(str(ROOT / labels["fixture"])).parse()


@pytest.fixture(scope="module")
def report() -> dict:
    return evaluate_fixture()


# ---------------------------------------------------------------------------
# The labels file
# ---------------------------------------------------------------------------
def test_every_fixture_message_is_labelled_in_order(labels, events):
    check_alignment(events, labels["messages"])
    assert [m["i"] for m in labels["messages"]] == list(range(len(events)))


def test_labels_use_only_known_event_types(labels):
    for message in labels["messages"]:
        assert set(message["event_types"]) <= set(EVENT_TYPES)
        assert "unknown" not in message["event_types"]


def test_labels_are_marked_provisional_until_reviewed(labels):
    # Flip this test when a person has reviewed the labels and set reviewed_by.
    assert labels["reviewed_by"] is None
    assert "not yet reviewed" in evaluate.format_report(evaluate_fixture())


def test_explicitly_stated_orders_are_in_the_gold_orders(labels, events):
    """
    Where the message states an order number, the gold label must include it —
    otherwise the label disagrees with the text itself.
    """
    for event, label in zip(events, labels["messages"]):
        assert set(event["order_numbers"]) <= set(label["orders"]), label["text"]


def test_misaligned_labels_are_refused(labels, events):
    shifted = labels["messages"][1:] + labels["messages"][:1]
    with pytest.raises(LabelMismatch):
        check_alignment(events, shifted)
    with pytest.raises(LabelMismatch):
        check_alignment(events[:-1], labels["messages"])


# ---------------------------------------------------------------------------
# Scoring arithmetic, on small hand-checked cases
# ---------------------------------------------------------------------------
def _gold(types, orders=(), ambiguous=False, text="x"):
    return {"text": text, "sender": "s", "timestamp_raw": "1/1/2024 9:00 AM",
            "event_types": list(types), "orders": list(orders), "order_ambiguous": ambiguous}


def test_unknown_counts_as_predicting_nothing():
    events = [{"event_types": ["unknown"]}, {"event_types": ["unknown"]}]
    gold = [_gold([]), _gold(["delivery_delay"])]
    scored = score_classification(events, gold)
    assert scored["exact_match"] == 0.5
    assert scored["per_type"]["delivery_delay"]["false_negative"] == 1
    assert scored["typed_left_unknown"] == 1
    assert scored["untyped_given_a_type"] == 0


def test_a_rule_firing_on_chatter_is_a_false_positive():
    events = [{"event_types": ["delivery_delay"]}]
    scored = score_classification(events, [_gold([])])
    delay = scored["per_type"]["delivery_delay"]
    assert (delay["false_positive"], delay["precision"]) == (1, 0.0)
    assert delay["recall"] is None  # nothing to recall: undefined, not zero
    assert scored["untyped_given_a_type"] == 1


def test_attribution_scores_and_ambiguous_exclusion():
    events = [
        {"text": "a", "order_numbers": ["100"]},
        {"text": "b", "order_numbers": []},   # reply: heuristic proposes 100, right
        {"text": "c", "order_numbers": []},   # chatter: heuristic proposes 100, wrong
        {"text": "d", "order_numbers": []},   # ambiguous: excluded
    ]
    gold = [_gold([], ["100"]), _gold([], ["100"]), _gold([]), _gold([], [], ambiguous=True)]
    scored = score_attribution(events, gold)
    assert scored["ambiguous_excluded"] == 1
    heuristic = scored["heuristic_accept_all"]
    assert (heuristic["correct"], heuristic["wrong"], heuristic["missed"]) == (1, 1, 0)
    oracle = scored["oracle_gate"]
    assert (oracle["correct"], oracle["wrong"], oracle["correctly_unattributed"]) == (1, 0, 1)
    explicit = scored["explicit_regex"]
    assert (explicit["correct"], explicit["missed"], explicit["recall"]) == (1, 1, 0.5)


def test_model_gate_is_scored_when_events_carry_inferences():
    events = [
        {"text": "a", "order_numbers": ["100"], "attribution": "explicit"},
        {"text": "b", "order_numbers": [], "attribution": "inferred", "inferred_order_numbers": ["100"]},
        {"text": "c", "order_numbers": [], "attribution": "unattributed", "inferred_order_numbers": []},
    ]
    gold = [_gold([], ["100"]), _gold([], ["100"]), _gold([])]
    gate = score_attribution(events, gold)["inferred_model_gate"]
    assert (gate["correct"], gate["wrong"], gate["correctly_unattributed"]) == (1, 0, 1)


# ---------------------------------------------------------------------------
# The fixture report
# ---------------------------------------------------------------------------
def test_open_delay_is_compared_on_every_gold_order(report, labels):
    gold_orders = {o for m in labels["messages"] for o in m["orders"]}
    assert {row["order_no"] for row in report["open_delay"]["per_order"]} == gold_orders


def test_keyword_match_rate_is_reported_apart_from_accuracy(report, events):
    matched = sum(1 for e in events if e["classified"])
    assert report["classification"]["keyword_match_rate"] == round(matched / len(events), 3)


def test_readme_accuracy_table_matches_the_evaluator(report):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index(evaluate.README_START) + len(evaluate.README_START)
    end = readme.index(evaluate.README_END)
    assert readme[start:end].strip() == format_markdown(report), (
        "README accuracy table is stale; run: python -m occuralog.evaluate --update-readme"
    )


def test_landing_page_figures_match_the_evaluator(report):
    """index.html quotes two figures in prose; they must be the computed ones."""
    page = " ".join((ROOT / "index.html").read_text(encoding="utf-8").split())
    exact = report["classification"]["exact_match"] * 100
    delay = report["classification"]["per_type"]["delivery_delay"]["precision"] * 100
    recall = report["classification"]["per_type"]["delivery_delay"]["recall"] * 100
    assert f"{exact:.1f}% of messages get exactly the right set" in page
    assert f"delay rule is at {delay:.1f}% precision and {recall:.1f}% recall" in page


def test_a_type_the_parser_never_finds_scores_zero_in_macro_f1():
    events = [{"event_types": ["delivery_delay"]}, {"event_types": ["unknown"]}]
    gold = [_gold(["delivery_delay"]), _gold(["safety_incident"])]
    scored = score_classification(events, gold)
    assert scored["per_type"]["safety_incident"]["f1"] == 0.0
    assert scored["macro_f1"] == 0.5

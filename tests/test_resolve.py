"""
Tests for occuralog.resolve.

The model is not called here. What is tested is the deterministic half — the
heuristic proposal, the coercion of a model answer, and the rule that an
unparseable or negative answer never produces an attribution.
"""

import pytest

from occuralog import resolve


def ev(text, order=None, sender="Tester"):
    return {
        "timestamp": "2024-01-01T09:00:00",
        "sender": sender,
        "text": text,
        "event_types": ["unknown"],
        "order_numbers": [order] if order else [],
    }


class TestHeuristicProposal:
    def test_proposes_the_most_recent_explicit_order(self):
        events = [ev("about 100", "100"), ev("about 200", "200"), ev("theek hai")]
        assert resolve.propose_order(events, 2) == "200"

    def test_proposes_nothing_when_no_order_precedes(self):
        assert resolve.propose_order([ev("hello"), ev("theek hai")], 1) is None

    def test_does_not_reach_past_the_candidate_window(self):
        events = [ev("about 100", "100")] + [ev("filler")] * (resolve.CANDIDATE_WINDOW + 2)
        assert resolve.propose_order(events, len(events) - 1) is None

    def test_reaches_within_the_candidate_window(self):
        events = [ev("about 100", "100")] + [ev("filler")] * 3
        assert resolve.propose_order(events, len(events) - 1) == "100"

    def test_is_deterministic(self):
        events = [ev("about 100", "100"), ev("about 200", "200"), ev("reply")]
        assert {resolve.propose_order(events, 2) for _ in range(5)} == {"200"}


class TestAnswerCoercion:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            (True, True), (False, False),
            ("true", True), ("yes", True), ("1", True),
            ("false", False), ("no", False), ("", False),
        ],
    )
    def test_boolean_forms(self, raw, expected):
        accepted, _, _ = resolve._coerce({"about_this_order": raw})
        assert accepted is expected

    def test_missing_answer_is_a_refusal(self):
        accepted, _, _ = resolve._coerce({})
        assert accepted is False

    @pytest.mark.parametrize("value, expected", [(1.5, 1.0), (-2, 0.0), ("x", 0.0), (0.4, 0.4)])
    def test_confidence_is_clamped(self, value, expected):
        _, confidence, _ = resolve._coerce({"about_this_order": True, "confidence": value})
        assert confidence == expected


class TestResolveEvent:
    def test_no_proposal_means_unattributed_without_calling_the_model(self, monkeypatch):
        def explode(*a, **k):
            raise AssertionError("the model must not be called with no proposal")
        monkeypatch.setattr(resolve, "_ask", explode)

        out = resolve.resolve_event([ev("hello"), ev("theek hai")], 1, {"model": "m"})
        assert out["attribution"] == resolve.ATTRIBUTION_NONE
        assert out["inferred_order_numbers"] == []
        assert out["inference"]["proposed_order"] is None

    def test_a_rejected_proposal_produces_no_attribution(self, monkeypatch):
        monkeypatch.setattr(
            resolve, "_ask",
            lambda *a, **k: {"about_this_order": False, "confidence": 0.9, "reason": "holiday notice"},
        )
        events = [ev("about 100", "100"), ev("Eid mubarak sab ko")]
        out = resolve.resolve_event(events, 1, {"model": "m"})
        assert out["attribution"] == resolve.ATTRIBUTION_NONE
        assert out["inferred_order_numbers"] == []
        # the proposal is still recorded, so a rejection can be reviewed
        assert out["inference"]["proposed_order"] == "100"
        assert out["inference"]["resolved"] is False

    def test_an_accepted_proposal_attributes_to_the_heuristic_order(self, monkeypatch):
        monkeypatch.setattr(
            resolve, "_ask",
            lambda *a, **k: {"about_this_order": True, "confidence": 0.8, "reason": "reply in thread"},
        )
        events = [ev("about 100", "100"), ev("theek hai")]
        out = resolve.resolve_event(events, 1, {"model": "m"})
        assert out["attribution"] == resolve.ATTRIBUTION_INFERRED
        assert out["inferred_order_numbers"] == ["100"]
        assert out["inference"]["self_reported_confidence"] == 0.8

    def test_the_model_cannot_invent_a_different_order(self, monkeypatch):
        """
        The model only says yes or no. The order comes from the heuristic, so
        there is no path by which a model answer introduces an order number.
        """
        monkeypatch.setattr(
            resolve, "_ask",
            lambda *a, **k: {"about_this_order": True, "order": "9999", "confidence": 1.0},
        )
        events = [ev("about 100", "100"), ev("theek hai")]
        out = resolve.resolve_event(events, 1, {"model": "m"})
        assert out["inferred_order_numbers"] == ["100"]


class TestAnnotate:
    def test_explicit_events_are_never_sent_to_the_model(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            resolve, "_ask",
            lambda *a, **k: calls.append(1) or {"about_this_order": True, "confidence": 1.0},
        )
        events = [ev("about 100", "100"), ev("about 200", "200"), ev("theek hai")]
        stats = resolve.annotate(events, max_workers=1)

        assert len(calls) == 1, "only the unattributed message should be judged"
        assert stats["explicit"] == 2
        assert stats["considered"] == 1
        assert events[0]["attribution"] == resolve.ATTRIBUTION_EXPLICIT
        assert events[0]["inferred_order_numbers"] == []

    def test_stats_account_for_every_event(self, monkeypatch):
        monkeypatch.setattr(
            resolve, "_ask", lambda *a, **k: {"about_this_order": False, "confidence": 0.5}
        )
        events = [ev("about 100", "100"), ev("chatter"), ev("more chatter")]
        stats = resolve.annotate(events, max_workers=1)
        assert stats["explicit"] + stats["inferred"] + stats["unattributed"] == len(events)
        assert stats["proposals_rejected_by_model"] == 2

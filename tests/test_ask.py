"""
Tests for occuralog.ask.

The property that matters most: every [n] in an answer resolves to a real
message, carried verbatim in `citations`. It is checked on every answer these
tests produce, not just in one test.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from occuralog import ask as ask_module
from occuralog.api import app
from occuralog.ask import ask, check_model_answer, route
from occuralog.excel import ExcelParser
from occuralog.parser import WhatsAppParser
from occuralog.resolve import OllamaUnavailable
from occuralog.timeline import build_timeline

FIXTURES = Path(__file__).parent / "fixtures"
CHAT = FIXTURES / "manufacturing_whatsapp_sample.txt"
TRACKER = FIXTURES / "order_tracker.xlsx"


@pytest.fixture(scope="module")
def events():
    return WhatsAppParser(str(CHAT)).parse()


@pytest.fixture(scope="module")
def events_with_sheet(events):
    return events + ExcelParser(str(TRACKER)).parse()


def assert_citations_resolve(result, events):
    """Every marker has a citation, every citation is used, and each is verbatim."""
    markers = {int(n) for n in re.findall(r"\[(\d+)\]", result["answer"])}
    numbers = [c["n"] for c in result["citations"]]
    assert markers == set(numbers), (markers, numbers)
    assert numbers == sorted(numbers)
    texts = {e["text"] for e in events}
    for citation in result["citations"]:
        assert citation["text"] in texts


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------
class TestRoute:
    @pytest.mark.parametrize(
        "question, kind",
        [
            ("where is order 4821?", "order"),
            ("4821 ka kya scene hai", "order"),
            ("order #3500 dispatch hua?", "order"),
            ("which orders are delayed?", "open_delays"),
            ("kaun se orders delayed hain", "open_delays"),
            ("what is stuck right now", "open_delays"),
            ("which orders ever had delays", "event_search"),
            ("which orders had quality rejections?", "event_search"),
            ("koi safety incident hua?", "event_search"),
            ("what's the weather", "unanswerable"),
            ("hello", "unanswerable"),
        ],
    )
    def test_kinds(self, events, question, kind):
        assert route(question, events)["kind"] == kind

    def test_order_numbers_not_in_the_data_are_reported_missing(self, events):
        routed = route("compare order 4821 and order #9999", events)
        assert (routed["orders"], routed["missing_orders"]) == (["4821"], ["9999"])

    @pytest.mark.parametrize(
        "question, kind",
        [
            ("what happened to 4821 in 2025", "order"),
            ("which orders were delayed in 2025?", "event_search"),
            ("orders delayed for more than 100 days?", "open_delays"),
        ],
    )
    def test_a_plain_number_is_not_an_order(self, events, question, kind):
        routed = route(question, events)
        assert routed["kind"] == kind
        assert routed.get("missing_orders", []) == []
        # Called an order, it is said not to be in the data.
        assert route("order 2025?", events)["missing_orders"] == ["2025"]

    @pytest.mark.parametrize(
        "question, kind",
        [
            ("kaun se orders mein delay hua tha?", "event_search"),
            ("kaun se orders abhi delay hain jo pehle bhi hue?", "open_delays"),
        ],
    )
    def test_tense(self, events, question, kind):
        assert route(question, events)["kind"] == kind

    def test_late_delivery_is_a_delay_not_a_dispatch_search(self, events):
        assert route("which orders had a late delivery?", events)["types"] == ["delivery_delay"]

    def test_short_is_not_shortage(self, events):
        assert route("short summary of 4821", events)["types"] == []

    def test_short_words_do_not_match_inside_longer_ones(self, events):
        # "late" must not fire on "plate", "rate" on "separate".
        assert route("which plate sizes are separate", events)["kind"] == "unanswerable"


# ---------------------------------------------------------------------------
# Rules answers
# ---------------------------------------------------------------------------
class TestOrderAnswers:
    def test_open_delay_is_stated_and_cited(self, events):
        result = ask(events, "where is order 4821?")
        assert (result["kind"], result["method"], result["orders"]) == ("order", "rules", ["4821"])
        assert "open delay" in result["answer"]
        assert "truck nahi aaya" in result["citations"][0]["text"]
        assert_citations_resolve(result, events)

    def test_markers_match_the_order_timeline_numbering(self, events):
        result = ask(events, "where is order 3500?")
        timeline = build_timeline(events, "3500")
        for citation in result["citations"]:
            assert citation["text"] == timeline[citation["n"] - 1]["text"]

    def test_a_sheet_row_can_close_the_delay_and_is_cited_as_a_row(self, events_with_sheet):
        result = ask(events_with_sheet, "where is order 4821?")
        assert "no delay is open" in result["answer"]
        rows = [c for c in result["citations"] if c["source"] == "excel"]
        assert rows and rows[-1]["source_ref"]["row"] == 10
        assert_citations_resolve(result, events_with_sheet)

    def test_asked_about_event_types_are_answered_from_the_order(self, events):
        result = ask(events, "order 5600 ka payment kab aayega?")
        assert "payment event appears in 1 message" in result["answer"]
        assert_citations_resolve(result, events)

    def test_a_single_message_order_reads_naturally(self, events):
        answer = ask(events, "order 5600?")["answer"]
        assert "has 1 message, on" in answer and " to " not in answer.split(".")[0]

    def test_no_message_is_quoted_twice(self, events):
        answer = ask(events, "order 5600 payment?")["answer"]
        assert answer.count("client ne final payment rok li hai") == 1

    def test_an_order_not_in_the_data_is_said_so(self, events):
        result = ask(events, "where is order 9999?")
        assert result["answer"] == "Order 9999 does not appear in this data."
        assert result["citations"] == []

    def test_inferred_messages_are_mentioned_but_not_used_by_default(self, events):
        annotated = [dict(e) for e in events]
        reply = next(e for e in annotated if e["text"] == "aa gaya bhai. unloading ho rahi hai")
        reply.update(attribution="inferred", inferred_order_numbers=["3201"])

        result = ask(annotated, "order 3201?")
        assert "1 more message was attached to this order by inference" in result["answer"]
        assert all(c["attribution"] == "explicit" for c in result["citations"])

        included = ask(annotated, "order 3201?", include_inferred=True)
        assert any(c["attribution"] == "inferred" for c in included["citations"])
        assert_citations_resolve(included, annotated)


class TestFleetAnswers:
    def test_open_delays_lists_exactly_the_timeline_verdicts(self, events):
        from occuralog.timeline import has_open_delay, order_numbers

        expected = {o for o in order_numbers(events) if has_open_delay(build_timeline(events, o))}
        result = ask(events, "which orders are delayed?")
        assert set(result["orders"]) == expected
        assert result["warnings"], "fleet answers must carry the keyword-rule warning"
        assert_citations_resolve(result, events)

    def test_no_open_delays_is_answered_plainly(self, events):
        dispatched = [dict(e) for e in events] + [
            {"timestamp": "2027-01-01T00:00:00", "sender": "x", "text": f"order {o} dispatch",
             "event_types": ["dispatch_confirmation"], "order_numbers": [o]}
            for o in ("3201", "4001", "4300", "4821")
        ]
        result = ask(dispatched, "which orders are delayed?")
        assert result["answer"].startswith("No order has an open delay")

    def test_event_search_cites_the_first_matching_message_per_order(self, events):
        result = ask(events, "which orders had safety incidents?")
        assert result["orders"] == ["5100"]
        assert "accident" in result["citations"][0]["text"]
        assert_citations_resolve(result, events)

    def test_unanswerable_says_what_it_can_answer(self, events):
        result = ask(events, "what's the weather")
        assert result["kind"] == "unanswerable" and result["citations"] == []
        assert result["can_answer"]

    def test_empty_question(self, events):
        assert ask(events, "   ")["kind"] == "unanswerable"


# ---------------------------------------------------------------------------
# Model answers: checked before they are used
# ---------------------------------------------------------------------------
class TestUncertainOrdering:
    def _events(self, row_text):
        return [
            {"timestamp": "2025-11-11T15:00:00", "sender": "a", "text": "order 4821 truck late",
             "event_types": ["delivery_delay"], "order_numbers": ["4821"]},
            {"timestamp": "2025-11-11T00:00:00", "timestamp_precision": "date", "sender": "sheet",
             "text": row_text, "event_types": ["dispatch_confirmation"], "order_numbers": ["4821"],
             "source": "excel", "source_ref": {"file": "f.xlsx", "sheet": "S", "row": 2}},
        ]

    def test_same_day_untimed_row_is_flagged_not_decided(self):
        events = self._events("Order: 4821; Status: Delivered")
        single = ask(events, "where is order 4821?")
        assert "depends on the order of same-day entries" in single["answer"]
        fleet = ask(events, "which orders are delayed?")
        assert any("4821" in w and "untimed" in w for w in fleet["warnings"])
        from occuralog.timeline import order_detail
        assert order_detail(events, "4821")["open_delay_uncertain"] is True

    def test_timed_entries_are_not_flagged(self):
        events = self._events("Order: 4821; Status: Delivered")
        events[1].update(timestamp="2025-11-11T16:00:00", timestamp_precision="datetime")
        assert "same-day" not in ask(events, "where is order 4821?")["answer"]

    def test_delay_answers_include_orders_known_only_by_inference(self):
        events = [
            {"timestamp": "2025-01-01T09:00:00", "sender": "a", "text": "truck nahi aaya",
             "event_types": ["delivery_delay"], "order_numbers": [],
             "attribution": "inferred", "inferred_order_numbers": ["7777"]},
        ]
        single = ask(events, "where is order 7777?", include_inferred=True)
        fleet = ask(events, "which orders are delayed?", include_inferred=True)
        assert "open delay" in single["answer"] and fleet["orders"] == ["7777"]


class TestModelAnswers:
    @pytest.mark.parametrize(
        "answer, ok",
        [
            ("The truck broke down [1]. It is on its way [2].", True),
            ("The truck broke down.", False),
            ("The truck broke down [7].", False),
            ("Nothing [0].", False),
            ("", False),
        ],
    )
    def test_check(self, answer, ok):
        assert (check_model_answer(answer, timeline_length=2) == []) is ok

    def test_a_valid_model_answer_is_used_with_its_citations(self, events, monkeypatch):
        monkeypatch.setattr(
            ask_module, "_ask_model",
            lambda q, ctx, cfg: "The truck had not arrived [1]; work would stop [2].",
        )
        result = ask(events, "where is order 4821?", use_model=True)
        assert (result["method"], result["provider"]) == ("model", "ollama")
        assert [c["n"] for c in result["citations"]] == [1, 2]
        assert_citations_resolve(result, events)

    def test_an_answer_citing_a_missing_message_is_discarded(self, events, monkeypatch):
        monkeypatch.setattr(ask_module, "_ask_model", lambda q, ctx, cfg: "It was dispatched [9].")
        result = ask(events, "where is order 4821?", use_model=True)
        assert result["method"] == "rules"
        assert any("[9], which do not exist" in w for w in result["warnings"])
        assert "[9]" not in result["answer"]

    def test_an_uncited_answer_is_discarded(self, events, monkeypatch):
        monkeypatch.setattr(ask_module, "_ask_model", lambda q, ctx, cfg: "It is fine, don't worry.")
        result = ask(events, "where is order 4821?", use_model=True)
        assert result["method"] == "rules"
        assert any("cited no message" in w for w in result["warnings"])

    def test_model_unavailable_falls_back_to_rules(self, events, monkeypatch):
        def down(q, ctx, cfg):
            raise OllamaUnavailable("connection refused")

        monkeypatch.setattr(ask_module, "_ask_model", down)
        result = ask(events, "where is order 4821?", use_model=True)
        assert result["method"] == "rules"
        assert any("model unavailable" in w for w in result["warnings"])

    def test_fleet_questions_never_reach_the_model(self, events, monkeypatch):
        def explode(*args):
            raise AssertionError("model called for a fleet question")

        monkeypatch.setattr(ask_module, "_ask_model", explode)
        result = ask(events, "which orders are delayed?", use_model=True)
        assert result["method"] == "rules"


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def test_ask_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("OCCURALOG_DATA_DIR", str(tmp_path / "sessions"))
    client = TestClient(app)
    with CHAT.open("rb") as fh:
        session_id = client.post("/sessions", files={"file": ("chat.txt", fh)}).json()["session_id"]

    response = client.post(f"/sessions/{session_id}/ask", json={"question": "where is order 4821?"})
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "order" and body["session_id"] == session_id
    assert body["citations"][0]["n"] == 1

    assert client.post(f"/sessions/{'0' * 32}/ask", json={"question": "x"}).status_code == 404
    assert client.post(f"/sessions/{session_id}/ask", json={"question": "x" * 501}).status_code == 422

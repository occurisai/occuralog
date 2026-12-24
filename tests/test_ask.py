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
        routed = route("compare 4821 and 9999", events)
        assert (routed["orders"], routed["missing_orders"]) == (["4821"], ["9999"])

    def test_a_year_beside_an_order_is_not_reported_as_a_missing_order(self, events):
        routed = route("what happened to 4821 in 2025", events)
        assert routed["orders"] == ["4821"] and routed["missing_orders"] == []
        # Alone, it is still said not to be an order in the data.
        assert route("order 2025?", events)["missing_orders"] == ["2025"]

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

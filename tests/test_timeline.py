"""
Tests for occuralog.timeline.

Two groups:
  1. Unit tests over hand-built event lists, where the expected answer is
     obvious by inspection — these pin the open-delay rule.
  2. Tests against the real synthetic fixture, so the rule is also exercised on
     the messy input it will actually see.
"""

from pathlib import Path

import pytest

from occuralog.parser import WhatsAppParser, classify
from occuralog.timeline import (
    build_citations,
    build_prompt_context,
    build_timeline,
    has_open_delay,
    list_orders,
    order_detail,
    order_numbers,
    summarise_order,
)

FIXTURE = Path(__file__).parent / "fixtures" / "manufacturing_whatsapp_sample.txt"


def ev(timestamp, types, order="100", sender="Tester", text="msg"):
    """Build one event dict of the shape parser.parse() emits."""
    return {
        "timestamp": timestamp,
        "timestamp_raw": timestamp,
        "sender": sender,
        "text": text,
        "event_types": list(types),
        "order_numbers": [order] if order else [],
        "classified": types != ["unknown"],
        "source": "whatsapp_export",
    }


@pytest.fixture(scope="module")
def real_events():
    return WhatsAppParser(str(FIXTURE)).parse()


# ---------------------------------------------------------------------------
# The open-delay rule
# ---------------------------------------------------------------------------
class TestOpenDelay:
    def test_no_events_is_not_an_open_delay(self):
        assert has_open_delay([]) is False

    def test_no_delay_event_is_not_an_open_delay(self):
        timeline = [
            ev("2024-01-01T09:00:00", ["production_status"]),
            ev("2024-01-02T09:00:00", ["dispatch_confirmation"]),
        ]
        assert has_open_delay(timeline) is False

    def test_delay_with_no_dispatch_is_open(self):
        timeline = [ev("2024-01-01T09:00:00", ["delivery_delay"])]
        assert has_open_delay(timeline) is True

    def test_dispatch_after_delay_closes_it(self):
        timeline = [
            ev("2024-01-01T09:00:00", ["delivery_delay"]),
            ev("2024-01-02T09:00:00", ["dispatch_confirmation"]),
        ]
        assert has_open_delay(timeline) is False

    def test_dispatch_before_delay_does_not_close_it(self):
        timeline = [
            ev("2024-01-01T09:00:00", ["dispatch_confirmation"]),
            ev("2024-01-02T09:00:00", ["delivery_delay"]),
        ]
        assert has_open_delay(timeline) is True

    def test_a_payment_does_not_close_a_delay(self):
        """The rule the brief calls out explicitly: only a dispatch closes a delay."""
        timeline = [
            ev("2024-01-01T09:00:00", ["delivery_delay"]),
            ev("2024-01-02T09:00:00", ["payment_event"]),
        ]
        assert has_open_delay(timeline) is True

    @pytest.mark.parametrize(
        "closer",
        ["payment_event", "production_status", "qc_inspection", "vendor_event", "unknown"],
    )
    def test_only_dispatch_closes_a_delay(self, closer):
        timeline = [
            ev("2024-01-01T09:00:00", ["delivery_delay"]),
            ev("2024-01-02T09:00:00", [closer]),
        ]
        assert has_open_delay(timeline) is True

    def test_second_delay_after_dispatch_reopens(self):
        timeline = [
            ev("2024-01-01T09:00:00", ["delivery_delay"]),
            ev("2024-01-02T09:00:00", ["dispatch_confirmation"]),
            ev("2024-01-03T09:00:00", ["delivery_delay"]),
        ]
        assert has_open_delay(timeline) is True

    def test_delay_and_dispatch_in_same_message_closes(self):
        """A message carrying both types is one point in time; dispatch wins."""
        timeline = [ev("2024-01-01T09:00:00", ["delivery_delay", "dispatch_confirmation"])]
        assert has_open_delay(timeline) is False


# ---------------------------------------------------------------------------
# Timeline assembly
# ---------------------------------------------------------------------------
class TestBuildTimeline:
    def test_filters_to_the_requested_order(self):
        events = [
            ev("2024-01-01T09:00:00", ["delivery_delay"], order="100"),
            ev("2024-01-02T09:00:00", ["delivery_delay"], order="200"),
        ]
        timeline = build_timeline(events, "100")
        assert len(timeline) == 1
        assert timeline[0]["order_numbers"] == ["100"]

    def test_sorts_oldest_first_regardless_of_input_order(self):
        events = [
            ev("2024-03-01T09:00:00", ["production_status"], text="third"),
            ev("2024-01-01T09:00:00", ["production_status"], text="first"),
            ev("2024-02-01T09:00:00", ["production_status"], text="second"),
        ]
        assert [e["text"] for e in build_timeline(events, "100")] == ["first", "second", "third"]

    def test_accepts_an_int_order_number(self):
        events = [ev("2024-01-01T09:00:00", ["production_status"], order="100")]
        assert len(build_timeline(events, 100)) == 1

    def test_unattributed_events_are_excluded(self):
        events = [ev("2024-01-01T09:00:00", ["delivery_delay"], order=None)]
        assert build_timeline(events, "100") == []

    def test_unparseable_timestamps_sort_last_without_crashing(self):
        events = [
            ev(None, ["production_status"], text="no timestamp"),
            ev("2024-01-01T09:00:00", ["production_status"], text="has timestamp"),
        ]
        assert [e["text"] for e in build_timeline(events, "100")] == [
            "has timestamp",
            "no timestamp",
        ]

    def test_an_event_on_two_orders_appears_in_both(self):
        event = ev("2024-01-01T09:00:00", ["delivery_delay"])
        event["order_numbers"] = ["100", "200"]
        assert len(build_timeline([event], "100")) == 1
        assert len(build_timeline([event], "200")) == 1


# ---------------------------------------------------------------------------
# Order listing and summaries
# ---------------------------------------------------------------------------
class TestListOrders:
    def test_orders_are_listed_most_recent_activity_first(self):
        events = [
            ev("2024-01-01T09:00:00", ["production_status"], order="100"),
            ev("2024-05-01T09:00:00", ["production_status"], order="200"),
            ev("2024-03-01T09:00:00", ["production_status"], order="300"),
        ]
        assert [o["order_no"] for o in list_orders(events)] == ["200", "300", "100"]

    def test_summary_counts_only_that_order_s_events(self):
        events = [
            ev("2024-01-01T09:00:00", ["production_status"], order="100"),
            ev("2024-01-02T09:00:00", ["production_status"], order="100"),
            ev("2024-01-03T09:00:00", ["production_status"], order="200"),
        ]
        assert summarise_order(events, "100")["event_count"] == 2

    def test_last_activity_is_absent_not_invented_when_unknown(self):
        events = [ev(None, ["production_status"], order="100")]
        assert summarise_order(events, "100")["last_activity"] is None

    def test_order_numbers_are_distinct_and_sorted(self):
        events = [
            ev("2024-01-01T09:00:00", ["production_status"], order="200"),
            ev("2024-01-02T09:00:00", ["production_status"], order="100"),
            ev("2024-01-03T09:00:00", ["production_status"], order="100"),
        ]
        assert order_numbers(events) == ["100", "200"]


# ---------------------------------------------------------------------------
# Citations — the contract that makes an answer checkable
# ---------------------------------------------------------------------------
class TestCitations:
    def test_citations_are_one_based_and_aligned_to_the_timeline(self):
        timeline = [
            ev("2024-01-01T09:00:00", ["production_status"], sender="Ali", text="first"),
            ev("2024-01-02T09:00:00", ["delivery_delay"], sender="Sara", text="second"),
        ]
        citations = build_citations(timeline)
        assert [c["n"] for c in citations] == [1, 2]
        assert citations[1]["sender"] == "Sara"
        assert citations[1]["text"] == "second"

    def test_citation_text_is_verbatim(self):
        text = "truck breakdown ho gaya, order 4821 late hoga"
        timeline = [ev("2024-01-01T09:00:00", ["delivery_delay"], text=text)]
        assert build_citations(timeline)[0]["text"] == text

    def test_citation_n_resolves_to_the_same_row_as_prompt_context(self):
        timeline = build_timeline(
            [
                ev("2024-01-01T09:00:00", ["production_status"], text="alpha"),
                ev("2024-01-02T09:00:00", ["delivery_delay"], text="bravo"),
                ev("2024-01-03T09:00:00", ["dispatch_confirmation"], text="charlie"),
            ],
            "100",
        )
        citations = build_citations(timeline)
        context_lines = build_prompt_context(timeline).splitlines()

        # Every marker in the prompt context must quote its citation's text.
        for citation, line in zip(citations, context_lines):
            assert line.startswith(f"[{citation['n']}]")
            assert citation["text"] in line

    def test_empty_timeline_yields_no_citations(self):
        assert build_citations([]) == []
        assert build_prompt_context([]) == ""


# ---------------------------------------------------------------------------
# The `accident` keyword fix
# ---------------------------------------------------------------------------
class TestAccidentIsNotADelay:
    def test_workplace_accident_is_not_classified_as_a_delivery_delay(self):
        text = "order 5100 — floor pe ek accident ho gaya. chhoti injury hai."
        types = classify(text)
        assert "safety_incident" in types
        assert "delivery_delay" not in types

    def test_vehicle_breakdown_is_still_a_delay(self):
        assert "delivery_delay" in classify("truck ka breakdown ho gaya, material late")

    def test_order_5100_has_no_open_delay_in_the_fixture(self, real_events):
        """
        The regression this fix exists for: order 5100 is a workplace injury.
        Before the fix it flagged as a delayed order.
        """
        timeline = build_timeline(real_events, "5100")
        assert timeline, "order 5100 should exist in the fixture"
        assert not any("delivery_delay" in e["event_types"] for e in timeline)
        assert has_open_delay(timeline) is False


# ---------------------------------------------------------------------------
# Against the real synthetic fixture
# ---------------------------------------------------------------------------
class TestAgainstFixture:
    def test_fixture_parses(self, real_events):
        assert len(real_events) > 0

    def test_every_order_summarises_without_error(self, real_events):
        orders = list_orders(real_events)
        assert len(orders) == len(order_numbers(real_events))
        for order in orders:
            assert order["event_count"] > 0
            assert isinstance(order["open_delay"], bool)

    def test_open_delay_agrees_with_a_direct_reading_of_each_timeline(self, real_events):
        """
        Recompute the rule independently, from the raw event list, and require
        the module to agree on every order in the fixture.
        """
        for order_no in order_numbers(real_events):
            timeline = build_timeline(real_events, order_no)
            types_in_order = [e["event_types"] for e in timeline]

            last_delay = max(
                (i for i, t in enumerate(types_in_order) if "delivery_delay" in t),
                default=None,
            )
            last_dispatch = max(
                (i for i, t in enumerate(types_in_order) if "dispatch_confirmation" in t),
                default=None,
            )
            if last_delay is None:
                expected = False
            elif last_dispatch is None:
                expected = True
            else:
                expected = last_dispatch < last_delay

            assert has_open_delay(timeline) is expected, f"order {order_no}"

    def test_order_detail_is_internally_consistent(self, real_events):
        for order_no in order_numbers(real_events):
            detail = order_detail(real_events, order_no)
            assert len(detail["citations"]) == len(detail["timeline"])
            assert detail["event_count"] == len(detail["timeline"])
            if detail["timeline"]:
                assert detail["prompt_context"].startswith("[1] ")

    def test_timelines_are_chronological(self, real_events):
        for order_no in order_numbers(real_events):
            stamps = [e["timestamp"] for e in build_timeline(real_events, order_no) if e["timestamp"]]
            assert stamps == sorted(stamps), f"order {order_no}"

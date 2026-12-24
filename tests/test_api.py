"""
Tests for occuralog.api and occuralog.store.

Every test runs against a temporary OCCURALOG_DATA_DIR, so nothing here reads
or writes a real session store. The fixture export is the real synthetic
fixture, ingested through the actual upload endpoint.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from occuralog import store
from occuralog.api import app
from occuralog.timeline import build_timeline, has_open_delay

FIXTURE = Path(__file__).parent / "fixtures" / "manufacturing_whatsapp_sample.txt"


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """Point the store at a temp directory for the duration of each test."""
    monkeypatch.setenv("OCCURALOG_DATA_DIR", str(tmp_path / "sessions"))
    yield


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def session_id(client):
    """Ingest the real fixture and return the new session id."""
    with FIXTURE.open("rb") as fh:
        response = client.post(
            "/sessions", files={"file": ("sample.txt", fh, "text/plain")}
        )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------
class TestIngest:
    def test_ingesting_the_fixture_creates_a_session(self, client):
        with FIXTURE.open("rb") as fh:
            response = client.post(
                "/sessions", files={"file": ("sample.txt", fh, "text/plain")}
            )
        assert response.status_code == 201
        body = response.json()
        assert len(body["session_id"]) == 32
        assert body["original_filename"] == "sample.txt"
        assert body["event_count"] > 0
        assert body["stats"]["total_messages"] == body["event_count"]

    def test_the_source_export_is_kept_verbatim(self, session_id):
        stored = (store.data_dir() / session_id / "export.txt").read_text(encoding="utf-8")
        assert stored == FIXTURE.read_text(encoding="utf-8")

    def test_a_file_with_no_messages_is_rejected_not_stored_empty(self, client):
        response = client.post(
            "/sessions",
            files={"file": ("notes.txt", b"just some notes\nnothing chat shaped\n", "text/plain")},
        )
        assert response.status_code == 422
        assert "No WhatsApp messages were recognised" in response.json()["detail"]
        # and nothing was left behind
        assert client.get("/sessions").json()["count"] == 0

    def test_an_empty_file_is_rejected(self, client):
        response = client.post("/sessions", files={"file": ("empty.txt", b"", "text/plain")})
        assert response.status_code == 422

    def test_non_utf8_is_rejected_with_a_usable_message(self, client):
        response = client.post(
            "/sessions", files={"file": ("bin.txt", b"\xff\xfe\x00\x01binary", "application/octet-stream")}
        )
        assert response.status_code == 422
        assert "UTF-8" in response.json()["detail"]

    def test_failed_ingest_leaves_no_partial_session_directory(self, client):
        client.post("/sessions", files={"file": ("bad.txt", b"not a chat", "text/plain")})
        root = store.data_dir()
        assert not root.exists() or not any(root.iterdir())


# ---------------------------------------------------------------------------
# Session lookup
# ---------------------------------------------------------------------------
class TestSessions:
    def test_listing_sessions(self, client, session_id):
        body = client.get("/sessions").json()
        assert body["count"] == 1
        assert body["sessions"][0]["session_id"] == session_id

    def test_get_session_metadata(self, client, session_id):
        body = client.get(f"/sessions/{session_id}").json()
        assert body["session_id"] == session_id
        assert "classification_rate" in body["stats"]

    def test_unknown_session_is_404(self, client):
        assert client.get("/sessions/" + "0" * 32).status_code == 404

    def test_malformed_session_id_is_404_not_500(self, client):
        assert client.get("/sessions/not-a-uuid").status_code == 404

    @pytest.mark.parametrize("attempt", ["../../etc", "..%2f..%2fetc", "a" * 31, "A" * 32])
    def test_session_id_is_validated_before_touching_the_filesystem(self, client, attempt):
        """The id builds a path, so anything that is not a uuid hex is refused."""
        response = client.get(f"/sessions/{attempt}/orders")
        assert response.status_code == 404

    def test_delete_removes_the_session(self, client, session_id):
        assert client.delete(f"/sessions/{session_id}").status_code == 204
        assert client.get(f"/sessions/{session_id}").status_code == 404


# ---------------------------------------------------------------------------
# GET /sessions/{sid}/orders
# ---------------------------------------------------------------------------
class TestOrdersList:
    def test_shape(self, client, session_id):
        body = client.get(f"/sessions/{session_id}/orders").json()
        assert body["session_id"] == session_id
        assert body["count"] == len(body["orders"])
        assert body["count"] > 0

        for order in body["orders"]:
            assert set(order) == {
                "order_no", "event_count", "last_activity", "open_delay",
                "inferred_event_count", "open_delay_including_inferred",
            }
            assert isinstance(order["open_delay"], bool)
            assert order["event_count"] > 0

    def test_most_recent_activity_first(self, client, session_id):
        orders = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        stamps = [o["last_activity"] for o in orders if o["last_activity"]]
        assert stamps == sorted(stamps, reverse=True)

    def test_matches_the_fixture(self, client, session_id):
        """
        30 orders, 3 with an open delay: 3650, 4600 and 4821.

        Was 6 before word-boundary matching landed. Orders 4200 and 4600 were
        flagged only because the keyword "late" matched inside "plate", which
        appears constantly in a steel shop. Both lost the flag when that false
        positive went. See test_word_boundary_matching in test_parser_rules.py.

        Then 4 (3201, 4001, 4300, 4821) until the "nahi aaya" vetoes: three of
        those were a conditional, a payment and a crane driver. 3650 and 4600
        now carry real delays the rule used to miss; all three remaining flags
        are real delays whose closing arrival is a reply that never states the
        order number — an attribution gap, not a classification error.
        """
        orders = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        assert len(orders) == 30
        assert sorted(o["order_no"] for o in orders if o["open_delay"]) == ["3650", "4600", "4821"]

    def test_order_5100_is_not_flagged(self, client, session_id):
        """The accident regression, asserted through the API this time."""
        orders = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        order = next(o for o in orders if o["order_no"] == "5100")
        assert order["open_delay"] is False

    def test_unknown_session_is_404(self, client):
        assert client.get(f"/sessions/{'0'*32}/orders").status_code == 404


# ---------------------------------------------------------------------------
# GET /sessions/{sid}/orders/{order_no}
# ---------------------------------------------------------------------------
class TestOrderDetail:
    def test_shape(self, client, session_id):
        body = client.get(f"/sessions/{session_id}/orders/3500").json()
        assert set(body) == {
            "session_id", "order_no", "event_count", "last_activity",
            "open_delay", "timeline", "citations", "prompt_context",
            "inferred_event_count", "open_delay_including_inferred",
            "includes_inferred", "open_delay_uncertain",
        }
        assert body["order_no"] == "3500"
        assert body["event_count"] == len(body["timeline"])

    def test_timeline_rows_carry_what_the_ui_renders(self, client, session_id):
        timeline = client.get(f"/sessions/{session_id}/orders/3500").json()["timeline"]
        for row in timeline:
            assert row["sender"]
            assert row["text"]
            assert "timestamp" in row and "event_types" in row
            assert "3500" in row["order_numbers"]

    def test_timeline_is_chronological(self, client, session_id):
        timeline = client.get(f"/sessions/{session_id}/orders/3500").json()["timeline"]
        stamps = [r["timestamp"] for r in timeline if r["timestamp"]]
        assert stamps == sorted(stamps)

    def test_citations_are_one_based_and_align_with_the_timeline(self, client, session_id):
        body = client.get(f"/sessions/{session_id}/orders/3500").json()
        citations, timeline = body["citations"], body["timeline"]
        assert len(citations) == len(timeline)
        for i, citation in enumerate(citations):
            assert citation["n"] == i + 1
            assert citation["text"] == timeline[i]["text"]
            assert citation["sender"] == timeline[i]["sender"]
            assert citation["timestamp"] == timeline[i]["timestamp"]

    def test_a_citation_resolves_to_the_verbatim_source_message(self, client, session_id):
        """
        The product contract: [n] must expand to the exact message, with the
        right author and timestamp, checkable against the source export.
        """
        body = client.get(f"/sessions/{session_id}/orders/3500").json()
        source = (store.data_dir() / session_id / "export.txt").read_text(encoding="utf-8")
        for citation in body["citations"]:
            assert citation["text"] in source
            assert citation["sender"] in source

    def test_prompt_context_markers_match_the_citations(self, client, session_id):
        body = client.get(f"/sessions/{session_id}/orders/3500").json()
        lines = body["prompt_context"].splitlines()
        assert len(lines) == len(body["citations"])
        for citation, line in zip(body["citations"], lines):
            assert line.startswith(f"[{citation['n']}] ")
            assert citation["text"] in line
            assert citation["sender"] in line

    def test_open_delay_agrees_with_timeline_module(self, client, session_id):
        """The API must not compute this differently from the canonical rule."""
        events = store.load_events(session_id)
        orders = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        for order in orders:
            detail = client.get(f"/sessions/{session_id}/orders/{order['order_no']}").json()
            expected = has_open_delay(build_timeline(events, order["order_no"]))
            assert detail["open_delay"] is expected is order["open_delay"]

    def test_unknown_order_is_404_with_a_specific_message(self, client, session_id):
        response = client.get(f"/sessions/{session_id}/orders/999999")
        assert response.status_code == 404
        assert "999999" in response.json()["detail"]

    def test_every_order_in_the_list_can_be_fetched(self, client, session_id):
        orders = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        for order in orders:
            response = client.get(f"/sessions/{session_id}/orders/{order['order_no']}")
            assert response.status_code == 200, order["order_no"]
            assert response.json()["event_count"] == order["event_count"]


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------
class TestSessionIsolation:
    def test_two_sessions_do_not_share_events(self, client):
        ids = []
        for _ in range(2):
            with FIXTURE.open("rb") as fh:
                ids.append(
                    client.post("/sessions", files={"file": ("s.txt", fh, "text/plain")})
                    .json()["session_id"]
                )
        assert ids[0] != ids[1]
        assert client.get("/sessions").json()["count"] == 2

        first = client.get(f"/sessions/{ids[0]}/orders").json()
        client.delete(f"/sessions/{ids[1]}")
        after = client.get(f"/sessions/{ids[0]}/orders").json()
        assert first == after

    def test_health(self, client):
        body = client.get("/health").json()
        assert body["status"] == "healthy"
        assert body["service"] == "occuralog"


# ---------------------------------------------------------------------------
# Inferred attribution stays distinct from explicit
# ---------------------------------------------------------------------------
class TestAttributionSeparation:
    """
    An inferred attribution is a guess. These pin the rule that it can never
    be merged into the explicit set without the caller asking.
    """

    @staticmethod
    def _annotate(session_id, order_no="3500"):
        """Attach a fabricated inferred attribution without calling a model."""
        events = store.load_events(session_id)
        target = None
        for event in events:
            if event.get("order_numbers"):
                event["attribution"] = "explicit"
                event["inferred_order_numbers"] = []
                event["inference"] = None
            elif target is None:
                target = event
                event["attribution"] = "inferred"
                event["inferred_order_numbers"] = [order_no]
                event["inference"] = {
                    "resolved": True,
                    "self_reported_confidence": 0.8,
                    "candidates": [order_no],
                    "model": "test",
                }
            else:
                event["attribution"] = "unattributed"
                event["inferred_order_numbers"] = []
                event["inference"] = None
        store.save_events(session_id, events)
        return target

    def test_inferred_events_are_excluded_by_default(self, client, session_id):
        self._annotate(session_id)
        body = client.get(f"/sessions/{session_id}/orders/3500").json()
        assert body["includes_inferred"] is False
        assert all(row["attribution"] == "explicit" for row in body["timeline"])

    def test_inferred_events_appear_only_when_asked_for(self, client, session_id):
        target = self._annotate(session_id)
        plain = client.get(f"/sessions/{session_id}/orders/3500").json()
        with_inf = client.get(
            f"/sessions/{session_id}/orders/3500?include_inferred=true"
        ).json()

        assert len(with_inf["timeline"]) == len(plain["timeline"]) + 1
        inferred = [r for r in with_inf["timeline"] if r["attribution"] == "inferred"]
        assert len(inferred) == 1
        assert inferred[0]["text"] == target["text"]

    def test_every_timeline_row_declares_its_provenance(self, client, session_id):
        self._annotate(session_id)
        body = client.get(
            f"/sessions/{session_id}/orders/3500?include_inferred=true"
        ).json()
        for row in body["timeline"]:
            assert row["attribution"] in ("explicit", "inferred")

    def test_citations_carry_provenance_too(self, client, session_id):
        self._annotate(session_id)
        body = client.get(
            f"/sessions/{session_id}/orders/3500?include_inferred=true"
        ).json()
        assert len(body["citations"]) == len(body["timeline"])
        for citation, row in zip(body["citations"], body["timeline"]):
            assert citation["attribution"] == row["attribution"]

    def test_prompt_context_marks_inferred_lines(self, client, session_id):
        self._annotate(session_id)
        body = client.get(
            f"/sessions/{session_id}/orders/3500?include_inferred=true"
        ).json()
        lines = body["prompt_context"].splitlines()
        marked = [l for l in lines if "(inferred)" in l]
        assert len(marked) == 1, "an inferred line must be marked in the prompt"

    def test_event_count_and_open_delay_stay_explicit_only(self, client, session_id):
        """
        These two keep their meaning whether or not a model pass has run. The
        inferred figures sit beside them under their own names.
        """
        before = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        before_3500 = next(o for o in before if o["order_no"] == "3500")

        self._annotate(session_id)
        after = client.get(f"/sessions/{session_id}/orders").json()["orders"]
        after_3500 = next(o for o in after if o["order_no"] == "3500")

        assert after_3500["event_count"] == before_3500["event_count"]
        assert after_3500["open_delay"] == before_3500["open_delay"]
        assert after_3500["inferred_event_count"] == 1

    def test_resolve_reports_503_when_the_model_is_unreachable(
        self, client, session_id, monkeypatch
    ):
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:1")
        response = client.post(f"/sessions/{session_id}/resolve")
        assert response.status_code == 503
        assert "Ollama" in response.json()["detail"]

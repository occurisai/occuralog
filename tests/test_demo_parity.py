"""
Parity between occuralog/timeline.py and assets/demo.js.

demo.js is a port, not a second implementation. If the two drift, the public
demo site shows different timelines from the product — which is the worst
place to discover a discrepancy, and the reason this check exists rather than
a visual comparison.

Every order in assets/events.json is compared: the ordered timeline (with and
without inferred attributions), the open-delay verdict, the per-order summary,
and the whole ordered orders list.

Skipped, loudly, if node is not installed — never passed silently.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from occuralog.timeline import (
    build_timeline,
    has_open_delay,
    list_orders,
    order_numbers,
    summarise_order,
)

ROOT = Path(__file__).resolve().parent.parent
EVENTS_JSON = ROOT / "assets" / "events.json"
EVENTS_JS = ROOT / "assets" / "events.js"
DEMO_JS = ROOT / "assets" / "demo.js"

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None, reason="node is required to diff demo.js against timeline.py"
)


def _load_events() -> list[dict]:
    payload = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
    return payload["events"]


@pytest.fixture(scope="module")
def events() -> list[dict]:
    assert EVENTS_JSON.exists(), f"missing {EVENTS_JSON}; regenerate it from the parser"
    return _load_events()


@pytest.fixture(scope="module")
def js_output(tmp_path_factory) -> dict:
    """
    Run demo.js's ported functions under node over the same events.json and
    return what they produce.
    """
    script = tmp_path_factory.mktemp("parity") / "run.mjs"
    script.write_text(
        f"""
import {{ createRequire }} from 'node:module';
import {{ readFileSync }} from 'node:fs';

const require = createRequire(import.meta.url);
const t = require({json.dumps(str(DEMO_JS))});
const payload = JSON.parse(readFileSync({json.dumps(str(EVENTS_JSON))}, 'utf-8'));
const events = payload.events;

const orders = t.listOrders(events);
const detail = {{}};
for (const name of t.orderNumbers(events, false)) {{
  detail[name] = {{
    summary: t.summariseOrder(events, name),
    explicit: t.buildTimeline(events, name, false),
    combined: t.buildTimeline(events, name, true),
    open_delay: t.hasOpenDelay(t.buildTimeline(events, name, false)),
  }};
}}

process.stdout.write(JSON.stringify({{
  order_numbers: t.orderNumbers(events, false),
  order_numbers_incl: t.orderNumbers(events, true),
  orders,
  detail,
}}));
""",
        encoding="utf-8",
    )

    result = subprocess.run(
        [NODE, str(script)], capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, f"node failed:\n{result.stderr}"
    return json.loads(result.stdout)


def _key(event: dict) -> tuple:
    """The fields the demo actually renders, compared row by row."""
    return (
        event.get("timestamp"),
        event.get("sender"),
        event.get("text"),
        tuple(event.get("event_types") or []),
        event.get("attribution"),
    )


class TestParity:
    def test_the_same_orders_are_found(self, events, js_output):
        assert js_output["order_numbers"] == order_numbers(events)
        assert js_output["order_numbers_incl"] == order_numbers(events, include_inferred=True)

    def test_the_orders_list_matches_including_its_ordering(self, events, js_output):
        expected = list_orders(events)
        assert js_output["orders"] == expected, "list_orders differs between Python and JS"
        # ordering, not just membership
        assert [o["order_no"] for o in js_output["orders"]] == [o["order_no"] for o in expected]

    def test_every_order_summary_matches(self, events, js_output):
        for name in order_numbers(events):
            assert js_output["detail"][name]["summary"] == summarise_order(events, name), name

    def test_every_explicit_timeline_matches_row_for_row(self, events, js_output):
        for name in order_numbers(events):
            expected = [_key(e) for e in build_timeline(events, name)]
            actual = [_key(e) for e in js_output["detail"][name]["explicit"]]
            assert actual == expected, f"explicit timeline differs for order {name}"

    def test_every_inferred_timeline_matches_row_for_row(self, events, js_output):
        for name in order_numbers(events):
            expected = [_key(e) for e in build_timeline(events, name, include_inferred=True)]
            actual = [_key(e) for e in js_output["detail"][name]["combined"]]
            assert actual == expected, f"inferred timeline differs for order {name}"

    def test_open_delay_matches_on_every_order(self, events, js_output):
        for name in order_numbers(events):
            expected = has_open_delay(build_timeline(events, name))
            assert js_output["detail"][name]["open_delay"] is expected, name

    def test_the_demo_data_is_labelled_synthetic(self):
        payload = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
        assert payload["metadata"]["synthetic"] is True, (
            "events.json must declare that it is synthetic; the page says so on that basis"
        )

    def test_events_js_carries_the_same_payload_as_events_json(self):
        """
        The page prefers events.js because fetch() is blocked from file://.
        If the two drift, the site shows different data depending on how it
        was opened.
        """
        assert EVENTS_JS.exists(), "assets/events.js missing; run tools_generate_assets.py"
        text = EVENTS_JS.read_text(encoding="utf-8")
        start = text.index("window.OCCURALOG_EVENTS = ") + len("window.OCCURALOG_EVENTS = ")
        payload = json.loads(text[start:].rstrip().rstrip(";"))
        assert payload == json.loads(EVENTS_JSON.read_text(encoding="utf-8"))

    def test_events_json_is_current_with_the_parser(self, events):
        """
        Regenerating from the fixture must produce what is committed. A stale
        events.json means the site shows different classifications from the
        parser, which is how the committed file drifted twice before.
        """
        from occuralog.parser import WhatsAppParser

        fresh = WhatsAppParser(str(ROOT / "tests" / "fixtures" / "manufacturing_whatsapp_sample.txt")).parse()
        assert [_key(e) for e in fresh] == [_key(e) for e in events], (
            "assets/events.json is stale; regenerate it from the parser"
        )

# ✦ Occuralog

**A library for unified operational intelligence.**

*Built under Occuris AI · Early experimental development — contributions welcome*

---

## The Problem

A mid-size steel fabrication company. Structural components were due Tuesday. It is Thursday. The client is calling.

To answer "where is the order" the manager must:

1. Call the production floor supervisor
2. Check a WhatsApp message from two days ago about a material shortage
3. Open an Excel sheet to find which vendor supplies the raw steel
4. Call that vendor
5. Discover the vendor's truck broke down and nobody told anyone

That chain took four hours. The answer was a broken truck.

This happens every single day in thousands of companies across Pakistan, India, Bangladesh, Egypt, and Nigeria — manufacturers, construction firms, logistics operators — that digitised in the worst possible way: Excel for inventory, WhatsApp for communication, paper for approvals. Each tool is an island. Enterprise companies solved this with SAP twenty years ago. SAP costs millions to implement and is completely inaccessible to this market.

Occuralog starts here.

---

## What is Occuralog?

It ingests what is already happening — WhatsApp exports, Excel files, ERP API calls — structures it into a unified timestamped event log, and makes it queryable. So that question takes seconds, not hours.

```python
from occuralog.parser import WhatsAppParser

parser = WhatsAppParser("tests/fixtures/manufacturing_whatsapp_sample.txt")
events = parser.parse()
parser.summary()
```

Then pull one order's story out of it:

```python
from occuralog.timeline import list_orders, order_detail

list_orders(events)            # every order, most recent activity first, with open_delay
order_detail(events, "3201")   # that order's messages, oldest first, with numbered citations
```

Add the Excel order tracker, and its rows land on the same timelines:

```python
from occuralog.excel import ExcelParser

sheet = ExcelParser("order_tracker.xlsx").parse()   # .xlsx or .csv
order_detail(events + sheet, "4821")                # chat messages and sheet rows, one timeline
```

And ask it questions in plain language, English or Roman Urdu. Every claim cites
the message or sheet row behind it:

```
$ python -m occuralog.ask export.txt "kaun se orders delayed hain?"
3 orders have an open delay, meaning the latest delay has no dispatch or arrival
after it: order 4821 ("order 4821 ka truck nahi aaya abhi tak…" [1]); order 4600 (…) [2]; …

[1] 11/11/2025 9:00 AM — Ahmed Raza: order 4821 ka truck nahi aaya abhi tak. …
[2] 9/15/2025 10:00 AM — Farhan Malik: order 4600 — vendor ne bataya port pe container hold ho gaya hai customs mein. …
```

That is the public surface today: parsers for WhatsApp exports and Excel/CSV
sheets, per-order timelines with open-delay detection, an opt-in local-model pass
that attaches replies to the order being discussed, plain-language questions
answered with citations, and an HTTP API that keeps each upload as a session on
disk. A database is not built yet.

The API stays the same regardless of how messy the input is.

---

## Getting started

Python 3.10 or newer.

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q                       # 243 tests; the demo parity test also needs node

python -m occuralog.parser tests/fixtures/manufacturing_whatsapp_sample.txt   # parse, print a summary
python -m occuralog.ask tests/fixtures/manufacturing_whatsapp_sample.txt "where is order 4821?"
python -m occuralog.evaluate              # score the parser against the hand labels
uvicorn occuralog.api:app --port 8010     # HTTP API
```

Reply attribution and model-written answers are optional and need a local
[Ollama](https://ollama.com) with `llama3.1:8b`. Everything else runs without a
model or network access.

The [demo site](https://occurisai.github.io/occuralog) is built from the same
fixture by `tools_generate_assets.py` and deployed from `main`.

---

## Architecture

Occuralog is a Python library. Parsing, classification, and timeline
derivation all run in process. A small FastAPI app (`occuralog/api.py`) wraps
them for anyone who wants to upload an export over HTTP.

### The Algorithm

```
Raw Input (WhatsApp export, Excel / CSV sheet)
        ↓
Parsing         — normalise format, handle malformed data       (built)
        ↓
Extraction      — unstructured text → structured JSON events    (built, rule-based)
        ↓
Timelines       — per-order event ordering, open-delay detection (built)
        ↓
Attribution     — replies → the order under discussion          (built, local model, opt-in)
        ↓
Storage         — one session per upload, JSON files on disk     (built, no database)
        ↓
Query           — question → answer, every claim cited            (built, rules; model opt-in)
```

The algorithm does not change across domains. The extraction rules and schema do.
A factory floor today. A hospital ward log tomorrow. A construction site RFI tracker next.

### v0.1 Extraction Strategy

Start with rules: if a message contains *delay, nahi aya, late, pending* — classify as a delay event. Everything the rules miss is emitted as `unknown` for a later LLM pass (`python -m occuralog.show_unknowns` lists them).

Keywords match whole words only, so "late" no longer fires inside "plate". Some
keywords also have **vetoes**: contexts where the phrase means something else and
is ignored for that event type. "nahi aaya" (didn't come) is a delay when a truck
or material didn't come, but not when a payment, a welder or a crane driver
didn't, and not in "agar material nahi aaya" (if the material doesn't come).

The rules match a keyword on most messages in the synthetic fixture, but that is a keyword-match rate, not accuracy — it measures whether a rule fired, not whether the label was correct.

### Measured accuracy

All 192 fixture messages are hand-labelled with their true event types and the
order each one is about
([`tests/fixtures/manufacturing_whatsapp_sample.labels.json`](tests/fixtures/manufacturing_whatsapp_sample.labels.json),
guide in [`docs/labelling.md`](docs/labelling.md)). `python -m occuralog.evaluate`
scores the parser against them:

<!-- accuracy:start -->
| What | Figure |
|---|---|
| Messages labelled | 192 |
| Keyword-match rate (a rule fired — not accuracy) | 69.3% |
| Event type: exact label-set match | 69.8% |
| Event type: micro precision / recall / F1 | 75.0% / 82.8% / 78.7% |
| Messages with a real event left `unknown` | 14 of 130 |
| Chatter given an event type anyway | 17 of 62 |
| `delivery_delay` precision / recall | 100.0% / 77.8% |
| Order attribution, explicit regex: precision / recall | 100.0% / 28.1% |
| Order attribution, reply heuristic with no gate: precision | 78.0% |
| Open-delay verdict matches gold (explicit attribution) | 27 of 31 orders |
<!-- accuracy:end -->

Caveats, stated plainly:

- **The labels are a first pass made with an AI assistant and have not yet been
  reviewed by a person.** Until they are, treat these figures as provisional.
- **This is the same synthetic data the keyword rules were written against**, and
  the delay rule's vetoes were tuned by reading its errors on it. These are
  training-set numbers. Real exports will score lower.
- A CI test checks this table against the evaluator, so it cannot go stale
  silently. Refresh it with `python -m occuralog.evaluate --update-readme`.

### Library Structure

```
occuralog/
├── occuralog/
│   ├── parser.py         # WhatsApp export -> classified JSON events
│   ├── excel.py          # Excel / CSV sheet rows -> the same events
│   ├── timeline.py       # per-order timelines, open-delay rule, citations
│   ├── resolve.py        # attach replies to the order under discussion (Ollama, opt-in)
│   ├── store.py          # one directory per uploaded export: export.txt, events.json, meta.json
│   ├── ask.py            # plain-language questions -> cited answers
│   ├── evaluate.py       # score the parser against hand-labelled ground truth
│   ├── show_unknowns.py  # list the messages no rule matched
│   └── api.py            # HTTP API over the above
├── assets/ + index.html  # static demo site; demo.js is diffed against timeline.py in CI
├── tools_generate_assets.py  # rebuilds the demo's events from the fixture
├── docs/labelling.md     # how the ground-truth labels were assigned
├── tests/                # fixtures (chat, labels, Excel/CSV) and the test suite
└── output/               # generated events.json
```

### Attribution: explicit vs. inferred

Only 43 of the 192 messages in the synthetic fixture say an order number out
loud. The rest are replies — *"aa gaya bhai. unloading ho rahi hai"* — that a
person reads in context. `resolve.py` proposes the most recently discussed order
and asks a local model (Ollama, `llama3.1:8b` by default) only whether the
message belongs to that thread or is factory-wide chatter.

Inferred attributions are never mixed into explicit ones. They live in
`inferred_order_numbers`, every event carries `attribution: explicit | inferred |
unattributed`, and every timeline figure is reported both ways.

### Excel and CSV sheets

An order tracker or vendor delivery log becomes one event per row, with the
same fields as a chat message, so `build_timeline` puts both on one order's
timeline. In the fixtures, chat alone leaves order 4821's delay open (the
"material aa gaya" reply never says 4821); the tracker row "Material received"
closes it.

- The header row is found even under a title block; columns are matched by
  name (date, order / PO / job, status / remarks, updated by, …). Columns it
  does not recognise stay in the row text.
- Only status and remarks cells are classified, so a Vendor column does not make
  every row a `vendor_event`.
- Rows it cannot place in time — no date, an impossible date — are counted in
  the stats and skipped, never given an invented timestamp. Text dates are read
  day-first by default (`date_order="MDY"` for month-first sheets); a date that
  is invalid in that order is not silently flipped.
- A date with no time sorts at midnight and is marked
  `timestamp_precision: "date"`. Its real place among that day's timed messages
  is unknown, so when an order's open-delay verdict would flip if those rows
  sat at the end of the day instead, the order is flagged
  `open_delay_uncertain` and answers say so, rather than picking one.
- An order cell holding several numbers (`PO-2025-118`) gives the row no order
  unless only one non-year number is left; ambiguous rows are counted.
- The same file added twice is refused, rather than doubling every row.
- Every row keeps `source_ref` (file, sheet, row number as Excel shows it), and
  citations carry it, so a cited row can be found in the original file.
- Sheet rows are never sent to the reply-attribution model: a row is not a reply
  to the message before it.

### Asking questions

`occuralog.ask` reads a question as one of four kinds:

| Kind | Example | Answered by |
|---|---|---|
| One order | "where is order 4821?", "4821 ka kya scene hai" | Rules: span, open-delay state, the event types asked about, latest message. Optionally a local model. |
| Open delays | "which orders are delayed?", "kaun se orders delayed hain" | Rules: exactly what `has_open_delay` says, order by order. |
| Event search | "which orders had quality rejections?" | Rules: each order with that event type, first such message cited. |
| Anything else | "what's the weather" | Refused, with the questions it can answer. |

What it does not do:

- **It never answers without citing.** Each `[n]` resolves to a verbatim
  message or sheet row in `citations`. The text is read back out of the
  timeline, never restated.
- **It does not guess at missing orders.** A number counts as an order when the
  data has that order or the question calls it one ("order 9999"); an order
  that is not in the data is said to be missing. "Delayed in 2025" is a year.
- **The model is opt-in and checked.** With `use_model=True` (or `--model`), a
  local Ollama model writes single-order answers from the numbered timeline. An
  answer that cites a message that does not exist, or cites nothing, is thrown
  away and the rules answer is returned with a warning saying why. Even a
  model answer that passes has only real citations: whether each sentence fairly
  reads its cited message is still for the reader to check.
- **Fleet answers inherit the keyword rules' mistakes and the attribution gap**,
  and say so in a warning. On the fixture, all three "open delays" (3650, 4600,
  4821) are real delays whose closing arrival is a reply that never states the
  order number; reply attribution (`/resolve`) is what closes them.

### HTTP API

```
uvicorn occuralog.api:app --port 8010
```

```
POST   /sessions                          upload a WhatsApp .txt export
GET    /sessions                          list sessions, newest first
GET    /sessions/{sid}                    session metadata and parser stats
DELETE /sessions/{sid}                    remove a session
POST   /sessions/{sid}/sources            add an Excel (.xlsx) or CSV sheet
POST   /sessions/{sid}/resolve            run reply-to-order attribution (needs Ollama)
GET    /sessions/{sid}/orders             every order, most recent activity first
GET    /sessions/{sid}/orders/{order_no}  one order's timeline, citations, prompt context
POST   /sessions/{sid}/ask                {"question": "..."} → answer with citations
GET    /health
```

Sessions are stored under `./data/sessions` (override with `OCCURALOG_DATA_DIR`).
The original export is kept byte-for-byte, because citations point at verbatim
messages.

---

## Current Status

This library is in early experimental development. Everything is being built in public.

- [x] WhatsApp export parser (Python v0.1)
- [x] Per-order timelines + open-delay detection
- [x] HTTP API — sessions, ingest, order endpoints
- [x] Session store on disk (verbatim export + events)
- [x] Reply-to-order attribution (local model, opt-in, kept apart from explicit matches)
- [x] Static demo site, diffed against `timeline.py` in CI
- [x] Excel / CSV parser, merged into the same timelines
- [x] Labelled ground truth + measured accuracy (provisional, see above)
- [x] Plain-language questions, answered with citations (rules; local model opt-in)
- [ ] PostgreSQL event store
- [ ] LLM fallback for messages the rules leave as `unknown`
- [ ] Anomaly detection (statistical baseline)

### Recent progress

- **Measured, not guessed.** Every fixture message is hand-labelled and the
  parser is scored against the labels; the table above is regenerated from that
  score and checked in CI.
- **Excel and CSV** order trackers and delivery logs land on the same order
  timelines as the chat, each row citing its file, sheet and row number.
- **Plain-language questions** in English or Roman Urdu, every claim cited;
  questions it cannot answer are refused.
- **Delay rule fixed.** "nahi aaya" no longer fires on payments, people or
  conditionals: delay precision 45.5% → 100.0%, recall 55.6% → 77.8% on the
  fixture (training-set numbers, see the caveats above).

### Next

1. Review the AI-made labels by hand, so the accuracy figures stop being provisional.
2. Run it on a real, anonymised WhatsApp export and measure there.
3. Close more open delays by attributing replies that never state an order number.

**v0.1 milestone:** Accept a WhatsApp export, parse it with rule-based extraction, derive per-order timelines, and expose a simple Python query API. Once that works reliably on real messy data — everything else builds on this foundation.

---

## How to Contribute

This project needs real problems more than it needs code right now.

If you work in manufacturing, construction, logistics, supply chain, or any domain where operational data is fragmented across WhatsApp, Excel, and paper — open an issue and describe:

- What your messiest data format looks like
- What question you wish you could answer in seconds
- What currently takes hours (or never gets answered at all)

Real problems from real domains directly shape what gets built next. Every contribution — a parser for a format you have encountered, a domain-specific extraction schema, a use case you want to test against — is welcome.

[Open an issue](https://github.com/occurisai/occuralog/issues) or reach out directly.

---

## Following Along

This project is being documented as a public experimental case study.

- **Substack** — architecture decisions, experiments, what broke and why
- **LinkedIn** — community problems, use cases, contributions

---

## Author

**Kashaf Fatima**  
Founder & Lead AI Engineer, Occuris AI

[LinkedIn](https://www.linkedin.com/in/kashaf-fatima-jaffri67) · [GitHub](https://github.com/kashaff-codes) · [Substack](https://kashaf00.substack.com/?r=6dy1rv&utm_campaign=pub-share-checklist)

---

## License

MIT

---
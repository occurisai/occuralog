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

That is the whole public surface today: a rule-based WhatsApp export parser that
emits timestamped, classified JSON events. Ingestion, storage, and querying are
not built yet.

The API stays the same regardless of how messy the input is.

---

## Architecture

Occuralog is a Python library. Parsing, classification, and timeline
derivation all run in process, with no service to deploy.

### The Algorithm

```
Raw Input (WhatsApp export)
        ↓
Parsing         — normalise format, handle malformed data       (built)
        ↓
Extraction      — unstructured text → structured JSON events    (built, rule-based)
        ↓
Timelines       — per-order event ordering, open-delay detection (built)
        ↓
Storage         — durable event log                             (not built)
        ↓
Query           — natural language → structured answer          (not built)
```

The algorithm does not change across domains. The extraction rules and schema do.
A factory floor today. A hospital ward log tomorrow. A construction site RFI tracker next.

### v0.1 Extraction Strategy

Start with rules: if a message contains *delay, nahi aya, late, pending* — classify as a delay event. Everything the rules miss is emitted as `unknown` for a later LLM pass.

The rules currently match a keyword on most messages in the synthetic fixture, but that is a keyword-match rate, not accuracy — it measures whether a rule fired, not whether the label was correct. No labelled ground truth exists yet, so no accuracy figure is published here.

### Library Structure

```
occuralog/
├── occuralog/
│   ├── parser.py         # WhatsApp export -> classified JSON events
│   └── timeline.py       # per-order timelines + open-delay detection
├── tests/                # fixtures and test suite
└── output/               # generated events.json
```

---

## Current Status

This library is in early experimental development. Everything is being built in public.

- [ ] Core ingestion layer
- [x] WhatsApp export parser (Python v0.1)
- [x] Per-order timelines + open-delay detection
- [ ] Excel parser
- [ ] PostgreSQL event store
- [ ] Extraction pipeline (rule-based + LLM fallback)
- [ ] Anomaly detection (statistical baseline)
- [ ] Natural language query interface

**v0.1 milestone:** Accept a WhatsApp export, parse it with rule-based extraction, derive per-order timelines, and expose a simple Python query API. Once that works reliably on real messy data — everything else builds on this foundation.

---

## How to Contribute

This project needs real problems more than it needs code right now.

If you work in manufacturing, construction, logistics, supply chain, or any domain where operational data is fragmented across WhatsApp, Excel, and paper — open an issue and describe:

- What your messiest data format looks like
- What question you wish you could answer in seconds
- What currently takes hours (or never gets answered at all)

Real problems from real domains directly shape what gets built next. Every contribution — a parser for a format you have encountered, a domain-specific extraction schema, a use case you want to test against — is welcome.

[Open an issue](https://github.com/kashaffatimajaffrey-design/occuralog/issues) or reach out directly.

---

## Following Along

This project is being documented as a public experimental case study.

- **Substack** — architecture decisions, experiments, what broke and why
- **LinkedIn** — community problems, use cases, contributions

---

## Author

**Kashaf Fatima**  
Founder & Lead AI Engineer, Occuris AI

[LinkedIn](https://www.linkedin.com/in/kashaf-fatima-jaffri67) · [GitHub](https://github.com/kashaffatimajaffrey-design) · [Substack](https://kashaf00.substack.com/?r=6dy1rv&utm_campaign=pub-share-checklist)

---

## License

MIT

---
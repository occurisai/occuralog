# Labelling guide

The gold labels in `tests/fixtures/*.labels.json` are what `occuralog.evaluate`
scores the parser against. This page is the rulebook they were made with. If
you review or extend the labels, apply the same rules, and write down any rule
you have to add.

Each message gets three fields:

| Field | Meaning |
|---|---|
| `event_types` | Every event type the message reports. Empty when it reports none. |
| `orders` | The order number(s) the message is about, whether or not it says them out loud. Empty when it is about no order. |
| `order_ambiguous` | `true` when reasonable people would disagree about `orders`. These messages are left out of every attribution score. |

Labels come from the message and the conversation around it. The parser's
output is never consulted while labelling, because a label copied from the
thing being measured measures nothing.

## Event types

A message gets a type when it **states a fact or makes a decision** of that
kind. Questions, acknowledgements, greetings and scheduling chatter that add
no new fact get no type, even when they sit in the middle of a thread about
one. (`"truck pohoncha? koi update?"`: no type. `"👍"`: no type.)

| Type | Use it for | Not for |
|---|---|---|
| `delivery_delay` | Material or an order running late, missed, stuck or slipping: a truck not arrived, a breakdown, a customs hold, "3 din delay". | A person not turning up. A payment not arrived. |
| `material_shortage` | Material, consumables or a supply input running out or unavailable. | Material that is merely still being procured. |
| `quality_rejection` | Something rejected, out of spec, wrong gauge, or needing rework. Raising an NCR. | Rework progress or completion (that is `production_status`). |
| `dispatch_confirmation` | Goods actually moving: dispatched, truck booked/left/on its way, loading, **inbound material arrived**, container cleared. | "Dispatch ready" (that is `production_status`). A planned dispatch date. |
| `production_status` | The state of production: started, % done, complete, stopped, resumed, an expected completion from the floor, a factory shutdown or restart, a utility outage that affects work. | Staffing news on its own ("welder nahi aaya"). |
| `payment_event` | Payments, advances, transfers, withheld or released payments. | |
| `safety_incident` | Injuries, first aid, incident reports, safety rules and meetings. | Tidying up before a client visit. |
| `design_change` | Drawing discrepancies or revisions, change or variation orders, scope changes. | Simply asking for or sharing a first set of drawings. |
| `vendor_event` | Supplier matters: prices, RFQs, sourcing, placing a purchase order with a supplier, supplier contracts, asking a supplier for a replacement. | A **customer** placing a new order with the factory. The taxonomy has no type for that, so it gets none. |
| `qc_inspection` | QC checks, inspections, client inspections and site visits, punch lists, certificates, sign-off. | |
| `document_attachment` | `[Document: …]` lines. | |

A message can have several types: `"material aa gaya. production resume"` is
`dispatch_confirmation` and `production_status`.

`dispatch_confirmation` includes inbound arrivals on purpose. The open-delay
rule in `timeline.py` closes a delay only with a dispatch event, and a late
delivery of raw material is closed by the material arriving.

## Orders

- A message that states an order number is about that order.
- A reply, acknowledgement or follow-up is about the order its thread is about,
  even though it does not say so.
- Factory-wide messages (holidays, shutdowns, power or gas outages, staffing,
  general safety rules, consumables like welding rods, vendor strategy) are
  about no order.
- A message about two orders lists both (`"dono orders dispatch ho gaye"`).
- Mark `order_ambiguous` when the thread could fairly be read either way, for
  example vendor sourcing that ends up being for a specific order, or a
  factory-wide safety meeting called because of one order's accident.

## Status of the current labels

The labels for `manufacturing_whatsapp_sample.txt` are a first pass made by an
AI assistant (`labelled_by` in the file), and `reviewed_by` is `null`. Until a
person has gone through them, the figures in the README are provisional. When
you review them, fix what you disagree with, set `reviewed_by`, and run
`python -m occuralog.evaluate --update-readme`.

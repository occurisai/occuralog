/*
 * demo.js — order lookup and timeline rendering for the static site.
 *
 * The first half of this file is a PORT of occuralog/timeline.py, written by
 * reading that file function by function, not from a description of it. Every
 * ported function names the Python it mirrors. They must agree exactly: if
 * this page showed different timelines from the product, the public demo would
 * be lying about what the product does.
 *
 * That agreement is not assumed. tests/test_demo_parity.py runs both
 * implementations over the same events.json and diffs every order.
 *
 * Keep the port and the UI separate. Anything below the PORT marker is page
 * rendering and has no counterpart in Python.
 */

/* ===================================================================== */
/* PORT OF occuralog/timeline.py — keep in lockstep                      */
/* ===================================================================== */

// timeline.py: DELAY_EVENT / DISPATCH_EVENT
var DELAY_EVENT = 'delivery_delay';
var DISPATCH_EVENT = 'dispatch_confirmation';

// timeline.py: ATTR_EXPLICIT / ATTR_INFERRED / ATTR_NONE
var ATTR_EXPLICIT = 'explicit';
var ATTR_INFERRED = 'inferred';
var ATTR_NONE = 'unattributed';

// timeline.py: attribution_of()
function attributionOf(event) {
  var recorded = event.attribution;
  if (recorded === ATTR_EXPLICIT || recorded === ATTR_INFERRED || recorded === ATTR_NONE) {
    return recorded;
  }
  var explicit = event.order_numbers || [];
  return explicit.length > 0 ? ATTR_EXPLICIT : ATTR_NONE;
}

// timeline.py: _sort_key() -> (timestamp is None, timestamp or "")
//
// Python sorts that tuple ascending, so events with a timestamp come first
// (False < True) and then compare lexicographically, which for ISO-8601 is
// also chronological. Python's sort is stable, so events with equal keys keep
// their input order; Array.prototype.sort is stable too (ES2019), so the
// comparator only has to reproduce the key comparison.
function sortKeyParts(event) {
  var ts = event.timestamp;
  var missing = ts === null || ts === undefined;
  return [missing ? 1 : 0, missing ? '' : ts];
}

function compareBySortKey(a, b) {
  var ka = sortKeyParts(a);
  var kb = sortKeyParts(b);
  if (ka[0] !== kb[0]) return ka[0] - kb[0];
  if (ka[1] < kb[1]) return -1;
  if (ka[1] > kb[1]) return 1;
  return 0;
}

// timeline.py: build_timeline()
function buildTimeline(events, orderNo, includeInferred) {
  orderNo = String(orderNo);
  var matched = [];

  for (var i = 0; i < events.length; i++) {
    var event = events[i];
    var provenance = attributionOf(event);
    var explicit = event.order_numbers || [];

    if (explicit.indexOf(orderNo) !== -1) {
      matched.push(Object.assign({}, event, { attribution: ATTR_EXPLICIT }));
    } else if (
      includeInferred &&
      provenance === ATTR_INFERRED &&
      (event.inferred_order_numbers || []).indexOf(orderNo) !== -1
    ) {
      matched.push(Object.assign({}, event, { attribution: ATTR_INFERRED }));
    }
  }

  return matched.sort(compareBySortKey);
}

// timeline.py: has_open_delay()
//
// An order has an open delay when its most recent delay is not followed by a
// dispatch. A payment does not close a delay; a dispatch does.
function hasOpenDelay(timeline) {
  var lastDelayIndex = null;
  var lastDispatchIndex = null;

  for (var i = 0; i < timeline.length; i++) {
    var types = timeline[i].event_types || [];
    if (types.indexOf(DELAY_EVENT) !== -1) lastDelayIndex = i;
    if (types.indexOf(DISPATCH_EVENT) !== -1) lastDispatchIndex = i;
  }

  if (lastDelayIndex === null) return false;
  if (lastDispatchIndex === null) return true;
  return lastDispatchIndex < lastDelayIndex;
}

// timeline.py: order_numbers()
function orderNumbers(events, includeInferred) {
  var found = {};
  for (var i = 0; i < events.length; i++) {
    var event = events[i];
    var explicit = event.order_numbers || [];
    for (var j = 0; j < explicit.length; j++) found[explicit[j]] = true;

    if (includeInferred && attributionOf(event) === ATTR_INFERRED) {
      var inferred = event.inferred_order_numbers || [];
      for (var k = 0; k < inferred.length; k++) found[inferred[k]] = true;
    }
  }
  // Python sorted() on strings is codepoint order; compare explicitly rather
  // than relying on the default JS sort.
  return Object.keys(found).sort(function (a, b) {
    return a < b ? -1 : a > b ? 1 : 0;
  });
}

// timeline.py: summarise_order()
function summariseOrder(events, orderNo) {
  var explicit = buildTimeline(events, orderNo, false);
  var combined = buildTimeline(events, orderNo, true);

  var lastActivity = null;
  for (var i = explicit.length - 1; i >= 0; i--) {
    if (explicit[i].timestamp) {
      lastActivity = explicit[i].timestamp;
      break;
    }
  }

  return {
    order_no: String(orderNo),
    event_count: explicit.length,
    inferred_event_count: combined.length - explicit.length,
    last_activity: lastActivity,
    open_delay: hasOpenDelay(explicit),
    open_delay_including_inferred: hasOpenDelay(combined)
  };
}

// timeline.py: list_orders()
//
// Python sorts on (last_activity is not None, last_activity or "", order_no)
// with reverse=True. reverse reverses the comparison but keeps stability, so
// the comparator below compares b against a on each component in turn.
function listOrders(events) {
  var names = orderNumbers(events, false);
  var summaries = [];
  for (var i = 0; i < names.length; i++) summaries.push(summariseOrder(events, names[i]));

  return summaries.sort(function (a, b) {
    var aHas = a.last_activity !== null && a.last_activity !== undefined ? 1 : 0;
    var bHas = b.last_activity !== null && b.last_activity !== undefined ? 1 : 0;
    if (aHas !== bHas) return bHas - aHas;

    var aTs = a.last_activity || '';
    var bTs = b.last_activity || '';
    if (aTs !== bTs) return bTs < aTs ? -1 : 1;

    if (a.order_no !== b.order_no) return b.order_no < a.order_no ? -1 : 1;
    return 0;
  });
}

/* ===================================================================== */
/* END OF PORT — page rendering below                                    */
/* ===================================================================== */

var TIMELINE_API = {
  attributionOf: attributionOf,
  buildTimeline: buildTimeline,
  hasOpenDelay: hasOpenDelay,
  orderNumbers: orderNumbers,
  summariseOrder: summariseOrder,
  listOrders: listOrders
};

// Node needs these for the parity test; the browser ignores it.
if (typeof module !== 'undefined' && module.exports) {
  module.exports = TIMELINE_API;
}

var DEFAULT_ORDER = '3500';

function formatStamp(event) {
  var raw = event.timestamp;
  if (!raw) return event.timestamp_raw || 'unknown time';
  var date = new Date(raw);
  if (isNaN(date.getTime())) return event.timestamp_raw || raw;
  return date.toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit'
  });
}

function el(tag, className, text) {
  var node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function renderTimeline(events, orderNo) {
  var panel = document.getElementById('timeline');
  var summaryNode = document.getElementById('order-summary');
  panel.innerHTML = '';
  summaryNode.innerHTML = '';

  var timeline = buildTimeline(events, orderNo, false);
  var summary = summariseOrder(events, orderNo);

  var count = el('span', 'meta', summary.event_count + (summary.event_count === 1 ? ' message' : ' messages'));
  summaryNode.appendChild(count);

  if (summary.last_activity) {
    summaryNode.appendChild(el('span', 'meta', 'last activity ' +
      formatStamp({ timestamp: summary.last_activity, timestamp_raw: '' })));
  }

  if (summary.open_delay) {
    summaryNode.appendChild(el('span', 'flag', 'Open delay'));
  }

  if (timeline.length === 0) {
    panel.appendChild(el('p', 'empty', 'No messages for this order.'));
    return;
  }

  var list = el('ol', 'rows');
  for (var i = 0; i < timeline.length; i++) {
    var event = timeline[i];
    var row = el('li', 'row');

    var head = el('div', 'row-head');
    head.appendChild(el('span', 'marker', '[' + (i + 1) + ']'));
    head.appendChild(el('span', 'sender', event.sender));
    head.appendChild(el('span', 'time', formatStamp(event)));
    row.appendChild(head);

    // Verbatim. Urdu and Roman Urdu are left exactly as written.
    row.appendChild(el('p', 'text', event.text));

    var types = event.event_types || [];
    if (types.length) {
      var tags = el('div', 'tags');
      for (var t = 0; t < types.length; t++) {
        // Alert red is reserved for the open-delay flag. Event-type tags are
        // labels, not the flag, so they all use the same neutral style.
        tags.appendChild(el('span', 'tag', types[t].replace(/_/g, ' ')));
      }
      row.appendChild(tags);
    }

    list.appendChild(row);
  }
  panel.appendChild(list);
}

function populate(events) {
  var select = document.getElementById('order-select');
  var orders = listOrders(events);

  for (var i = 0; i < orders.length; i++) {
    var order = orders[i];
    var option = document.createElement('option');
    option.value = order.order_no;
    option.textContent =
      'Order ' + order.order_no +
      ' — ' + order.event_count + (order.event_count === 1 ? ' message' : ' messages') +
      (order.open_delay ? ' · open delay' : '');
    select.appendChild(option);
  }

  var initial = DEFAULT_ORDER;
  var hasDefault = false;
  for (var j = 0; j < orders.length; j++) {
    if (orders[j].order_no === DEFAULT_ORDER) hasDefault = true;
  }
  if (!hasDefault && orders.length) initial = orders[0].order_no;

  select.value = initial;
  renderTimeline(events, initial);

  select.addEventListener('change', function () {
    renderTimeline(events, select.value);
  });

  var openDelays = 0;
  for (var k = 0; k < orders.length; k++) if (orders[k].open_delay) openDelays++;
  document.getElementById('stat-orders').textContent = orders.length;
  document.getElementById('stat-delays').textContent = openDelays;
  document.getElementById('stat-messages').textContent = events.length;
}

function failLoudly(message) {
  var panel = document.getElementById('timeline');
  panel.innerHTML = '';
  var box = el('div', 'error');
  box.appendChild(el('strong', null, 'Could not load the demo data'));
  box.appendChild(el('p', null, message));
  panel.appendChild(box);
}

// Guarded so the ported functions above can be required under node by
// tests/test_demo_parity.py. Without this the file cannot be imported outside
// a browser, and the parity check could not exist.
if (typeof document !== 'undefined') {
  document.addEventListener('DOMContentLoaded', function () {
    boot();
  });
}

function start(payload) {
  var events = (payload && payload.events) || [];
  if (!events.length) throw new Error('the demo data contained no events');
  populate(events);
}

function boot() {
  // assets/events.js assigns this. Browsers block fetch() from file:// origins,
  // so relying on fetch alone breaks the page whenever it is opened from disk
  // rather than served — which is exactly what happens with a cloned repo, or
  // a copy on a USB stick when the venue wifi fails.
  if (typeof window !== 'undefined' && window.OCCURALOG_EVENTS) {
    try {
      start(window.OCCURALOG_EVENTS);
    } catch (err) {
      failLoudly(err.message || String(err));
    }
    return;
  }

  if (location.protocol === 'file:') {
    failLoudly(
      'Open this page over HTTP rather than from disk, or make sure ' +
      'assets/events.js is present next to index.html. Browsers block ' +
      'loading data files directly from the filesystem.'
    );
    return;
  }

  fetch('assets/events.json')
    .then(function (res) {
      if (!res.ok) throw new Error('events.json returned HTTP ' + res.status);
      return res.json();
    })
    .then(start)
    .catch(function (err) {
      // No sample fallback. If the data does not load, the page says so.
      failLoudly(err.message || String(err));
    });
}

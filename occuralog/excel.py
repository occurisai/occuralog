"""
occuralog.excel
---------------
Excel and CSV sheets -> the same timestamped events the WhatsApp parser emits.

The steel-fabrication story behind this project has three islands: WhatsApp
for talk, Excel for inventory and order tracking, paper for approvals. This
module brings the second one in. A row in an order tracker or a vendor
delivery log becomes one event, with the same fields as a WhatsApp message, so
timeline.build_timeline puts both sources on one order's timeline.

What it does with a sheet:

1. Finds the header row. Real trackers start with a title, a blank line, a
   "prepared by" — the header is the first row in the top 15 that names at
   least two known columns (a date and an order, a date and a status, ...).
2. Maps columns by header name, case- and punctuation-insensitively:
   date, order, status/remarks text, who entered it, vendor, item, quantity.
   Unrecognised columns are kept in the event text, never dropped.
3. Turns each row into an event. The text is the row rendered as
   "Header: value; Header: value", so a citation shows exactly what the row
   said. Classification runs the same keyword rules as WhatsApp, over the
   status/remarks cells only when the sheet has them: run over the whole row,
   a "Vendor" column would make every row a vendor_event.

What it refuses to guess:

- A row whose date cannot be read is skipped and counted, not placed at an
  invented time. So is a row with no date at all (a totals row, a note).
- A text date like 03/04/2025 is read day-first by default (Pakistan writes
  dates that way; WhatsApp exports on US-locale phones do not). Pass
  date_order="MDY" for month-first sheets. A text date that is invalid in the
  chosen order is counted as unreadable, never silently flipped.
- A date with no time of day sorts at midnight and is marked
  timestamp_precision="date", so a reader knows the hour is not real.

Every event carries source_ref (file, sheet, row number as Excel shows it), so
any cited row can be found in the original file.

Usage:
    from occuralog.excel import ExcelParser

    events = ExcelParser("order_tracker.xlsx").parse()
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, time
from pathlib import Path

from occuralog.parser import classify, extract_order_numbers

SOURCE = "excel"
HEADER_SCAN_ROWS = 15

# Header aliases, compared after normalising: lowercase, punctuation to spaces.
# Order matters within a role: the first alias found wins, so "update date"
# beats a later "due date" for the timestamp.
COLUMN_ALIASES = {
    "date": [
        "date", "update date", "entry date", "updated on", "updated", "dated",
        "timestamp", "tareekh", "received date", "received on", "delivery date",
        "dispatch date",
    ],
    "order": [
        "order", "order no", "order number", "order num", "order id", "order ref",
        "po", "po no", "po number", "job", "job no", "job number",
    ],
    "text": [
        "status", "remarks", "remark", "comments", "comment", "notes", "note",
        "update", "description", "issue", "details", "action",
    ],
    "sender": [
        "by", "updated by", "entered by", "entry by", "received by", "checked by",
        "name", "responsible", "owner",
    ],
}

# A sheet has one date, one order and one author column, but often several
# free-text columns (Status and Remarks). All of those are classified.
MULTI_COLUMN_ROLES = {"text"}

DATE_ORDERS = ("DMY", "MDY")

ORDER_IN_CELL = re.compile(r"(\d{3,5})")


def _normalise_header(value) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _role_rank(header: str) -> tuple[str, int] | None:
    """(role, priority) for a header; lower priority wins when two columns compete."""
    for role, aliases in COLUMN_ALIASES.items():
        if header in aliases:
            return role, aliases.index(header)
    if "date" in header.split():
        return "date", len(COLUMN_ALIASES["date"])
    return None


class SheetError(ValueError):
    """The sheet has no recognisable header, or the file cannot be read."""


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------
def _cell_text(value) -> str:
    """A cell as a person reads it. Excel stores 4821 as 4821.0; show 4821."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="minutes") if value.time() != time(0) else value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


_TEXT_DATE = re.compile(
    r"^(\d{1,4})[/\-.](\d{1,2})[/\-.](\d{1,4})"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?$"
)


def parse_cell_date(value, date_order: str = "DMY") -> tuple[str | None, str | None]:
    """
    (ISO timestamp, precision) for a date cell, or (None, None) if unreadable.

    precision is "datetime" when the cell carried a time of day, "date" when
    it did not and midnight was used for sorting.
    """
    if isinstance(value, datetime):
        precision = "date" if value.time() == time(0) else "datetime"
        return value.isoformat(), precision
    if isinstance(value, date):
        return datetime.combine(value, time(0)).isoformat(), "date"
    if not isinstance(value, str):
        return None, None

    match = _TEXT_DATE.match(value.strip())
    if not match:
        return None, None
    a, b, c, hour, minute, second, meridiem = match.groups()

    if len(a) == 4:  # ISO-like: 2025-11-11
        year, month, day = int(a), int(b), int(c)
    else:
        first, second_part, year = int(a), int(b), int(c)
        if year < 100:
            year += 2000
        day, month = (first, second_part) if date_order == "DMY" else (second_part, first)

    precision = "date"
    hh = mm = ss = 0
    if hour is not None:
        hh, mm, ss = int(hour), int(minute), int(second or 0)
        if meridiem:
            if not 1 <= hh <= 12:
                return None, None
            hh = hh % 12 + (12 if meridiem.lower() == "pm" else 0)
        precision = "datetime"
    try:
        return datetime(year, month, day, hh, mm, ss).isoformat(), precision
    except ValueError:
        return None, None


_YEAR = re.compile(r"^(19|20)\d\d$")


def _order_in(value) -> tuple[list[str], bool]:
    """
    (order numbers, ambiguous) for an order cell.

    "4821", 4821.0 and "ORD-4821" all read as 4821. A cell holding more than
    one candidate, like "PO-2025-118", is ambiguous: a year-looking number is
    set aside, and if exactly one candidate is left it is used. Otherwise the
    row gets no order rather than a guessed one, and is counted.
    """
    found = ORDER_IN_CELL.findall(_cell_text(value))
    if len(found) <= 1:
        return found, False
    candidates = [n for n in found if not _YEAR.match(n)]
    if len(set(candidates)) == 1:
        return candidates[:1], False
    return [], True


# ---------------------------------------------------------------------------
# Reading files into rows
# ---------------------------------------------------------------------------
def _read_rows(path: Path, raw: bytes | None, sheet: str | None) -> list[tuple[str, list[list]]]:
    """[(sheet name, rows)] for an .xlsx or .csv file."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        data = raw if raw is not None else path.read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SheetError("The CSV is not UTF-8. Save it from Excel as 'CSV UTF-8'.") from exc
        return [(path.stem, [list(row) for row in csv.reader(io.StringIO(text))])]

    if suffix in (".xlsx", ".xlsm"):
        try:
            from openpyxl import load_workbook
        except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
            raise SheetError("Reading .xlsx needs openpyxl: pip install openpyxl") from exc
        source = io.BytesIO(raw) if raw is not None else str(path)
        try:
            workbook = load_workbook(source, read_only=True, data_only=True)
        except Exception as exc:
            raise SheetError(f"Could not open {path.name} as an Excel workbook: {exc}") from exc
        names = [sheet] if sheet else workbook.sheetnames
        missing = [n for n in names if n not in workbook.sheetnames]
        if missing:
            raise SheetError(f"No sheet named {missing[0]!r}; sheets are {workbook.sheetnames}")
        sheets = [(name, [list(r) for r in workbook[name].iter_rows(values_only=True)]) for name in names]
        workbook.close()
        return sheets

    if suffix == ".xls":
        raise SheetError("Old .xls files are not supported. Save the file as .xlsx or CSV.")
    raise SheetError(f"Expected .xlsx or .csv, got {path.name!r}")


def find_header(rows: list[list]) -> tuple[int, dict[int, str]] | None:
    """
    (row index, {column index: role}) for the first row in the top
    HEADER_SCAN_ROWS naming a date column and at least one other known column.
    """
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        best: dict[str, tuple[int, int]] = {}  # role -> (priority, column)
        text_columns = []
        for column, cell in enumerate(row):
            ranked = _role_rank(_normalise_header(cell))
            if ranked is None:
                continue
            role, priority = ranked
            if role in MULTI_COLUMN_ROLES:
                text_columns.append(column)
            elif role not in best or priority < best[role][0]:
                best[role] = (priority, column)
        roles = {column: role for role, (_, column) in best.items()}
        roles.update({column: "text" for column in text_columns})
        if "date" in best and len(set(roles.values())) >= 2:
            return index, roles
    return None


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
class ExcelParser:
    """
    Parses an Excel workbook (.xlsx) or CSV into events.

    Args:
        filepath:   path to the file. With `raw`, used only for its name.
        sheet:      one sheet to read; default every sheet with a header.
        date_order: "DMY" (default) or "MDY", for dates typed as text.
        raw:        the file's bytes, when it was uploaded rather than on disk.
    """

    def __init__(self, filepath: str, sheet: str | None = None, date_order: str = "DMY", raw: bytes | None = None):
        if date_order not in DATE_ORDERS:
            raise ValueError(f"date_order must be one of {DATE_ORDERS}")
        self.filepath = Path(filepath)
        self.sheet = sheet
        self.date_order = date_order
        self.raw = raw
        self.events: list[dict] = []
        self.stats: dict = {}

    def parse(self) -> list[dict]:
        if self.raw is None and not self.filepath.exists():
            raise FileNotFoundError(f"File not found: {self.filepath}")

        events: list[dict] = []
        sheets_stats = []
        for sheet_name, rows in _read_rows(self.filepath, self.raw, self.sheet):
            header = find_header(rows)
            if header is None:
                sheets_stats.append({"sheet": sheet_name, "header_found": False, "rows": len(rows)})
                continue
            header_index, roles = header
            headers = [_cell_text(c) for c in rows[header_index]]
            sheet_events, skipped = self._sheet_events(sheet_name, rows, header_index, roles, headers)
            events.extend(sheet_events)
            sheets_stats.append(
                {
                    "sheet": sheet_name,
                    "header_found": True,
                    "header_row": header_index + 1,
                    "columns": {headers[c]: role for c, role in sorted(roles.items())},
                    "events": len(sheet_events),
                    **skipped,
                }
            )

        if not any(s["header_found"] for s in sheets_stats):
            raise SheetError(
                f"No header row found in {self.filepath.name}. Expected a row naming a date "
                "column and an order, status or remarks column within the first "
                f"{HEADER_SCAN_ROWS} rows."
            )

        self.events = events
        classified = sum(1 for e in events if e["classified"])
        self.stats = {
            "source": SOURCE,
            "file": self.filepath.name,
            "date_order": self.date_order,
            "events": len(events),
            "classified": classified,
            "classification_rate": round(classified / len(events) * 100, 1) if events else 0,
            "with_order_number": sum(1 for e in events if e["order_numbers"]),
            "date_only_timestamps": sum(1 for e in events if e["timestamp_precision"] == "date"),
            "sheets": sheets_stats,
        }
        return events

    def _sheet_events(self, sheet_name, rows, header_index, roles, headers):
        date_col = next(c for c, r in roles.items() if r == "date")
        order_col = next((c for c, r in roles.items() if r == "order"), None)
        sender_col = next((c for c, r in roles.items() if r == "sender"), None)

        events = []
        skipped = {
            "rows_blank": 0,
            "rows_without_date": 0,
            "rows_with_unreadable_date": 0,
            "rows_with_ambiguous_order": 0,
        }
        for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
            cells = list(row) + [None] * (len(headers) - len(row))
            # Cells right of the last header are kept, as "Column N".
            names = headers + [""] * (len(cells) - len(headers))
            if all(_cell_text(c) == "" for c in cells):
                skipped["rows_blank"] += 1
                continue

            raw_date = cells[date_col] if date_col < len(cells) else None
            if _cell_text(raw_date) == "":
                skipped["rows_without_date"] += 1
                continue
            timestamp, precision = parse_cell_date(raw_date, self.date_order)
            if timestamp is None:
                skipped["rows_with_unreadable_date"] += 1
                continue

            # Every non-empty column except the date goes into the text, in
            # sheet order, so the event says what the row says.
            parts = []
            for column, value in enumerate(cells):
                if column == date_col:
                    continue
                shown = _cell_text(value)
                if shown:
                    parts.append(f"{names[column] or f'Column {column + 1}'}: {shown}")
            text = "; ".join(parts)

            if order_col is not None:
                order_numbers, ambiguous = _order_in(cells[order_col])
                skipped["rows_with_ambiguous_order"] += ambiguous
            else:
                order_numbers = extract_order_numbers(text)

            # Status/remarks columns, plus any column with no header: an
            # unlabelled column beside the data is usually someone's note.
            text_cols = [c for c, r in roles.items() if r == "text"] + [
                c for c in range(len(cells)) if not names[c] and c not in roles
            ]
            classify_on = (
                " ".join(_cell_text(cells[c]) for c in text_cols)
                if text_cols
                else " ".join(_cell_text(v) for i, v in enumerate(cells) if i != date_col)
            )
            event_types = classify(classify_on) if classify_on.strip() else ["unknown"]
            events.append(
                {
                    "timestamp": timestamp,
                    "timestamp_raw": _cell_text(raw_date),
                    "timestamp_precision": precision,
                    "sender": _cell_text(cells[sender_col]) if sender_col is not None and _cell_text(cells[sender_col]) else f"{self.filepath.name} › {sheet_name}",
                    "text": text,
                    "event_types": event_types,
                    "order_numbers": order_numbers,
                    "classified": event_types != ["unknown"],
                    "needs_llm_review": False,
                    "source": SOURCE,
                    "source_ref": {"file": self.filepath.name, "sheet": sheet_name, "row": offset},
                }
            )
        return events, skipped

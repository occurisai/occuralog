"""
Regenerate the synthetic Excel and CSV fixtures.

    python tests/fixtures/make_excel_fixtures.py

The rows follow the same synthetic steel-ops story as
manufacturing_whatsapp_sample.txt, so the same orders appear in both sources.
They are deliberately messy in the ways real trackers are: a title block above
the header, order numbers stored as floats or as "ORD-4821", dates as real
date cells, as day-first text, and as text with a time, a totals row with no
date, a blank row, an impossible date, and a sheet of notes with no header.

SYNTHETIC — no real people, companies or orders.
"""

from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

HERE = Path(__file__).resolve().parent

TRACKER_ROWS = [
    ["STEEL OPS — ORDER TRACKER (SYNTHETIC)"],
    ["Prepared by: Salman Butt"],
    [],
    ["Order No", "Client", "Update Date", "Status", "Remarks", "Updated By", "Due Date"],
    [3201, "Packages Ltd", datetime(2024, 1, 8), "Material awaited", "Angle iron short, vendor truck coming from Lahore", "Ahmed Raza", datetime(2024, 1, 10)],
    [3201, None, datetime(2024, 1, 8, 15, 45), "Material received", "Unloading done", "Ahmed Raza", None],
    [3401, "Lucky Cement", datetime(2024, 4, 2), "Delayed", "Fabrication 3 days behind, welder sick. Client told 13 April", "Tariq Usman", datetime(2024, 4, 10)],
    [3401, None, datetime(2024, 4, 13, 10, 0), "Dispatched", "Delivered to client site", "Farhan Malik", None],
    [4821.0, "Fauji Cement", "11/11/2025 9:30 AM", "Delayed", "Hamza Steel truck breakdown on GT Road", "Farhan Malik", None],
    ["ORD-4821", None, "11/11/2025 3:45 PM", "Material received", "Production resumed", "Ahmed Raza", None],
    [4910, "Engro", datetime(2025, 12, 5), "Painting delay", "Risk to 18 Dec target", "Ahmed Raza", datetime(2025, 12, 18)],
    [4910, None, datetime(2025, 12, 18), "Dispatched", "Cleared before winter shutdown", "Farhan Malik", None],
    [5600, "Maple Leaf", datetime(2026, 6, 2), "Payment held", "Client holding final payment, 2 punch list items open", "Zubair Khan", None],
    [5600, None, "03/06/2026", "Punch list closed", "Photos sent, payment release in process", "Salman Butt", None],
    [5700, "Fauji Cement", datetime(2026, 6, 22), "Drawings awaited", "80 ton structural steel", "Ahmed Raza", None],
    [],
    ["Total orders tracked", None, None, None, 7],
    [5800, "Pending", "31/02/2026", "Enquiry", "Date typed wrong", "Salman Butt", None],
]

NOTES_ROWS = [
    ["Reminders"],
    ["Call Hamza Steel about Q3 rates"],
    ["Sindh Steel contract renews October"],
]

VENDOR_CSV = """Date,PO No,Vendor,Item,Qty,Remarks,Received By
2024-01-08,3201,Hamza Steel,Angle iron 50x50,2 ton,Late. Truck arrived 3:45 PM,Ahmed Raza
15/03/2024,3340,Al-Kareem Steel,MS pipe 3mm,120 pcs,Wrong gauge 2.5mm - rejected,Ahmed Raza
15/03/2024 17:30,3340,Al-Kareem Steel,MS pipe 3mm,120 pcs,Replacement received. Correct gauge,Ahmed Raza
07/08/2024,,Local supplier,Welding rods E6013,50 boxes,Received,Farhan Malik
11/11/2025,4821,Hamza Steel,HR plate,8 ton,Delayed - breakdown on GT Road,Farhan Malik
05/05/2026,5500,Sindh Steel Traders,MS plate,40 pcs,4 pcs rejected out of tolerance. NCR raised,Ahmed Raza
"""


def build_workbook(path: Path) -> None:
    workbook = Workbook()
    tracker = workbook.active
    tracker.title = "Order Tracker"
    for row in TRACKER_ROWS:
        tracker.append(row)
    notes = workbook.create_sheet("Notes")
    for row in NOTES_ROWS:
        notes.append(row)
    # The cell contents are stable across regenerations; the .xlsx bytes are
    # not (the zip container stamps the time), so a regenerated file shows up
    # as changed in git even when nothing in it did.
    workbook.save(path)


if __name__ == "__main__":
    build_workbook(HERE / "order_tracker.xlsx")
    (HERE / "vendor_deliveries.csv").write_text(VENDOR_CSV, encoding="utf-8")
    print("wrote order_tracker.xlsx and vendor_deliveries.csv")

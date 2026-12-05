"""
Initialize an isolated TEST Google Sheet with realistic Techfest hostel inventory,
sample registrations, and empty Allotments / Allotted Rooms tabs.

Usage:
  set TEST_GOOGLE_SHEET_ID=<your-test-sheet-id>
  set GOOGLE_SERVICE_ACCOUNT_FILE=C:/path/to/key.json
  d:/iitb_hospi_web/.venv/Scripts/python.exe scripts/init_test_sheet.py
"""

import os
import sys

WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

import sheets_sync


def main():
    sheet_id = os.environ.get("TEST_GOOGLE_SHEET_ID", "").strip()
    if not sheet_id:
        print("ERROR: TEST_GOOGLE_SHEET_ID environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    os.environ["GOOGLE_SHEET_ID"] = sheet_id
    if not sheets_sync.is_configured():
        print("ERROR: Set GOOGLE_SERVICE_ACCOUNT_FILE or GOOGLE_SERVICE_ACCOUNT_JSON.", file=sys.stderr)
        sys.exit(1)

    ss = sheets_sync._get_spreadsheet()

    # 1. Registrations (40 test registrations: Boys-only, Girls-only, Mixed)
    reg_rows = [sheets_sync.REG_HEADERS]
    for i in range(1, 41):
        m = 2 if i % 3 != 0 else 0
        f = 2 if i % 2 == 0 else 0
        if m == 0 and f == 0:
            m = 1
        reg_rows.append([
            f"pay_test_{i:04d}",
            f"Test User {i}",
            f"test{i}@techfest.org",
            f"Team {i:04d}",
            f"9199999{i:05d}",
            m,
            f,
            "Group Booking",
            1899,
            "registration",
            "2026-12-01 10:00:00",
            "Yes",
            "",
        ])
    ws_reg = sheets_sync._get_or_create_tab(ss, "Registrations", sheets_sync.REG_HEADERS)
    ws_reg.clear()
    ws_reg.update("A1", reg_rows, value_input_option="USER_ENTERED")

    # 2. Hostel tabs (15A: 10x2=20 Boys, 16A: 15x3=45 Boys, 16C: 10x2=20 Girls, Hostel 10: 10x3=30 Girls)
    hostels = [
        ("Hostel 15A", "Hostel 15A", "Boys", 10, 2),
        ("Hostel 16A", "Hostel 16A", "Boys", 15, 3),
        ("Hostel 16C", "Hostel 16C", "Girls", 10, 2),
        ("Hostel 10", "H10", "Girls", 10, 3),
    ]
    for tab_title, hname, htype, count, cap in hostels:
        rows = [sheets_sync.ROOM_HEADERS]
        for r in range(1, count + 1):
            room_no = 100 + r
            rows.append([hname, room_no, htype, cap, cap, "TRUE", f"pwd_{hname}_{room_no}", "TRUE"])
        ws = sheets_sync._get_or_create_tab(ss, tab_title, sheets_sync.ROOM_HEADERS)
        ws.clear()
        ws.update("A1", rows, value_input_option="USER_ENTERED")

    # 3. Empty Allotments & Allotted Rooms tabs
    ws_alloc = sheets_sync._get_or_create_tab(ss, sheets_sync.ALLOC_TAB, sheets_sync.ALLOC_HEADERS)
    ws_alloc.clear()
    ws_alloc.update("A1", [sheets_sync.ALLOC_HEADERS], value_input_option="USER_ENTERED")

    ws_allotted = sheets_sync._get_or_create_tab(ss, sheets_sync.ALLOTTED_TAB, sheets_sync.ALLOTTED_HEADERS)
    ws_allotted.clear()
    ws_allotted.update("A1", [sheets_sync.ALLOTTED_HEADERS], value_input_option="USER_ENTERED")

    print(f"Initialized isolated test Google Sheet {sheet_id} with 40 registrations and 45 rooms.")


if __name__ == "__main__":
    main()

"""
Seed 2,000 mock registrations (pay_0001 .. pay_2000) into the Registrations tab
and append enough rooms/beds across existing Boys & Girls hostel tabs, continuing
from the last Room Number in each hostel tab.

Usage:
  set GOOGLE_SERVICE_ACCOUNT_FILE=C:/path/to/service-account.json
  d:/iitb_hospi_web/.venv/Scripts/python.exe scripts/seed_2000_mock_sheet.py --sheet-id <GOOGLE_SHEET_ID>

Optional flags:
  --count 2000         Number of mock registrations (default: 2000)
  --start 1            Starting index (default: 1 -> pay_0001)
  --seed 42            RNG seed for reproducible random counts/hostels
  --dry-run            Print summary without writing to Google Sheets
"""

import argparse
from datetime import datetime, timedelta
import os
import random
import re
import sys

WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

from allocator import plan_gender
import sheets_sync
from room_ids import room_id


def _build_registrations(start_idx, count, headers, seed):
    rng = random.Random(seed)
    base_dt = datetime(2026, 11, 27, 0, 11, 18)
    hdr_lower = [str(h).strip().lower() for h in headers]

    rows = []
    total_males = 0
    total_females = 0
    for offset in range(count):
        idx = start_idx + offset
        pid = f"pay_{idx:04d}"
        # Mix of Boys-only (~45%), Girls-only (~25%), and Mixed (~30%)
        kind = rng.random()
        if kind < 0.45:
            males = rng.randint(1, 4)
            females = 0
        elif kind < 0.70:
            males = 0
            females = rng.randint(1, 4)
        else:
            males = rng.randint(1, 3)
            females = rng.randint(1, 3)

        total_males += males
        total_females += females

        team_name = f"Team {idx:04d}" if (males + females) > 1 and rng.random() < 0.7 else ""
        phone = f"91{rng.randint(7000000000, 9999999999)}"
        reg_dt = base_dt + timedelta(seconds=offset * 7)
        reg_str = f"{reg_dt:%Y-%m-%d} {reg_dt.hour}:{reg_dt.minute:02d}:{reg_dt.second:02d}"

        record = {
            "payment id": pid,
            "name": f"Test User {idx}",
            "email": f"test{idx}@techfest.org",
            "team name": team_name,
            "phone": phone,
            "total males": males,
            "total females": females,
            "ticket type": "Group Booking",
            "amount": "",
            "status": "registration",
            "registered at": reg_str,
            "qr generated": "No",
            "merged into": "",
        }
        rows.append([record.get(col, "") for col in hdr_lower])

    return rows, total_males, total_females


def _infer_pw_prefix(existing_rows, hostel_name):
    for r in existing_rows:
        pw = str(r.get("Password") or r.get("Room Password") or "").strip()
        m = re.match(r"^(pwd_[A-Za-z0-9]+_)\d+$", pw)
        if m:
            return m.group(1)
    clean = re.sub(r"[^A-Za-z0-9]", "", hostel_name)[:2] or "Ho"
    return f"pwd_{clean}_"


def _row_from_headers(headers, values_by_lower):
    out = []
    for h in headers:
        key = str(h).strip().lower()
        out.append(values_by_lower.get(key, ""))
    return out


def main():
    parser = argparse.ArgumentParser(description="Seed 2000 mock registrations and hostel rooms into Google Sheets.")
    parser.add_argument("--sheet-id", default="", help="Google Sheet ID (or set GOOGLE_SHEET_ID / TEST_GOOGLE_SHEET_ID)")
    parser.add_argument("--count", type=int, default=2000, help="Number of registrations to generate (default: 2000)")
    parser.add_argument("--rooms", type=int, default=0, help="Exact number of new rooms to append across hostels (0 = auto-fit)")
    parser.add_argument("--start", type=int, default=1, help="Starting ID number (default: 1)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    parser.add_argument("--dry-run", action="store_true", help="Compute and print plan without modifying Google Sheets")
    parser.add_argument("--allot", action="store_true", help="Also allot rooms for pay_XXXX registrations")
    parser.add_argument("--allot-only", action="store_true", help="Skip seeding and allot existing pay_XXXX registrations")
    args = parser.parse_args()

    sheet_id = (
        args.sheet_id
        or os.environ.get("GOOGLE_SHEET_ID", "")
        or os.environ.get("TEST_GOOGLE_SHEET_ID", "")
    ).strip()
    if not sheet_id:
        print("ERROR: Pass --sheet-id <ID> or set GOOGLE_SHEET_ID.", file=sys.stderr)
        sys.exit(1)
    os.environ["GOOGLE_SHEET_ID"] = sheet_id

    if not sheets_sync.is_configured():
        print("ERROR: Set GOOGLE_SERVICE_ACCOUNT_FILE or GOOGLE_SERVICE_ACCOUNT_JSON.", file=sys.stderr)
        sys.exit(1)

    ss = sheets_sync._get_spreadsheet()

    # 1. Read existing Registrations tab & preserve non-colliding rows
    ws_reg = sheets_sync._get_or_create_tab(ss, "Registrations", sheets_sync.REG_HEADERS)
    reg_vals = ws_reg.get_all_values()
    reg_headers = [str(h).strip() for h in reg_vals[0]] if reg_vals else list(sheets_sync.REG_HEADERS)
    if not reg_vals:
        ws_reg.update("A1", [reg_headers], value_input_option="USER_ENTERED")

    new_reg_rows, total_males, total_females = _build_registrations(
        args.start, args.count, reg_headers, args.seed
    )
    new_pids = {f"pay_{args.start + i:04d}" for i in range(args.count)}

    pid_col = next((i for i, h in enumerate(reg_headers) if h.strip().lower() == "payment id"), 0)
    preserved = []
    for r in (reg_vals[1:] if len(reg_vals) > 1 else []):
        if not any(str(c).strip() for c in r):
            continue
        pid = str(r[pid_col]).strip() if pid_col < len(r) else ""
        if pid in new_pids:
            continue
        padded = list(r) + [""] * max(0, len(reg_headers) - len(r))
        preserved.append(padded[: len(reg_headers)])

    all_reg_rows = [reg_headers] + preserved + new_reg_rows

    # 2. Inspect existing hostel tabs and compute how many rooms/beds to append
    room_ws = sheets_sync._rooms_worksheets(ss)
    if not room_ws:
        print("ERROR: No hostel room worksheets found in this spreadsheet.", file=sys.stderr)
        sys.exit(1)

    batch_res = ss.values_batch_get([f"'{ws.title}'!A:Z" for ws in room_ws])
    vrs = batch_res.get("valueRanges", [])

    boys_tabs = []
    girls_tabs = []
    for ws, vr in zip(room_ws, vrs):
        vals = vr.get("values", [])
        headers = [str(h).strip() for h in vals[0]] if vals else list(sheets_sync.ROOM_HEADERS)
        recs = sheets_sync._rows_to_records(vals)
        tab_name = str(ws.title).strip()
        hostel_name = tab_name
        htype = "Boys"
        max_room = 100
        existing_beds = 0
        for rec in recs:
            h_val = str(rec.get("Hostel Name") or rec.get("Hostel") or "").strip()
            if h_val:
                hostel_name = h_val
            t_val = str(rec.get("Hostel Type") or rec.get("Type") or "").strip().lower()
            if t_val in ("girls", "girl", "female", "f"):
                htype = "Girls"
            elif t_val in ("boys", "boy", "male", "m"):
                htype = "Boys"
            label = room_id(rec.get("Room Number"))
            # This mock generator appends numeric labels only; never parse A001 as 1.
            if label.isascii() and label.isdecimal():
                max_room = max(max_room, int(label))
            cap = sheets_sync._to_int(rec.get("Capacity") or rec.get("Beds"), default=0)
            bed = sheets_sync._to_int(rec.get("Bed"), default=cap)
            existing_beds += max(0, min(cap, bed))

        info = {
            "ws": ws,
            "tab_name": tab_name,
            "headers": headers,
            "hostel_name": hostel_name,
            "htype": htype,
            "next_room": max_room + 1,
            "pw_prefix": _infer_pw_prefix(recs, hostel_name),
            "existing_beds": existing_beds,
            "new_rows": [],
            "added_beds": 0,
        }
        if htype == "Girls":
            girls_tabs.append(info)
        else:
            boys_tabs.append(info)

    rng = random.Random(args.seed + 1)

    def _plan_rooms_for_gender(tabs, needed_beds, exact_rooms=0):
        if not tabs:
            return
        if exact_rooms > 0:
            for _ in range(exact_rooms):
                t = rng.choice(tabs)
                cap = rng.choice([2, 3, 3, 4])
                rn = t["next_room"]
                t["next_room"] += 1
                pw = f"{t['pw_prefix']}{rn}"
                row_map = {
                    "hostel name": t["hostel_name"],
                    "hostel": t["hostel_name"],
                    "room number": rn,
                    "hostel type": t["htype"],
                    "type": t["htype"],
                    "capacity": cap,
                    "beds": cap,
                    "bed": cap,
                    "lock put": "TRUE",
                    "password": pw,
                    "room password": pw,
                    "cleaning": "TRUE",
                }
                t["new_rows"].append(_row_from_headers(t["headers"], row_map))
                t["added_beds"] += cap
            return
        if needed_beds <= 0:
            return
        already = sum(t["existing_beds"] for t in tabs)
        to_add = max(0, needed_beds - already)
        # Add +10% buffer so every group fits cleanly even with room-size fragmentation
        target_add = int(to_add * 1.10) + 15 if to_add > 0 else 0
        added = 0
        while added < target_add:
            t = rng.choice(tabs)
            cap = rng.choice([2, 3, 3, 4])
            rn = t["next_room"]
            t["next_room"] += 1
            pw = f"{t['pw_prefix']}{rn}"
            row_map = {
                "hostel name": t["hostel_name"],
                "hostel": t["hostel_name"],
                "room number": rn,
                "hostel type": t["htype"],
                "type": t["htype"],
                "capacity": cap,
                "beds": cap,
                "bed": cap,
                "lock put": "TRUE",
                "password": pw,
                "room password": pw,
                "cleaning": "TRUE",
            }
            t["new_rows"].append(_row_from_headers(t["headers"], row_map))
            t["added_beds"] += cap
            added += cap

    if args.rooms > 0:
        total_people = max(1, total_males + total_females)
        boys_rooms = round(args.rooms * (total_males / total_people)) if boys_tabs and girls_tabs else (args.rooms if boys_tabs else 0)
        girls_rooms = args.rooms - boys_rooms if girls_tabs else 0
        _plan_rooms_for_gender(boys_tabs, total_males, exact_rooms=boys_rooms)
        _plan_rooms_for_gender(girls_tabs, total_females, exact_rooms=girls_rooms)
    else:
        _plan_rooms_for_gender(boys_tabs, total_males)
        _plan_rooms_for_gender(girls_tabs, total_females)

    print(
        f"Prepared {args.count} registrations ({new_reg_rows[0][pid_col]} .. {new_reg_rows[-1][pid_col]}): "
        f"{total_males} Boys, {total_females} Girls (preserved {len(preserved)} existing rows)."
    )
    for t in boys_tabs + girls_tabs:
        print(
            f"  [{t['htype']}] {t['tab_name']} ({t['hostel_name']}): "
            f"existing_beds={t['existing_beds']}, adding {len(t['new_rows'])} rooms (+{t['added_beds']} beds)"
        )

    if args.dry_run:
        print("Dry-run mode: no changes written to Google Sheets.")
        return

    if not args.allot_only:
        ws_reg.clear()
        ws_reg.update("A1", all_reg_rows, value_input_option="USER_ENTERED")
        print(f"Updated Registrations tab ({len(all_reg_rows) - 1} total rows).")

        for t in boys_tabs + girls_tabs:
            if t["new_rows"]:
                t["ws"].append_rows(t["new_rows"], value_input_option="USER_ENTERED")
                print(f"Appended {len(t['new_rows'])} rooms to '{t['tab_name']}'.")

    if args.allot or args.allot_only:
        _allot_mock_ids_in_sheet(ss, args.start, args.count)


def _allot_mock_ids_in_sheet(ss, start_idx, count):
    """Allot rooms for pay_XXXX registrations directly in Google Sheets using allocator.plan_gender."""
    target_pids = [f"pay_{start_idx + i:04d}" for i in range(count)]
    target_set = set(target_pids)

    ws_reg = sheets_sync._get_or_create_tab(ss, "Registrations", sheets_sync.REG_HEADERS)
    reg_recs = sheets_sync._rows_to_records(ws_reg.get_all_values())
    reg_by_pid = {
        str(r.get("Payment ID", "")).strip(): r
        for r in reg_recs
        if str(r.get("Payment ID", "")).strip()
    }

    ws_alloc = sheets_sync._get_or_create_tab(ss, sheets_sync.ALLOC_TAB, sheets_sync.ALLOC_HEADERS)
    alloc_recs = sheets_sync._rows_to_records(ws_alloc.get_all_values())
    alloc_map = {}
    already_allotted = set()
    for al in alloc_recs:
        h = str(al.get("Hostel Name", "")).strip()
        rn = room_id(al.get("Room Number"))
        if not h or not rn:
            continue
        mems = [str(al.get(f"Mem {i}", "")).strip() or None for i in range(1, 6)]
        alloc_map[(h, rn)] = mems
        for m in mems:
            if m:
                already_allotted.add(m)

    room_recs = sheets_sync.read_room_records(ss)
    rooms_by_gender = {"Boys": [], "Girls": []}
    room_lookup = {}
    for idx, rm in enumerate(room_recs):
        h = str(rm.get("Hostel Name", "")).strip()
        rn = room_id(rm.get("Room Number"))
        if not h or not rn:
            continue
        htype = "Girls" if str(rm.get("Hostel Type") or rm.get("Type") or "").strip().lower().startswith("g") else "Boys"
        cap_raw = sheets_sync._to_int(rm.get("Capacity") or rm.get("Beds"), default=0)
        bed_val = sheets_sync._to_int(rm.get("Bed"), default=cap_raw)
        if not sheets_sync._to_bool(rm.get("Cleaning")) or not sheets_sync._to_bool(rm.get("Lock Put")):
            continue
        if bed_val < cap_raw or cap_raw <= 0:
            continue
        cap = min(cap_raw, bed_val, 5)
        mems = list(alloc_map.get((h, rn), [None] * 5))
        used = sum(1 for m in mems if m)
        pwd = str(rm.get("Password") or rm.get("Room Password") or "").strip()
        r_obj = {
            "hostel": h,
            "room": rn,
            "type": htype,
            "cap": cap,
            "password": pwd,
            "members": mems,
            "free": max(cap - used, 0),
            "has_row": (h, rn) in alloc_map,
            "horder": idx,
        }
        rooms_by_gender[htype].append(r_obj)
        room_lookup[(h, rn)] = r_obj

    ws_allotted = sheets_sync._get_or_create_tab(ss, sheets_sync.ALLOTTED_TAB, sheets_sync.ALLOTTED_HEADERS)
    existing_allotted = sheets_sync._rows_to_records(ws_allotted.get_all_values())
    allotted_rows = [
        [r.get(h, "") for h in sheets_sync.ALLOTTED_HEADERS]
        for r in existing_allotted
        if str(r.get("Payment ID", "")).strip()
    ]

    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    allotted_count = 0
    failed_count = 0

    for pid in target_pids:
        if pid in already_allotted:
            continue
        reg = reg_by_pid.get(pid)
        if not reg:
            continue
        males = sheets_sync._to_int(reg.get("Total Males"), default=0)
        females = sheets_sync._to_int(reg.get("Total Females"), default=0)
        if males + females <= 0:
            continue

        plans = []
        ok = True
        for gender, n in (("Boys", males), ("Girls", females)):
            if n == 0:
                continue
            p = plan_gender(rooms_by_gender[gender], n)
            if p is None:
                ok = False
                break
            plans.append((gender, p))

        if not ok:
            failed_count += 1
            continue

        given_rooms = []
        for _, p in plans:
            for room, take in p:
                rem = take
                for i in range(5):
                    if rem and not room["members"][i]:
                        room["members"][i] = pid
                        rem -= 1
                room["free"] -= take
                room["has_row"] = True
                alloc_map[(room["hostel"], room["room"])] = room["members"]
                given_rooms.append((room, take))

        rooms_summary = ", ".join(
            f"{rm['hostel']} - {rm['room']} ({tk} {'bed' if tk == 1 else 'beds'})"
            for rm, tk in given_rooms
        )
        pw_summary = ", ".join(
            f"{rm['hostel']} {rm['room']}: {rm['password']}"
            for rm, _ in given_rooms if rm["password"]
        )
        name = str(reg.get("Name", "")).strip() or pid
        team = str(reg.get("Team Name", "")).strip() or name
        email = str(reg.get("Email", "")).strip()
        allotted_rows.append([
            pid, team, name, email, males, females, males + females,
            "", rooms_summary, pw_summary, "", now_str, now_str,
        ])
        allotted_count += 1

    alloc_rows = [
        [h, rn, *(mems[i] or "" for i in range(5))]
        for (h, rn), mems in sorted(alloc_map.items())
        if any(mems)
    ]
    ws_alloc.clear()
    ws_alloc.update("A1", [sheets_sync.ALLOC_HEADERS] + alloc_rows, value_input_option="USER_ENTERED")

    ws_allotted.clear()
    ws_allotted.update("A1", [sheets_sync.ALLOTTED_HEADERS] + allotted_rows, value_input_option="USER_ENTERED")

    full_rooms = {
        (rm["hostel"], rm["room"])
        for g in ("Boys", "Girls")
        for rm in rooms_by_gender[g]
        if rm["cap"] > 0 and rm["free"] <= 0
    }
    sheets_sync._sync_room_full_colors(ss, full_rooms)
    print(
        f"Allotted {allotted_count} registrations (skipped/failed={failed_count}); "
        f"wrote {len(alloc_rows)} Allotments rows, {len(allotted_rows)} Allotted Rooms rows, "
        f"and highlighted {len(full_rooms)} full rooms green."
    )


if __name__ == "__main__":
    main()

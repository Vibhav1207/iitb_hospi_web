"""Validate and import registration CSVs without changing allotment state."""

import csv
import hashlib
import io
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation


MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_CSV_ROWS = 10_000
HEADERS = (
    "Name", "Email", "Team Name", "Phone",
    "Total Males", "Total Females", "Ticket Type", "Amount",
    "Status", "Registered At",
)
SYSTEM_HEADERS = ("QR Generated", "Merged Into")
REQUIRED_HEADERS = ("Email", "Name", "Total Males", "Total Females")
MAX_LENGTHS = {
    "Name": 100, "Email": 150, "Team Name": 100,
    "Phone": 15, "Ticket Type": 50, "Status": 30,
}


class CsvImportError(ValueError):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.errors = errors or []


def _parse_count(value, label, row_number, errors):
    if not re.fullmatch(r"\d+", value):
        errors.append(f"Row {row_number}: {label} must be a whole number of 0 or more.")
        return 0
    number = int(value)
    if number > 100_000:
        errors.append(f"Row {row_number}: {label} is too large.")
    return number


def _parse_amount(value, row_number, errors):
    if not value:
        return None
    try:
        amount = Decimal(value)
        if not amount.is_finite() or amount < 0 or amount > Decimal("99999999.99") or amount.as_tuple().exponent < -2:
            raise InvalidOperation
        return amount
    except InvalidOperation:
        errors.append(f"Row {row_number}: Amount must be a nonnegative number with at most two decimals.")
        return None


def _parse_registered_at(value, row_number, errors):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        errors.append(f"Row {row_number}: Registered At must use YYYY-MM-DD or YYYY-MM-DD HH:MM:SS.")
        return None


def parse_registration_csv(data):
    """Return validated rows; QR Generated and Merged Into remain server managed."""
    if not data:
        raise CsvImportError("The CSV file is empty.")
    if len(data) > MAX_CSV_BYTES:
        raise CsvImportError("CSV must be 5 MB or smaller.")
    try:
        text = data.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        if reader.fieldnames is None:
            raise CsvImportError("The CSV needs a header row.")
        headers = [str(name or "").strip() for name in reader.fieldnames]
        if len(headers) != len(set(headers)):
            raise CsvImportError("The CSV has duplicate column names.")
        missing = [name for name in REQUIRED_HEADERS if name not in headers]
        if missing:
            raise CsvImportError("Missing required columns: " + ", ".join(missing) + ".")
        unknown = [name for name in headers if name not in HEADERS + SYSTEM_HEADERS]
        if unknown:
            raise CsvImportError("Unrecognized columns: " + ", ".join(unknown) + ".")
        reader.fieldnames = headers

        records = []
        errors = []
        seen_ids = set()
        for row_number, raw in enumerate(reader, start=2):
            if row_number - 1 > MAX_CSV_ROWS:
                raise CsvImportError("CSV may contain at most 10,000 bookings.")
            if None in raw:
                errors.append(f"Row {row_number}: more values than columns.")
                continue
            values = {name: str(raw.get(name) or "").strip() for name in HEADERS}
            if not any(values.values()):
                continue
            values["Email"] = values["Email"].lower()
            pid, name = values["Email"], values["Name"]
            if not pid:
                errors.append(f"Row {row_number}: Registered email is required.")
            elif pid in seen_ids:
                errors.append(f"Row {row_number}: duplicate registered email {pid} in this CSV.")
            if pid and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", pid):
                errors.append(f"Row {row_number}: registered email is invalid.")
            seen_ids.add(pid)
            if not name:
                errors.append(f"Row {row_number}: Name is required.")
            for field, length in MAX_LENGTHS.items():
                if len(values[field]) > length:
                    errors.append(f"Row {row_number}: {field} exceeds {length} characters.")
            males = _parse_count(values["Total Males"], "Total Males", row_number, errors)
            females = _parse_count(values["Total Females"], "Total Females", row_number, errors)
            if males + females == 0:
                errors.append(f"Row {row_number}: a booking must contain at least one person.")
            amount = _parse_amount(values["Amount"], row_number, errors)
            registered_at = _parse_registered_at(values["Registered At"], row_number, errors)
            records.append({
                "payment_id": pid, "name": name, "email": values["Email"] or None,
                "team": values["Team Name"] or None, "phone": values["Phone"] or None,
                "males": males, "females": females,
                "ticket_type": values["Ticket Type"] or None, "amount": amount,
                "status": values["Status"] or None, "registered_at": registered_at,
            })
        if errors:
            raise CsvImportError(f"CSV has {len(errors)} validation error(s). Nothing was imported.", errors[:25])
        if not records:
            raise CsvImportError("The CSV has no registration rows.")
        return records
    except (UnicodeDecodeError, csv.Error) as exc:
        raise CsvImportError(f"Could not read the CSV as UTF-8: {exc}.") from exc


def registration_key_for_email(cur, email):
    """Keep existing keys; assign a bounded internal key only for a new email."""
    email = email.strip().lower()
    cur.execute('SELECT "Payment ID" FROM public.registrations WHERE "Email" = %s', (email,))
    existing = cur.fetchone()
    if existing:
        return existing[0]
    key = "reg_" + hashlib.sha256(email.encode()).hexdigest()[:40]
    cur.execute('SELECT "Email" FROM public.registrations WHERE "Payment ID" = %s', (key,))
    collision = cur.fetchone()
    if collision and collision[0] != email:
        raise ValueError("Internal registration key collision; import cancelled")
    return key


def registration_keys_for_emails(cur, emails):
    """Resolve a snapshot in at most two queries on the caller's transaction."""
    emails = sorted({email.strip().lower() for email in emails if email and email.strip()})
    if not emails:
        return {}
    cur.execute('SELECT "Email", "Payment ID" FROM public.registrations WHERE "Email" = ANY(%s)', (emails,))
    keys = dict(cur.fetchall())
    new_keys = {email: "reg_" + hashlib.sha256(email.encode()).hexdigest()[:40]
                for email in emails if email not in keys}
    if new_keys:
        cur.execute('SELECT "Payment ID", "Email" FROM public.registrations WHERE "Payment ID" = ANY(%s)',
                    (list(new_keys.values()),))
        occupied = dict(cur.fetchall())
        if len(set(new_keys.values())) != len(new_keys) or any(
            key in occupied and occupied[key] != email for email, key in new_keys.items()
        ):
            raise ValueError("Internal registration key collision; import cancelled")
    keys.update(new_keys)
    return keys


def upsert_registrations(cur, records):
    """Add or update bookings, preserving QR/merge state and allotted headcounts."""
    for row in records:
        row["payment_id"] = registration_key_for_email(cur, row["email"])
    pids = [row["payment_id"] for row in records]
    cur.execute(
        'SELECT "Payment ID", "Total Males", "Total Females" FROM public.registrations '
        'WHERE "Payment ID" = ANY(%s)', (pids,),
    )
    existing = {pid: (int(males), int(females)) for pid, males, females in cur.fetchall()}
    changed_counts = [
        row["payment_id"] for row in records
        if row["payment_id"] in existing
        and existing[row["payment_id"]] != (row["males"], row["females"])
    ]
    if changed_counts:
        cur.execute(
            'SELECT "Payment ID", "Merged Into" FROM public.registrations '
            'WHERE "Merged Into" IS NOT NULL OR "Payment ID" = ANY(%s)',
            (changed_counts,),
        )
        merged_into_by_pid = {pid: merged_into for pid, merged_into in cur.fetchall()}
        related_by_root = {}
        for pid in changed_counts:
            root = merged_into_by_pid.get(pid) or pid
            related_by_root[pid] = {root} | {
                child for child, parent in merged_into_by_pid.items() if parent == root
            }
        related = set().union(*related_by_root.values())
        cur.execute(
            'SELECT DISTINCT r."Payment ID" FROM public.allocations a '
            'CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"]) '
            'AS member(email) JOIN public.registrations r ON r."Email"=member.email '
            'WHERE r."Payment ID" = ANY(%s)',
            (list(related),),
        )
        occupied = {row[0] for row in cur.fetchall()}
        if occupied:
            blocked = sorted(
                pid for pid in changed_counts
                if related_by_root[pid] & occupied
            )
            if blocked:
                raise CsvImportError(
                    "Cannot change male/female counts for an allotted booking. No rows were imported.",
                    ["Allotted booking: " + pid for pid in blocked[:25]],
                )

    params = [(
        row["payment_id"], row["name"], row["email"], row["team"], row["phone"],
        row["males"], row["females"], row["ticket_type"], row["amount"],
        row["status"], row["registered_at"],
    ) for row in records]
    cur.executemany(
        'INSERT INTO public.registrations '
        '("Payment ID", "Name", "Email", "Team Name", "Phone", "Total Males", '
        '"Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated") '
        'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, \'No\') '
        'ON CONFLICT ("Email") DO UPDATE SET '
        '"Name" = EXCLUDED."Name", "Email" = EXCLUDED."Email", '
        '"Team Name" = EXCLUDED."Team Name", "Phone" = EXCLUDED."Phone", '
        '"Total Males" = EXCLUDED."Total Males", '
        '"Total Females" = EXCLUDED."Total Females", '
        '"Ticket Type" = EXCLUDED."Ticket Type", "Amount" = EXCLUDED."Amount", '
        '"Status" = EXCLUDED."Status", "Registered At" = EXCLUDED."Registered At"',
        params,
    )
    cur.execute(
        "INSERT INTO public.app_settings (key, value, updated_at) "
        "VALUES ('registrations_source', 'csv', NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = 'csv', updated_at = NOW()"
    )
    return {"inserted": len(records) - len(existing), "updated": len(existing)}

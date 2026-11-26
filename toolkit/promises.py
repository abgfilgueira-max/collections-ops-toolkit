"""Turn a payment-promise export into the CRM import file.

Business rules:
  1. Every promise is imported except the ones whose status is not Pending or
     Overdue: Cancelled promises never reach the CRM.
  2. Staggered commitments come as one row per instalment, each with its own
     date and amount, and are imported that way.
  3. The account comes from "Product number" (kept as written, leading zeros
     included).
  4. The note says where the promise came from, built from "Channel" and
     "Direction" ("Promise closed by bot - Call outbound"), plus the discount
     detail when the export has one.
  5. Phone: "Contact phone"; if empty (chat channel), "Phone (registry)"; if
     both are empty the promise is imported anyway with a blank phone. A leading
     0 is added and the phone is written as text.
  6. "Load date" is the day the promise was registered.
  7. Phones outside 10-12 digits are imported but listed for manual review.
  8. Rows without account, promise date or amount are left out and reported.
"""
import datetime as dt

from . import spreadsheet as ss

VALID_STATUSES = {"pending", "overdue"}
NOTE = "Promise closed by bot"
AGENT = "bot"
OUTPUT_COLUMNS = ["Account", "Load date", "Promise date", "Amount", "Phone", "Notes", "Agent"]
STAGGERED_TYPES = {"initial instalment", "top-up instalment"}

ALIASES = {
    "account":       ["Product number", "Product no", "Account", "Account number"],
    "phone_registry": ["Phone (registry)", "Registry phone"],
    "phone_contact": ["Contact phone", "Phone (contact)"],
    "promise_date":  ["Promise date"],
    "amount":        ["Amount"],
    "status":        ["Status"],
    "registered":    ["Registered", "Registered at", "Registration date"],
    "channel":       ["Channel"],
    "direction":     ["Direction"],
    "type":          ["Type"],
    "agreement_type": ["Agreement type"],
    "discount":      ["Discount %", "Discount"],
    "original_debt": ["Original debt"],
}
REQUIRED = ["account", "phone_registry", "phone_contact", "promise_date", "amount", "status", "registered"]


def read_export(source):
    headers, rows = ss.read_sheet(source)
    if not headers:
        raise ss.InvalidSheet("The file is empty.")
    return rows, ss.map_columns(headers, ALIASES, REQUIRED)


def with_zero(num) -> str:
    s = str(num)
    return s if s.startswith("0") else "0" + s


def _phone(row, pos):
    contact = ss.number(ss.value(row, pos, "phone_contact"))
    if contact and contact > 0:
        return int(round(contact)), False
    registry = ss.number(ss.value(row, pos, "phone_registry"))
    if registry and registry > 0:
        return int(round(registry)), True
    return None, False


def _account(row, pos):
    raw = ss.value(row, pos, "account")
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return raw


def _note(row, pos):
    channel = ss.text(ss.value(row, pos, "channel")) or ""
    direction = (ss.text(ss.value(row, pos, "direction")) or "").lower()
    if channel and direction:
        base = f"{NOTE} - {channel.capitalize()} {direction}"
    elif channel or direction:
        base = f"{NOTE} - {(channel or direction).capitalize()}"
    else:
        base = NOTE
    discount = ss.number(ss.value(row, pos, "discount"))
    if discount:
        kind = ss.text(ss.value(row, pos, "agreement_type")) or "With discount"
        base += f" - {kind} {discount:g}%"
        debt = ss.number(ss.value(row, pos, "original_debt"))
        if debt:
            base += f" - debt {debt:,.0f}"
    return base


def is_importable_status(status) -> bool:
    return str(status or "").strip().lower() in VALID_STATUSES


def transform(export, day=None):
    """Return (output_rows, summary). `day` limits the run to promises registered that day."""
    rows, pos = export
    out, missing, odd_phones = [], [], []
    no_date = cancelled = from_registry = staggered = no_phone = read = 0
    by_day = {}
    for row in rows:
        registered = ss.day_of(ss.value(row, pos, "registered"))
        if day is not None and registered != day:
            continue
        read += 1
        if registered is None:
            no_date += 1
            continue
        if not is_importable_status(ss.value(row, pos, "status")):
            cancelled += 1
            continue
        account = _account(row, pos)
        promise = ss.to_date(ss.value(row, pos, "promise_date"))
        amount = ss.number(ss.value(row, pos, "amount"))
        if account is None:
            missing.append(("(no account)", "account"))
            continue
        if promise is None:
            missing.append((account, "promise date"))
            continue
        if amount is None:
            missing.append((account, "amount"))
            continue
        phone, used_registry = _phone(row, pos)
        if phone is None:
            no_phone += 1
        else:
            if not 10 <= len(str(phone)) <= 12:
                odd_phones.append((account, len(str(phone))))
            from_registry += used_registry
        if str(ss.value(row, pos, "type") or "").strip().lower() in STAGGERED_TYPES:
            staggered += 1
        by_day[registered] = by_day.get(registered, 0) + 1
        out.append([account, dt.datetime.combine(registered, dt.time.min), promise,
                    int(round(amount)), None if phone is None else with_zero(phone),
                    _note(row, pos), AGENT])
    days = sorted(by_day)
    summary = {
        "read": read, "no_date": no_date, "cancelled": cancelled, "missing_data": len(missing),
        "phones_to_review": len(odd_phones), "phone_from_registry": from_registry,
        "no_phone": no_phone, "staggered": staggered, "imported": len(out),
        "total_amount": float(sum(r[3] for r in out)),
        "from": days[0].isoformat() if days else None, "to": days[-1].isoformat() if days else None,
    }
    return out, summary


def build_workbook(out_rows):
    wb, ws = ss.new_workbook("Promises", OUTPUT_COLUMNS, [14, 14, 14, 12, 16, 48, 10])
    for r in out_rows:
        ws.append(r)
    for n in range(2, ws.max_row + 1):
        ws.cell(row=n, column=2).number_format = "dd/mm/yyyy"
        ws.cell(row=n, column=3).number_format = "dd/mm/yyyy"
        ws.cell(row=n, column=4).number_format = "#,##0.00"
        ws.cell(row=n, column=5).number_format = "@"        # text, so the leading 0 survives
    return wb

"""Outbound campaigns: schema, queue, sending window, pacing and exclusions.

State lives in SQLite on purpose: a drip campaign of tens of thousands of
messages must survive a closed window, a reboot or a power cut. Every recipient
is marked the moment the provider confirms it, so after a restart the engine
knows exactly where it stopped.

Two different ways of keeping someone out of a campaign:
  * Exclusions are by ACCOUNT or by NUMBER and belong to the day's work (a file
    of accounts that paid, a portfolio withdrawal...). They can target one
    campaign, one portfolio or every campaign.
  * The blacklist (see blacklist.py) is by destination and permanent.
"""
import datetime as dt
import json
import os
import re
import sqlite3

CHANNELS = ("sms", "mail", "whatsapp", "voice")
PHONE_CHANNELS = ("sms", "whatsapp", "voice")
STATUSES = ("draft", "running", "paused", "finished", "expired")
FAILURES_TO_PAUSE = 10
VALID_MAIL = re.compile(r"^[^@\s]+@[^@\s.]+\.[^@\s]{2,}$")
VARIABLE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  channel TEXT NOT NULL,
  portfolio TEXT,
  body TEXT NOT NULL,
  subject TEXT,
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL,
  days TEXT NOT NULL DEFAULT '12345',
  hour_start TEXT NOT NULL DEFAULT '09:00',
  hour_end TEXT NOT NULL DEFAULT '20:00',
  per_hour INTEGER NOT NULL DEFAULT 600,
  status TEXT NOT NULL DEFAULT 'draft',
  next_at TEXT,
  failures INTEGER NOT NULL DEFAULT 0,
  dry_run INTEGER NOT NULL DEFAULT 0,
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recipients (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  account TEXT,
  destination TEXT NOT NULL,
  dest_key TEXT NOT NULL,
  data TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  sort_order INTEGER NOT NULL,
  response TEXT,
  sent_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_recipients_queue ON recipients (campaign_id, status, sort_order);
CREATE INDEX IF NOT EXISTS ix_recipients_key ON recipients (dest_key);
CREATE TABLE IF NOT EXISTS exclusions (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER,
  portfolio TEXT,
  account TEXT,
  dest_key TEXT,
  loaded TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blacklist (
  id INTEGER PRIMARY KEY,
  dest_key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  reason TEXT,
  source TEXT,
  loaded TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS campaign_log (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER,
  at TEXT NOT NULL,
  what TEXT NOT NULL
);
"""


class CampaignError(ValueError):
    pass


def default_db_path():
    return os.environ.get("TOOLKIT_DB_PATH") or os.path.join(os.getcwd(), "toolkit.db")


def connect(path=None):
    con = sqlite3.connect(path or default_db_path(), timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=20000")
    con.executescript(SCHEMA)
    return con


def now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


def stamp(moment=None) -> str:
    return (moment or now()).strftime("%Y-%m-%d %H:%M:%S")


def log(con, campaign_id, what):
    con.execute("INSERT INTO campaign_log (campaign_id, at, what) VALUES (?,?,?)",
                (campaign_id, stamp(), what))


# --- Destinations -------------------------------------------------------------
def digits(raw) -> str:
    return re.sub(r"\D", "", str(raw or ""))


def clean_destination(raw, channel: str) -> str:
    """The destination as it is sent, or '' when unusable."""
    if raw is None:
        return ""
    if channel == "mail":
        s = str(raw).strip()
        return s if VALID_MAIL.match(s) else ""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    d = digits(raw)
    return d if 8 <= len(d) <= 15 else ""


def phone_key(raw) -> str:
    """One canonical form of a phone number, used only to COMPARE numbers.

    The same mobile is written many ways (country code, mobile prefix 9, trunk
    zero, local mobile prefix 15 after the area code). A person who asks not to
    be contacted will write it in any of them, so comparisons must match.
    """
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    elif isinstance(raw, str) and raw.strip().endswith(".0"):
        raw = raw.strip()[:-2]
    d = digits(raw)
    if not d:
        return ""
    if d.startswith("54"):
        d = d[2:]
        if d.startswith("9"):
            d = d[1:]
    d = d.lstrip("0")
    if len(d) in (11, 12):
        for area in (2, 3, 4):
            if d[area:area + 2] == "15" and len(d) - 2 == 10:
                d = d[:area] + d[area + 2:]
                break
    return d[-10:] if len(d) > 10 else d


def destination_key(raw) -> str:
    """Mail in lower case, or the canonical phone. Channel-independent on purpose."""
    s = str(raw or "").strip()
    if "@" in s:
        return s.lower()
    return phone_key(s)


# --- Messages -----------------------------------------------------------------
def render(template: str, row: dict) -> str:
    """Replace {{column}} with the row value (case-insensitive column match)."""
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    return VARIABLE.sub(lambda m: "" if lower.get(m.group(1).lower()) is None
                        else str(lower.get(m.group(1).lower())), template or "")


# --- Create -------------------------------------------------------------------
def create(con, name, channel, body, recipients, start_date, end_date, subject=None,
           portfolio=None, days="12345", hour_start="09:00", hour_end="20:00",
           per_hour=600, dry_run=False):
    """Create a campaign. `recipients` is a list of dicts with 'account', 'destination' and data.

    Blacklisted destinations and current exclusions never enter the queue; the
    same destination is queued once.
    """
    from . import blacklist

    if channel not in CHANNELS:
        raise CampaignError(f"Unknown channel: {channel}")
    if not (str(start_date) <= str(end_date)):
        raise CampaignError("The end date is before the start date.")
    con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute("""INSERT INTO campaigns (name, channel, portfolio, body, subject, start_date,
                               end_date, days, hour_start, hour_end, per_hour, status, dry_run, created)
                             VALUES (?,?,?,?,?,?,?,?,?,?,?,'draft',?,?)""",
                          (name, channel, portfolio, body, subject, str(start_date), str(end_date), days,
                           hour_start, hour_end, int(per_hour), int(bool(dry_run)), stamp()))
        cid = cur.lastrowid
        cleaned = []
        for r in recipients:
            dest = clean_destination(r.get("destination"), "mail" if channel == "mail" else "sms")
            if dest:
                cleaned.append((r, dest, destination_key(dest)))
        blocked = blacklist.blocked_among(con, [k for _, _, k in cleaned])
        excluded_accounts, excluded_keys = _exclusions_for(con, cid, portfolio, stamp())
        summary = {"received": len(recipients), "invalid": len(recipients) - len(cleaned),
                   "blacklisted": 0, "excluded": 0, "duplicates": 0, "queued": 0}
        seen = set()
        for order, (r, dest, key) in enumerate(cleaned):
            account = str(r.get("account") or "") or None
            if key in blocked:
                summary["blacklisted"] += 1
                continue
            if (account and account in excluded_accounts) or key in excluded_keys:
                summary["excluded"] += 1
                continue
            if key in seen:
                summary["duplicates"] += 1
                continue
            seen.add(key)
            con.execute("""INSERT INTO recipients (campaign_id, account, destination, dest_key, data, sort_order)
                           VALUES (?,?,?,?,?,?)""",
                        (cid, account, dest, key, json.dumps(r, ensure_ascii=False, default=str), order))
            summary["queued"] += 1
        log(con, cid, f"created: {summary}")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return cid, summary


def set_status(con, campaign_id, status):
    if status not in STATUSES:
        raise CampaignError(f"Unknown status: {status}")
    con.execute("UPDATE campaigns SET status=?, failures=0 WHERE id=?", (status, campaign_id))
    log(con, campaign_id, f"status -> {status}")


def get(con, campaign_id):
    row = con.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    return dict(row) if row else None


def counts(con, campaign_id):
    return {r["status"]: r["n"] for r in con.execute(
        "SELECT status, COUNT(*) AS n FROM recipients WHERE campaign_id=? GROUP BY status", (campaign_id,))}


def running(con):
    return [dict(r) for r in con.execute("SELECT * FROM campaigns WHERE status='running' ORDER BY id")]


# --- Window and pacing --------------------------------------------------------
def _hm(s):
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def in_window(c, moment=None) -> bool:
    """Is this moment inside the campaign dates, weekdays and hours?"""
    moment = moment or now()
    day = moment.date().isoformat()
    if not (c["start_date"] <= day <= c["end_date"]):
        return False
    if str(moment.isoweekday()) not in c["days"]:
        return False
    return _hm(c["hour_start"]) <= moment.time() < _hm(c["hour_end"])


def next_opening(c, moment=None):
    """When the window opens again; None once it never will (the campaign is over)."""
    moment = moment or now()
    end = dt.date.fromisoformat(c["end_date"])
    day = max(moment.date(), dt.date.fromisoformat(c["start_date"]))
    for _ in range(400):
        if day > end:
            return None
        if str(day.isoweekday()) in c["days"]:
            opening = dt.datetime.combine(day, _hm(c["hour_start"]))
            closing = dt.datetime.combine(day, _hm(c["hour_end"]))
            if moment < opening:
                return opening
            if moment < closing:
                return moment
        day += dt.timedelta(days=1)
    return None


def interval(c) -> float:
    """Seconds between one message and the next, from the requested speed."""
    return 3600.0 / max(1, int(c["per_hour"]))


# --- Queue --------------------------------------------------------------------
def take(con, campaign_id, how_many=1):
    """Pop the next recipients, mark them 'sending' and return them with the message rendered."""
    c = get(con, campaign_id)
    if not c:
        return []
    con.execute("BEGIN IMMEDIATE")
    rows = con.execute("""SELECT id, account, destination, dest_key, data, attempts FROM recipients
                          WHERE campaign_id=? AND status='pending' ORDER BY sort_order LIMIT ?""",
                       (campaign_id, max(1, int(how_many)))).fetchall()
    if rows:
        marks = ",".join("?" * len(rows))
        con.execute(f"UPDATE recipients SET status='sending' WHERE id IN ({marks})", [r["id"] for r in rows])
    con.execute("COMMIT")
    out = []
    for r in rows:
        data = json.loads(r["data"])
        out.append({"id": r["id"], "account": r["account"], "destination": r["destination"],
                    "dest_key": r["dest_key"], "attempts": r["attempts"],
                    "subject": render(c["subject"] or "", data), "text": render(c["body"], data)})
    return out


def give_back(con, recipient_id):
    con.execute("UPDATE recipients SET status='pending' WHERE id=? AND status='sending'", (recipient_id,))


def mark(con, recipient_id, ok: bool, response: str, retry=False):
    if ok:
        status = "sent"
    else:
        status = "pending" if retry else "failed"
    con.execute("""UPDATE recipients SET status=?, response=?, attempts=attempts+1,
                   sent_at=CASE WHEN ? THEN ? ELSE sent_at END WHERE id=?""",
                (status, str(response or "")[:300], int(ok), stamp(), recipient_id))


def rescue_stuck(con):
    """Recipients left 'sending' by a crash go back to the queue."""
    return con.execute("UPDATE recipients SET status='pending' WHERE status='sending'").rowcount or 0


def save_next(con, campaign_id, moment):
    con.execute("UPDATE campaigns SET next_at=? WHERE id=?", (stamp(moment), campaign_id))


def close_if_done(con, campaign_id):
    c = get(con, campaign_id)
    if not c or c["status"] != "running":
        return False
    pending = con.execute("""SELECT COUNT(*) FROM recipients WHERE campaign_id=?
                             AND status IN ('pending','sending')""", (campaign_id,)).fetchone()[0]
    if pending == 0:
        con.execute("UPDATE campaigns SET status='finished' WHERE id=?", (campaign_id,))
        log(con, campaign_id, "finished: queue empty")
        return True
    if next_opening(c) is None:
        con.execute("UPDATE campaigns SET status='expired' WHERE id=?", (campaign_id,))
        log(con, campaign_id, f"expired with {pending} pending")
        return True
    return False


def count_failure(con, campaign_id) -> int:
    con.execute("UPDATE campaigns SET failures=failures+1 WHERE id=?", (campaign_id,))
    return con.execute("SELECT failures FROM campaigns WHERE id=?", (campaign_id,)).fetchone()[0]


def clear_failures(con, campaign_id):
    con.execute("UPDATE campaigns SET failures=0 WHERE id=?", (campaign_id,))


def pause_for_failures(con, campaign_id, reason):
    cur = con.execute("UPDATE campaigns SET status='paused' WHERE id=? AND status='running'", (campaign_id,))
    if cur.rowcount:
        log(con, campaign_id, f"PAUSED automatically: {reason}. Pending recipients are kept.")
        return True
    return False


# --- Exclusions ---------------------------------------------------------------
def add_exclusions(con, accounts=(), destinations=(), campaign_id=None, portfolio=None):
    """Exclude accounts and/or destinations from one campaign, one portfolio or all of them.

    Pending recipients that match leave the queue immediately.
    """
    loaded = stamp()
    accs = [str(a).strip() for a in accounts if str(a or "").strip()]
    keys = [k for k in (destination_key(d) for d in destinations) if k]
    con.executemany("INSERT INTO exclusions (campaign_id, portfolio, account, loaded) VALUES (?,?,?,?)",
                    [(campaign_id, portfolio, a, loaded) for a in accs])
    con.executemany("INSERT INTO exclusions (campaign_id, portfolio, dest_key, loaded) VALUES (?,?,?,?)",
                    [(campaign_id, portfolio, k, loaded) for k in keys])
    removed = 0
    for c in con.execute("SELECT id, portfolio FROM campaigns").fetchall():
        if campaign_id is not None and c["id"] != campaign_id:
            continue
        if campaign_id is None and portfolio and c["portfolio"] != portfolio:
            continue
        for chunk_start in range(0, max(len(accs), len(keys)), 200):
            a = accs[chunk_start:chunk_start + 200]
            k = keys[chunk_start:chunk_start + 200]
            if a:
                removed += con.execute(
                    f"""UPDATE recipients SET status='excluded' WHERE campaign_id=? AND status='pending'
                        AND account IN ({','.join('?' * len(a))})""", (c["id"], *a)).rowcount or 0
            if k:
                removed += con.execute(
                    f"""UPDATE recipients SET status='excluded' WHERE campaign_id=? AND status='pending'
                        AND dest_key IN ({','.join('?' * len(k))})""", (c["id"], *k)).rowcount or 0
    return {"accounts": len(accs), "destinations": len(keys), "removed_from_queues": removed}


def _exclusions_for(con, campaign_id, portfolio, created):
    applies = "(campaign_id=? OR (campaign_id IS NULL AND (portfolio IS NULL OR portfolio=?)))"
    accounts = {r[0] for r in con.execute(
        f"SELECT account FROM exclusions WHERE {applies} AND account IS NOT NULL", (campaign_id, portfolio))}
    keys = {r[0] for r in con.execute(
        f"SELECT dest_key FROM exclusions WHERE {applies} AND dest_key IS NOT NULL", (campaign_id, portfolio))}
    return accounts, keys


def filter_excluded(con, campaign_id, taken):
    """Last check before delivery: an exclusion loaded a second ago must still apply."""
    if not taken:
        return [], 0
    c = get(con, campaign_id)
    accounts, keys = _exclusions_for(con, campaign_id, c["portfolio"] if c else None, "")
    keep, out = [], []
    for t in taken:
        (out if (t.get("account") in accounts or t.get("dest_key") in keys) else keep).append(t)
    con.executemany("UPDATE recipients SET status='excluded' WHERE id=?", [(t["id"],) for t in out])
    return keep, len(out)

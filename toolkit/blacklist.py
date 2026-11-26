"""Do-not-contact list: a destination that enters here receives nothing again.

Not by SMS, not by mail, not by WhatsApp, not by a voice call: not in this
campaign nor in one created next year. It answers "stop writing to me", a
written complaint, or the number of a deceased person.

Why it is separate from exclusions: exclusions are by ACCOUNT and belong to the
day; this is by DESTINATION and is permanent. The account can change and the
holder may have a different debt next year, but the request not to be
contacted still stands.

It is keyed by the canonical destination (campaigns.destination_key), not by
channel, so one phone number blocks every phone-based channel no matter how the
number was written.

It is applied at two moments, on purpose:
  * when a campaign is created, so blacklisted destinations never enter the queue;
  * right before every batch is delivered, so a number added while a campaign
    is running is not sent the message scheduled five minutes later.
"""
import re

from .campaigns import destination_key, stamp

MAX_MANUAL = 500


class InvalidList(ValueError):
    pass


def _split(raw):
    return [t.strip() for t in re.split(r"[\n,;\t]+", raw or "") if t.strip()]


def add(con, entries, reason=None, source=None):
    """Add destinations (text pasted one per line, or a list). Return a summary."""
    items = _split(entries) if isinstance(entries, str) else list(entries or [])
    if not items:
        raise InvalidList("Nothing to add.")
    if len(items) > MAX_MANUAL and source is None:
        raise InvalidList(f"Up to {MAX_MANUAL} at a time by hand; import a file for more.")
    summary = {"added": 0, "repeated": 0, "invalid": 0}
    new_keys = []
    con.execute("BEGIN IMMEDIATE")
    try:
        for raw in items:
            key = destination_key(raw)
            if not key or ("@" not in key and len(key) < 8):
                summary["invalid"] += 1
                continue
            if con.execute("SELECT 1 FROM blacklist WHERE dest_key=?", (key,)).fetchone():
                summary["repeated"] += 1
                continue
            con.execute("INSERT INTO blacklist (dest_key, kind, reason, source, loaded) VALUES (?,?,?,?,?)",
                        (key, "mail" if "@" in key else "phone", (reason or "").strip() or None, source, stamp()))
            new_keys.append(key)
            summary["added"] += 1
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    summary["removed_from_queues"] = _remove_from_queues(con, new_keys)
    summary["total"] = count(con)
    return summary


def _remove_from_queues(con, keys):
    """Pending recipients that match leave every queue, in every campaign and channel."""
    removed = 0
    for i in range(0, len(keys), 200):
        chunk = keys[i:i + 200]
        removed += con.execute(
            f"""UPDATE recipients SET status='blacklisted'
                WHERE status IN ('pending','sending') AND dest_key IN ({','.join('?' * len(chunk))})""",
            chunk).rowcount or 0
    return removed


def is_blocked(con, destination) -> bool:
    key = destination_key(destination)
    return bool(key) and con.execute("SELECT 1 FROM blacklist WHERE dest_key=?", (key,)).fetchone() is not None


def blocked_among(con, keys):
    keys = [k for k in keys if k]
    out = set()
    for i in range(0, len(keys), 200):
        chunk = keys[i:i + 200]
        out |= {r[0] for r in con.execute(
            f"SELECT dest_key FROM blacklist WHERE dest_key IN ({','.join('?' * len(chunk))})", chunk)}
    return out


def filter_batch(con, taken):
    """Drop blacklisted recipients from a batch about to be delivered. Return (keep, removed)."""
    keys = [t.get("dest_key") or destination_key(t.get("destination")) for t in taken]
    blocked = blocked_among(con, keys)
    if not blocked:
        return taken, 0
    keep, out = [], []
    for t, k in zip(taken, keys):
        (out if k in blocked else keep).append(t)
    con.executemany("UPDATE recipients SET status='blacklisted' WHERE id=?", [(t["id"],) for t in out])
    return keep, len(out)


def count(con) -> int:
    return con.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0]


def listing(con, search=None, page=1, per_page=50):
    page, per_page = max(1, int(page)), min(500, max(1, int(per_page)))
    where, args = "", []
    if search:
        where, args = " WHERE dest_key LIKE ?", ["%" + re.sub(r"[^\w@.+-]", "", str(search)) + "%"]
    total = con.execute("SELECT COUNT(*) FROM blacklist" + where, args).fetchone()[0]
    rows = con.execute("SELECT * FROM blacklist" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                       (*args, per_page, (page - 1) * per_page)).fetchall()
    return {"total": total, "page": page, "rows": [dict(r) for r in rows]}


def remove(con, ids):
    """Remove entries. Nobody goes back to a queue automatically: that is a manual decision."""
    ids = [int(i) for i in ids or []]
    if not ids:
        return 0
    return con.execute(f"DELETE FROM blacklist WHERE id IN ({','.join('?' * len(ids))})", ids).rowcount or 0

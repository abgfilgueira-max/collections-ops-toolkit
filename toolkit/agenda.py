"""Daily task agenda per analyst, to tick off.

An administrator defines recurring tasks once ("Load the promise import, every
business day, before 10:00") and each analyst sees them on the days they apply.
Analysts can add their own tasks for a day.

Some tasks tick themselves: if a task says "auto: Promise import" and that user
ran the promise import today (the portal logs it in the `events` table), it
shows as done without anyone remembering to tick it.

Schedule rule (`rule` field):
  business            every business day (holidays file applies)
  daily               every day
  week:1,3,5          those weekdays (1 = Monday ... 7 = Sunday)
  month:1,15          those days of the month
  month:first_business / month:last_business
  date:2026-01-20     once; if not done it keeps showing as overdue afterwards
  monthly             once per month, any day
  occasional          whenever needed; listed apart, never "due"

Monthly reminders with a day (month:N, first/last business) appear that day and,
if not done, keep showing as overdue until the end of the month. Ticked once in
the month, they count as done for the whole month.

Who (`assignee`): "*" is the whole team; otherwise comma-separated users. Each
user ticks their own: one person doing it does not tick it for another.
"""
import datetime as dt
import sqlite3

from . import business_days

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  detail TEXT,
  assignee TEXT NOT NULL DEFAULT '*',
  rule TEXT NOT NULL DEFAULT 'business',
  due_time TEXT,
  auto TEXT,
  sort INTEGER DEFAULT 100,
  active INTEGER DEFAULT 1,
  own INTEGER DEFAULT 0,
  created_by TEXT,
  created TEXT
);
CREATE TABLE IF NOT EXISTS ticks (
  task_id INTEGER NOT NULL,
  user TEXT NOT NULL,
  day TEXT NOT NULL,
  at TEXT NOT NULL,
  note TEXT,
  PRIMARY KEY (task_id, user, day)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  user TEXT NOT NULL,
  action TEXT NOT NULL,
  at TEXT NOT NULL
);
"""


class AgendaError(ValueError):
    pass


def connect(path):
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def validate_rule(rule):
    r = (rule or "").strip().lower().replace(" ", "")
    if r in ("business", "daily", "monthly", "occasional"):
        return r
    kind, _, rest = r.partition(":")
    try:
        if kind == "week":
            days = sorted({int(x) for x in rest.split(",") if x})
            if days and all(1 <= x <= 7 for x in days):
                return "week:" + ",".join(map(str, days))
        elif kind == "month":
            if rest in ("first_business", "last_business"):
                return r
            days = sorted({int(x) for x in rest.split(",") if x})
            if days and all(1 <= x <= 31 for x in days):
                return "month:" + ",".join(map(str, days))
        elif kind == "date":
            return "date:" + dt.date.fromisoformat(rest).isoformat()
    except ValueError:
        pass
    raise AgendaError(f"Unknown schedule rule: {rule!r}")


def applies(rule, day, holidays=frozenset()):
    """Does a task with this rule fall on `day`?"""
    kind, _, rest = (rule or "business").partition(":")
    if kind in ("monthly", "occasional"):
        return False                      # listed in their own blocks
    if kind == "daily":
        return True
    if kind == "business":
        return business_days.is_business_day(day, holidays)
    if kind == "week":
        return str(day.isoweekday()) in rest.split(",")
    if kind == "month":
        if rest == "first_business":
            return day == business_days.first_business_day(day, holidays)
        if rest == "last_business":
            return day == business_days.last_business_day(day, holidays)
        return str(day.day) in rest.split(",")
    if kind == "date":
        return rest == day.isoformat()
    return False


def _passed_this_month(rule, day, holidays):
    d = day.replace(day=1)
    while d < day:
        if applies(rule, d, holidays):
            return True
        d += dt.timedelta(days=1)
    return False


def _for_user(assignee, user):
    if (assignee or "*").strip() == "*":
        return True
    return user.lower() in [p.strip().lower() for p in assignee.split(",")]


def add_task(con, title, rule="business", assignee="*", due_time=None, auto=None, detail=None,
             created_by=None, own=False):
    if not (title or "").strip():
        raise AgendaError("The task needs a title.")
    cur = con.execute("""INSERT INTO tasks (title, detail, assignee, rule, due_time, auto, own, created_by, created)
                         VALUES (?,?,?,?,?,?,?,?,?)""",
                      (title.strip(), detail, assignee or "*", validate_rule(rule), due_time, auto,
                       int(own), created_by, dt.datetime.now().isoformat(timespec="seconds")))
    return cur.lastrowid


def log_event(con, user, action, at=None):
    """The portal calls this when a user runs a tool; agenda tasks with `auto` read it."""
    con.execute("INSERT INTO events (user, action, at) VALUES (?,?,?)",
                (user, action, (at or dt.datetime.now()).isoformat(sep=" ", timespec="seconds")))


def _actions_of(con, user, day):
    return {r["action"]: r["m"] for r in con.execute(
        """SELECT action, MIN(at) AS m FROM events WHERE user=? AND at >= ? AND at < ? GROUP BY action""",
        (user, day.isoformat(), (day + dt.timedelta(days=1)).isoformat()))}


def day_view(con, user, day=None, today=None, holidays=None, now=None):
    """The agenda of `user` for `day` (today by default)."""
    today = today or dt.date.today()
    day = day or today
    holidays = business_days.load_holidays() if holidays is None else holidays
    now = now or dt.datetime.now()
    tasks = con.execute("SELECT * FROM tasks WHERE active=1 ORDER BY sort, due_time, id").fetchall()
    ticks = {r["task_id"]: dict(r) for r in con.execute(
        "SELECT * FROM ticks WHERE user=? AND day=?", (user, day.isoformat()))}
    month_ticks = {}
    for r in con.execute("SELECT * FROM ticks WHERE user=? AND day>=? AND day<=? ORDER BY day",
                         (user, day.replace(day=1).isoformat(), day.isoformat())):
        month_ticks.setdefault(r["task_id"], dict(r))
    ever_done = {r[0] for r in con.execute("SELECT task_id FROM ticks WHERE user=?", (user,))}
    actions = _actions_of(con, user, day)

    out = []
    for t in tasks:
        if not _for_user(t["assignee"], user):
            continue
        kind, _, rest = t["rule"].partition(":")
        overdue = False
        if not applies(t["rule"], day, holidays):
            if kind == "date" and rest < day.isoformat() and t["id"] not in ever_done and day == today:
                overdue = True
            elif (kind == "month" and day == today and t["id"] not in month_ticks
                  and _passed_this_month(t["rule"], day, holidays)):
                overdue = True
            else:
                continue
        tick = ticks.get(t["id"]) or (month_ticks.get(t["id"]) if kind == "month" else None)
        done_by = None
        if tick:
            done_by = "manual"
        elif t["auto"] and t["auto"] in actions:
            done_by = "auto"
            tick = {"at": actions[t["auto"]]}
        late = bool(not tick and t["due_time"] and day == today and now.strftime("%H:%M") > t["due_time"])
        out.append({"id": t["id"], "title": t["title"], "rule": t["rule"], "due_time": t["due_time"] or "",
                    "done": bool(tick), "done_by": done_by, "overdue": overdue and not tick,
                    "late": late or (overdue and not tick)})
    return {"user": user, "day": day.isoformat(), "business_day": business_days.is_business_day(day, holidays),
            "tasks": out, "done": sum(1 for x in out if x["done"]), "total": len(out)}


def tick(con, user, task_id, done=True, day=None, note=None, today=None):
    today = today or dt.date.today()
    day = day or today
    if day > today:
        raise AgendaError("A task cannot be ticked for a day that has not come yet.")
    t = con.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
    if t is None or not _for_user(t["assignee"], user):
        raise AgendaError("That task is not on your agenda.")
    if done:
        con.execute("INSERT OR REPLACE INTO ticks (task_id, user, day, at, note) VALUES (?,?,?,?,?)",
                    (t["id"], user, day.isoformat(), dt.datetime.now().isoformat(timespec="seconds"),
                     (note or "").strip()[:300] or None))
    elif t["rule"] == "monthly" or t["rule"].startswith("month:"):
        start = day.replace(day=1)
        end = (start + dt.timedelta(days=32)).replace(day=1)
        con.execute("DELETE FROM ticks WHERE task_id=? AND user=? AND day>=? AND day<?",
                    (t["id"], user, start.isoformat(), end.isoformat()))
    else:
        con.execute("DELETE FROM ticks WHERE task_id=? AND user=? AND day=?", (t["id"], user, day.isoformat()))

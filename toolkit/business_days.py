"""Business days: Monday to Friday, minus the holidays listed in a JSON file.

The file (TOOLKIT_HOLIDAYS_FILE, default data/holidays.example.json) is a list
of ISO dates, or of objects with a "date" key.
"""
import datetime as dt
import json
import os
from pathlib import Path

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "data" / "holidays.example.json"


def load_holidays(path=None):
    path = Path(path or os.environ.get("TOOLKIT_HOLIDAYS_FILE") or DEFAULT_FILE)
    if not path.exists():
        return set()
    out = set()
    for item in json.loads(path.read_text(encoding="utf-8")):
        raw = item.get("date") if isinstance(item, dict) else item
        try:
            out.add(dt.date.fromisoformat(str(raw)[:10]))
        except ValueError:
            continue
    return out


def is_business_day(day, holidays) -> bool:
    return day.isoweekday() <= 5 and day not in holidays


def first_business_day(day, holidays):
    d = day.replace(day=1)
    while not is_business_day(d, holidays):
        d += dt.timedelta(days=1)
    return d


def last_business_day(day, holidays):
    d = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    while not is_business_day(d, holidays):
        d -= dt.timedelta(days=1)
    return d

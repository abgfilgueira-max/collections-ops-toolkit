"""Business rules of the toolkit, tested against synthetic data only."""
import datetime as dt
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from toolkit import agenda, blacklist, campaigns, drip, names, promises  # noqa: E402

EXAMPLES = ROOT / "examples"
MONDAY = dt.datetime(2026, 1, 12, 11, 0)


@pytest.fixture
def con(tmp_path):
    c = campaigns.connect(tmp_path / "test.db")
    yield c
    c.close()


def make_campaign(con, channel, recipients, **kw):
    kw.setdefault("start_date", "2026-01-01")
    kw.setdefault("end_date", "2026-12-31")
    kw.setdefault("per_hour", 3600)
    cid, summary = campaigns.create(con, f"{channel} test", channel, "Hi {{name}}", recipients, **kw)
    campaigns.set_status(con, cid, "running")
    return cid, summary


# --- Names ----------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("GARCIA JUAN CARLOS", "Juan Carlos Garcia"),
    ("DE LA FUENTE MARIA", "Maria de la Fuente"),
    ("MARTIN GOMEZ JUAN", "Juan Martin Gomez"),        # a surname that is also a given name
    ("GOMEZ MARIA DEL CAR", "Maria del Car Gomez"),    # truncated by the source system
    ("SALVO CLARA E", "Clara Salvo"),                  # lone initial dropped
    ("CLARA SALVO", "Clara Salvo"),                    # already in speaking order
])
def test_names_flip(raw, expected):
    assert names.NameFlipper().flip(raw)[0] == expected


def test_unresolved_name_is_left_unchanged():
    text, usable = names.NameFlipper().flip("XQZW YYYY")
    assert text == "XQZW YYYY" and usable is False


# --- Promise import ---------------------------------------------------------------
def test_cancelled_promises_are_not_imported():
    export = promises.read_export(EXAMPLES / "promise_export.csv")
    rows, pos = export
    cancelled = sum(1 for r in rows if str(r[pos["status"]]).lower() == "cancelled")
    out, summary = promises.transform(export)
    assert cancelled > 0
    assert summary["cancelled"] == cancelled
    assert summary["imported"] == len(rows) - cancelled
    cancelled_accounts = {r[pos["account"]] for r in rows if str(r[pos["status"]]).lower() == "cancelled"}
    assert not cancelled_accounts & {r[0] for r in out}


def test_only_pending_and_overdue_are_importable():
    assert promises.is_importable_status("Pending")
    assert promises.is_importable_status("overdue ")
    for status in ("Cancelled", "Paid", "", None):
        assert not promises.is_importable_status(status)


def test_promise_phone_falls_back_to_registry_and_keeps_leading_zero():
    out, summary = promises.transform(promises.read_export(EXAMPLES / "promise_export.csv"))
    assert all(r[4] is None or r[4].startswith("0") for r in out)
    assert all(r[5].startswith("Promise closed by bot") for r in out)


# --- Blacklist: blocks in every channel -----------------------------------------------
def test_blacklisted_phone_never_enters_any_phone_channel(con):
    blacklist.add(con, "+54 9 999 123-4567", reason="asked not to be contacted")
    for channel in campaigns.PHONE_CHANNELS:
        cid, summary = make_campaign(con, channel, [
            {"account": "ACC1", "destination": "0999 1234567", "name": "A"},   # same number, other format
            {"account": "ACC2", "destination": "9997654321", "name": "B"},
        ])
        assert summary["blacklisted"] == 1, channel
        assert summary["queued"] == 1, channel


def test_blacklisted_mail_never_enters_mail_channel(con):
    blacklist.add(con, ["Person01@Example.com"])
    cid, summary = make_campaign(con, "mail", [{"account": "ACC1", "destination": "person01@example.com"},
                                                {"account": "ACC2", "destination": "person02@example.com"}])
    assert summary["blacklisted"] == 1 and summary["queued"] == 1


def test_blacklist_added_while_running_stops_pending_in_all_campaigns(con):
    ids = [make_campaign(con, ch, [{"account": "ACC9", "destination": "9990000009", "name": "C"}])[0]
           for ch in campaigns.PHONE_CHANNELS]
    result = blacklist.add(con, ["999-000-0009"])
    assert result["removed_from_queues"] == len(ids)
    provider = drip.DryRunProvider()
    drip.lap(con, provider, moment=MONDAY)
    assert provider.sent == []


def test_blacklist_checked_right_before_delivery(con):
    cid, _ = make_campaign(con, "sms", [{"account": "ACC1", "destination": "9991112222", "name": "D"}])
    taken = campaigns.take(con, cid, 5)
    con.execute("INSERT INTO blacklist (dest_key, kind, loaded) VALUES (?, 'phone', 'now')",
                (campaigns.destination_key("9991112222"),))
    keep, removed = blacklist.filter_batch(con, taken)
    assert keep == [] and removed == 1


# --- Exclusions and drip pacing -----------------------------------------------------
def test_exclusion_by_account_and_by_number(con):
    cid, _ = make_campaign(con, "sms", [{"account": "ACC1", "destination": "9990000001", "name": "E"},
                                         {"account": "ACC2", "destination": "9990000002", "name": "F"},
                                         {"account": "ACC3", "destination": "9990000003", "name": "G"}])
    r = campaigns.add_exclusions(con, accounts=["ACC1"], destinations=["+54 9 999 000-0002"])
    assert r["removed_from_queues"] == 2
    provider = drip.DryRunProvider()
    drip.lap(con, provider, moment=MONDAY)
    assert [d for _, d, _ in provider.sent] == ["9990000003"]


def test_nothing_is_sent_outside_the_window(con):
    make_campaign(con, "sms", [{"account": "ACC1", "destination": "9990000001", "name": "H"}])
    provider = drip.DryRunProvider()
    sunday = dt.datetime(2026, 1, 11, 11, 0)
    late = dt.datetime(2026, 1, 12, 21, 30)
    assert drip.lap(con, provider, moment=sunday) == 0
    assert drip.lap(con, provider, moment=late) == 0
    assert provider.sent == []


def test_backlog_is_capped_not_dumped(con):
    recipients = [{"account": f"ACC{i}", "destination": f"99900{i:05d}", "name": "I"} for i in range(50)]
    cid, _ = make_campaign(con, "sms", recipients, per_hour=60)       # one per minute
    con.execute("UPDATE campaigns SET next_at=? WHERE id=?", ("2026-01-12 09:00:00", cid))
    provider = drip.DryRunProvider()
    sent = drip.lap(con, provider, moment=MONDAY, tick=1.0)            # two hours "late"
    assert sent <= max(2, int(1.0 / campaigns.interval(campaigns.get(con, cid)) * drip.ACCELERATION) + 1)


def test_campaign_pauses_after_repeated_provider_failures(con):
    class Down:
        def send_batch(self, channel, items):
            raise drip.ProviderError("provider down")
    cid, _ = make_campaign(con, "sms", [{"account": f"A{i}", "destination": f"99911{i:05d}"} for i in range(30)])
    moment = MONDAY
    for _ in range(campaigns.FAILURES_TO_PAUSE):
        con.execute("UPDATE campaigns SET next_at=NULL WHERE id=?", (cid,))
        drip.lap(con, Down(), moment=moment)
    assert campaigns.get(con, cid)["status"] == "paused"
    assert campaigns.counts(con, cid).get("sent", 0) == 0


def test_phone_key_matches_common_formats():
    key = campaigns.phone_key("9991234567")
    for raw in ("+54 9 999 123-4567", "0999 1234567", "999-123-4567", 9991234567.0):
        assert campaigns.phone_key(raw) == key


# --- Agenda -------------------------------------------------------------------------
def test_agenda_rules():
    holidays = {dt.date(2026, 5, 1)}
    friday_holiday = dt.date(2026, 5, 1)
    assert not agenda.applies("business", friday_holiday, holidays)
    assert agenda.applies("daily", friday_holiday, holidays)
    assert agenda.applies("week:1,3", dt.date(2026, 1, 12))
    assert agenda.applies("month:first_business", dt.date(2026, 5, 4), holidays)
    assert agenda.applies("month:last_business", dt.date(2026, 1, 30))
    with pytest.raises(agenda.AgendaError):
        agenda.validate_rule("someday")


def test_agenda_auto_tick_and_no_future_ticks(tmp_path):
    con = agenda.connect(tmp_path / "agenda.db")
    today = dt.date(2026, 1, 12)
    tid = agenda.add_task(con, "Load the promise import", rule="business", auto="Promise import")
    agenda.add_task(con, "Only for someone else", assignee="analyst_b")
    view = agenda.day_view(con, "analyst_a", today, today=today, holidays=set())
    assert [t["title"] for t in view["tasks"]] == ["Load the promise import"]
    assert view["tasks"][0]["done"] is False
    agenda.log_event(con, "analyst_a", "Promise import", at=dt.datetime(2026, 1, 12, 9, 30))
    view = agenda.day_view(con, "analyst_a", today, today=today, holidays=set())
    assert view["tasks"][0]["done_by"] == "auto"
    with pytest.raises(agenda.AgendaError):
        agenda.tick(con, "analyst_a", tid, day=today + dt.timedelta(days=1), today=today)

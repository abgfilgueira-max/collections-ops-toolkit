"""The drip engine: sends campaign messages at a steady pace instead of all at once.

One thread, one lap per second. On every lap, for every running campaign:
is it inside its window? has the interval since the last message passed? If
both are yes, it takes the next recipients from the queue and delivers them.

What happens after an outage:
  * State is in the database, so on start the engine finds running campaigns
    and continues where it stopped; recipients left half-way go back to the queue.
  * It never "catches up" by dumping the backlog: it may run at most ACCELERATION
    times the configured speed, and a larger backlog is dropped (the pace
    restarts from the moment it came back).

Before every batch it re-checks exclusions and the blacklist, so an account or
number added a minute ago is never sent the next scheduled message.

Providers implement `send_batch(channel, items) -> {recipient_id: (ok, detail)}`
and may raise ProviderError for a whole-batch failure.
"""
import datetime as dt
import json
import os
import threading
import urllib.request

from . import blacklist, campaigns

TICK = float(os.environ.get("TOOLKIT_DRIP_TICK") or 1.0)
ACCELERATION = 3
MAX_PER_LAP = 200
NUMBER_REJECTIONS = ("invalid", "incompatib", "blacklist", "black list", "landline", "not mobile",
                     "blocked", "opt out", "optout", "unsubscribed")


class ProviderError(Exception):
    def __init__(self, message, retryable=True, no_credit=False):
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.no_credit = no_credit


class DryRunProvider:
    """Accepts everything and sends nothing. The default, and what the tests use."""

    def __init__(self):
        self.sent = []

    def send_batch(self, channel, items):
        self.sent.extend((channel, it["destination"], it["text"]) for it in items)
        return {it["id"]: (True, "dry run") for it in items}


class WebhookProvider:
    """POSTs each batch as JSON to the URL in TOOLKIT_PROVIDER_URL (a generic sms_provider/mail_provider)."""

    def __init__(self, url=None, auth_header=None):
        self.url = url or os.environ.get("TOOLKIT_PROVIDER_URL")
        self.auth_header = auth_header or os.environ.get("TOOLKIT_PROVIDER_AUTH_HEADER")
        if not self.url:
            raise ProviderError("TOOLKIT_PROVIDER_URL is not set", retryable=False)

    def send_batch(self, channel, items):
        body = json.dumps({"channel": channel, "messages": [
            {"id": it["id"], "to": it["destination"], "subject": it.get("subject"), "text": it["text"]}
            for it in items]}).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.auth_header:
            req.add_header("Authorization", self.auth_header)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                answer = json.loads(r.read().decode("utf-8") or "{}")
        except Exception as e:  # network or HTTP error: the whole batch failed
            raise ProviderError(f"provider unreachable: {type(e).__name__}") from None
        results = answer.get("results", {})
        return {it["id"]: (bool(results.get(str(it["id"]), {}).get("ok")),
                           results.get(str(it["id"]), {}).get("detail", "no answer"))
                for it in items}


def is_number_rejection(detail) -> bool:
    """A rejection caused by the recipient's number, not by the delivery itself."""
    t = str(detail or "").lower()
    return any(p in t for p in NUMBER_REJECTIONS)


def serve_campaign(con, c, provider, moment=None, tick=None, retries=0):
    """Handle one campaign for one lap. Return how many messages were delivered."""
    moment = moment or campaigns.now()
    tick = TICK if tick is None else tick
    if c.get("dry_run"):
        provider = DryRunProvider()
    if not campaigns.in_window(c, moment):
        opening = campaigns.next_opening(c, moment)
        if opening is None:
            campaigns.close_if_done(con, c["id"])
        else:
            campaigns.save_next(con, c["id"], opening)
        return 0

    nxt = c.get("next_at")
    try:
        nxt = dt.datetime.strptime(nxt, "%Y-%m-%d %H:%M:%S") if nxt else None
    except ValueError:
        nxt = None
    if nxt is None or nxt > moment + dt.timedelta(hours=24):
        nxt = moment
    if moment < nxt:
        return 0

    step = campaigns.interval(c)
    due = int((moment - nxt).total_seconds() / step) + 1
    cap = max(2, min(MAX_PER_LAP, int(tick / step * ACCELERATION) + 1))
    if due > cap:
        due = cap
        nxt = moment                       # the backlog is dropped, not recovered

    taken = campaigns.take(con, c["id"], due)
    if not taken:
        campaigns.close_if_done(con, c["id"])
        return 0
    taken, excluded = campaigns.filter_excluded(con, c["id"], taken)
    taken, blocked = blacklist.filter_batch(con, taken)
    if excluded or blocked:
        campaigns.log(con, c["id"], f"left the queue right before delivery: {excluded} excluded, {blocked} blacklisted")

    delivered = 0
    if taken:
        try:
            results = provider.send_batch(c["channel"], taken)
        except ProviderError as e:
            for t in taken:
                campaigns.mark(con, t["id"], False, e.message, retry=e.retryable and t["attempts"] < retries)
            if e.no_credit or campaigns.count_failure(con, c["id"]) >= campaigns.FAILURES_TO_PAUSE:
                campaigns.pause_for_failures(con, c["id"], e.message)
            return 0
        reasons, any_ok = [], False
        for t in taken:
            ok, detail = results.get(t["id"], (False, "provider did not answer for this one"))
            campaigns.mark(con, t["id"], ok, detail)
            if ok:
                any_ok = True
                delivered += 1
            else:
                reasons.append(detail)
        only_numbers = bool(reasons) and all(is_number_rejection(r) for r in reasons)
        if any_ok:
            campaigns.clear_failures(con, c["id"])
        elif not only_numbers and campaigns.count_failure(con, c["id"]) >= campaigns.FAILURES_TO_PAUSE:
            campaigns.pause_for_failures(con, c["id"], "no message accepted in the last batches")
            return delivered

    campaigns.save_next(con, c["id"], nxt + dt.timedelta(seconds=due * step))
    campaigns.close_if_done(con, c["id"])
    return delivered


def lap(con, provider, moment=None, tick=None):
    total = 0
    for c in campaigns.running(con):
        total += serve_campaign(con, c, provider, moment, tick)
    return total


class Engine:
    def __init__(self, db_path=None, provider=None):
        self.db_path = db_path
        self.provider = provider or DryRunProvider()
        self._stop = threading.Event()
        self._thread = None
        self.last_problem = None

    def _run(self):
        con = campaigns.connect(self.db_path)
        campaigns.rescue_stuck(con)
        while not self._stop.is_set():
            try:
                lap(con, self.provider)
            except Exception as e:  # one bad campaign must not stop the engine
                self.last_problem = f"{campaigns.stamp()} {type(e).__name__}: {e}"
            self._stop.wait(TICK)
        con.close()

    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="drip", daemon=True)
        self._thread.start()
        return self

    def stop(self, wait=3.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=wait)

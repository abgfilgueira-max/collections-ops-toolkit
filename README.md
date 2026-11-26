# collections-ops-toolkit

Small back-office tools for a debt-collection operation, behind a minimal Flask portal:

- **Name flipping**: turns `SURNAME GIVEN NAMES` (upper case, no comma) into speaking order.
- **Promise import**: converts a payment-promise export into a CRM import file.
- **Drip campaigns** (SMS, mail, WhatsApp, voice): steady-pace sending with exclusions and a do-not-contact list.
- **Daily agenda per analyst**: recurring tasks that each person ticks off, some ticked automatically.

> This is a cleaned-up extract of an internal platform that runs in production. Client, vendor and
> employee names, credentials, hosts and all real data were removed. Every file in `examples/` is
> synthetic.

## Run it

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
cp .env.example .env                             # adjust if needed
python scripts/make_examples.py                  # regenerates the synthetic examples
python app.py                                    # http://127.0.0.1:8800
pytest
```

The drip engine starts only with `TOOLKIT_DRIP_ENABLED=1`. Without `TOOLKIT_PROVIDER_URL` it uses a
dry-run provider that sends nothing. With it, every batch is POSTed as JSON to that URL; adapt
`toolkit/drip.py::WebhookProvider` to your `sms_provider` / `mail_provider`.

## Business rules

**Name flipping**
- The surname ends where the first known given name starts (from `data/first_names.txt`), never at the first word.
- Truncated names and lone initials are handled; names already in speaking order are only re-cased.
- Anything that cannot be resolved is left unchanged and reported, never guessed.

**Promise import**
- Only `Pending` and `Overdue` promises are imported; `Cancelled` ones never reach the CRM.
- Staggered commitments are imported one row per instalment.
- Phone: contact phone, else registry phone, else blank; written as text with a leading 0.
- Rows without account, promise date or amount are left out and counted.

**Campaigns**
- Messages go out only inside the campaign dates, weekdays and hours, at the configured messages per hour.
- After an outage the backlog is not dumped: at most 3× the configured speed, the rest is dropped.
- Exclusions (by account or by number; per campaign, per portfolio or global) and the do-not-contact
  list are applied when the campaign is created **and** again right before each batch is delivered.
- The do-not-contact list is keyed by destination, not channel: a blocked phone number is blocked for
  SMS, WhatsApp and voice, however it is written (country code, trunk zero, local mobile prefix).
- The same destination is queued once per campaign.
- After 10 consecutive failed batches (or a "no credit" answer) the campaign pauses itself; rejections
  caused by the recipient's number do not count toward that streak.

**Agenda**
- Rules: business days (with a holidays file), daily, weekdays, days of the month, first/last
  business day, a single date, monthly, occasional.
- Missed single-date and monthly tasks keep showing as overdue; a task cannot be ticked for a future day.
- A task with `auto` is ticked when the portal logged that action for that user that day.

## Layout

```
app.py                 Flask portal (all settings from environment variables)
toolkit/               names, promises, campaigns, blacklist, drip, agenda, business_days, spreadsheet
web/index.html         single-page UI
data/                  public given-name list, example holidays
examples/              synthetic input files (20 rows each)
scripts/make_examples.py
tests/
```

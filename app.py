"""Minimal web portal for the toolkit (Flask).

Run:  python app.py      then open http://127.0.0.1:8800 (host/port from .env)

Everything is configured with environment variables (see .env.example); no
setting lives in the code.
"""
import datetime as dt
import io
import os
from pathlib import Path

from flask import Flask, jsonify, request, send_file, send_from_directory

from toolkit import agenda, blacklist, campaigns, drip, names, promises, spreadsheet

ROOT = Path(__file__).resolve().parent
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _load_dotenv(path=ROOT / ".env"):
    """Tiny .env reader so the portal runs without extra dependencies."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


def create_app(db_path=None, agenda_db_path=None, provider=None, start_engine=None):
    _load_dotenv()
    app = Flask(__name__, static_folder=None)
    db = db_path or campaigns.default_db_path()
    agenda_db = agenda_db_path or os.environ.get("TOOLKIT_AGENDA_DB_PATH") or os.path.join(os.getcwd(), "agenda.db")

    def con():
        return campaigns.connect(db)

    def user():
        return (request.headers.get("X-User") or request.args.get("user") or "analyst").strip()

    def log_action(action):
        c = agenda.connect(agenda_db)
        try:
            agenda.log_event(c, user(), action)
        finally:
            c.close()

    def fail(e, status=400):
        return jsonify({"ok": False, "error": str(e)}), status

    @app.get("/")
    def index():
        return send_from_directory(ROOT / "web", "index.html")

    # --- Names ---------------------------------------------------------------
    @app.post("/api/names/flip")
    def names_flip():
        f = request.files.get("file")
        if not f:
            return fail("Attach a .xlsx or .csv file in 'file'.")
        try:
            headers, rows = spreadsheet.read_sheet(io.BytesIO(f.read()))
            out, summary = names.transform_rows(headers, rows, request.form.get("column"))
        except spreadsheet.InvalidSheet as e:
            return fail(e)
        log_action("Flip names")
        if request.args.get("summary"):
            return jsonify({"ok": True, "summary": summary})
        wb, ws = spreadsheet.new_workbook("Sheet1", [str(h) for h in headers])
        for r in out:
            ws.append(r)
        return send_file(io.BytesIO(spreadsheet.to_bytes(wb)), mimetype=XLSX,
                         as_attachment=True, download_name="names_flipped.xlsx")

    # --- Promise import ------------------------------------------------------
    @app.post("/api/promises/import")
    def promises_import():
        f = request.files.get("file")
        if not f:
            return fail("Attach the promise export in 'file'.")
        day = request.form.get("day")
        try:
            export = promises.read_export(io.BytesIO(f.read()))
            out, summary = promises.transform(export, dt.date.fromisoformat(day) if day else None)
        except (spreadsheet.InvalidSheet, ValueError) as e:
            return fail(e)
        log_action("Promise import")
        if request.args.get("summary"):
            return jsonify({"ok": True, "summary": summary})
        return send_file(io.BytesIO(spreadsheet.to_bytes(promises.build_workbook(out))), mimetype=XLSX,
                         as_attachment=True, download_name="promise_import.xlsx")

    # --- Blacklist -----------------------------------------------------------
    @app.get("/api/blacklist")
    def blacklist_list():
        c = con()
        try:
            return jsonify(blacklist.listing(c, request.args.get("q"), request.args.get("page", 1)))
        finally:
            c.close()

    @app.post("/api/blacklist")
    def blacklist_add():
        d = request.get_json(silent=True) or {}
        c = con()
        try:
            return jsonify({"ok": True, **blacklist.add(c, d.get("entries"), d.get("reason"))})
        except blacklist.InvalidList as e:
            return fail(e)
        finally:
            c.close()

    @app.delete("/api/blacklist")
    def blacklist_remove():
        d = request.get_json(silent=True) or {}
        c = con()
        try:
            return jsonify({"ok": True, "removed": blacklist.remove(c, d.get("ids"))})
        finally:
            c.close()

    # --- Campaigns -----------------------------------------------------------
    @app.get("/api/campaigns")
    def campaigns_list():
        c = con()
        try:
            rows = c.execute("SELECT id FROM campaigns ORDER BY id DESC").fetchall()
            return jsonify([dict(campaigns.get(c, r[0]), counts=campaigns.counts(c, r[0])) for r in rows])
        finally:
            c.close()

    @app.post("/api/campaigns")
    def campaigns_create():
        """JSON: name, channel, body, subject, start_date, end_date, per_hour, hour_start, hour_end,
        days, portfolio, recipients=[{account, destination, ...columns}] or a 'file' upload."""
        d = request.get_json(silent=True) or dict(request.form)
        recipients = d.get("recipients")
        if recipients is None and request.files.get("file"):
            headers, rows = spreadsheet.read_sheet(io.BytesIO(request.files["file"].read()))
            recipients = [dict(zip([str(h).strip().lower() for h in headers], r)) for r in rows]
        c = con()
        try:
            cid, summary = campaigns.create(
                c, d.get("name") or "campaign", d.get("channel") or "sms", d.get("body") or "",
                recipients or [], d.get("start_date") or dt.date.today().isoformat(),
                d.get("end_date") or dt.date.today().isoformat(), subject=d.get("subject"),
                portfolio=d.get("portfolio"), days=d.get("days") or "12345",
                hour_start=d.get("hour_start") or "09:00", hour_end=d.get("hour_end") or "20:00",
                per_hour=int(d.get("per_hour") or 600), dry_run=str(d.get("dry_run", "")).lower() in ("1", "true"))
        except campaigns.CampaignError as e:
            return fail(e)
        finally:
            c.close()
        log_action("Campaign created")
        return jsonify({"ok": True, "id": cid, "summary": summary})

    @app.post("/api/campaigns/<int:cid>/status")
    def campaigns_status(cid):
        c = con()
        try:
            campaigns.set_status(c, cid, (request.get_json(silent=True) or {}).get("status", ""))
            return jsonify({"ok": True, "campaign": campaigns.get(c, cid)})
        except campaigns.CampaignError as e:
            return fail(e)
        finally:
            c.close()

    @app.post("/api/exclusions")
    def exclusions_add():
        d = request.get_json(silent=True) or {}
        c = con()
        try:
            r = campaigns.add_exclusions(c, d.get("accounts") or [], d.get("destinations") or [],
                                         d.get("campaign_id"), d.get("portfolio"))
        finally:
            c.close()
        log_action("Exclusions")
        return jsonify({"ok": True, **r})

    # --- Agenda --------------------------------------------------------------
    @app.get("/api/agenda")
    def agenda_day():
        c = agenda.connect(agenda_db)
        try:
            day = request.args.get("date")
            return jsonify(agenda.day_view(c, user(), dt.date.fromisoformat(day) if day else None))
        finally:
            c.close()

    @app.post("/api/agenda/tasks")
    def agenda_add():
        d = request.get_json(silent=True) or {}
        c = agenda.connect(agenda_db)
        try:
            tid = agenda.add_task(c, d.get("title"), d.get("rule") or "business", d.get("assignee") or "*",
                                  d.get("due_time"), d.get("auto"), d.get("detail"), user(), bool(d.get("own")))
            return jsonify({"ok": True, "id": tid})
        except agenda.AgendaError as e:
            return fail(e)
        finally:
            c.close()

    @app.post("/api/agenda/tick")
    def agenda_tick():
        d = request.get_json(silent=True) or {}
        c = agenda.connect(agenda_db)
        try:
            agenda.tick(c, user(), d.get("task_id"), d.get("done", True),
                        dt.date.fromisoformat(d["date"]) if d.get("date") else None, d.get("note"))
            return jsonify({"ok": True})
        except agenda.AgendaError as e:
            return fail(e)
        finally:
            c.close()

    # --- Drip engine ---------------------------------------------------------
    run_engine = start_engine if start_engine is not None else os.environ.get("TOOLKIT_DRIP_ENABLED") == "1"
    if run_engine:
        chosen = provider or (drip.WebhookProvider() if os.environ.get("TOOLKIT_PROVIDER_URL") else drip.DryRunProvider())
        app.config["ENGINE"] = drip.Engine(db, chosen).start()
    return app


if __name__ == "__main__":
    _load_dotenv()
    create_app().run(host=os.environ.get("TOOLKIT_HOST", "127.0.0.1"),
                     port=int(os.environ.get("TOOLKIT_PORT", "8800")))

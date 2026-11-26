"""Smoke tests of the Flask portal with synthetic files."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402


def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "t.db"), agenda_db_path=str(tmp_path / "a.db"), start_engine=False)
    return app.test_client()


def test_promise_import_endpoint_reports_cancelled(tmp_path):
    c = client(tmp_path)
    with open(ROOT / "examples" / "promise_export.csv", "rb") as f:
        r = c.post("/api/promises/import?summary=1", data={"file": (f, "promise_export.csv")})
    body = r.get_json()
    assert r.status_code == 200 and body["summary"]["cancelled"] > 0


def test_campaign_with_blacklisted_number(tmp_path):
    c = client(tmp_path)
    c.post("/api/blacklist", json={"entries": "9990001111"})
    r = c.post("/api/campaigns", json={"name": "t", "channel": "whatsapp", "body": "Hi {{name}}",
                                       "recipients": [{"account": "ACC1", "destination": "+54 9 999 000-1111"},
                                                      {"account": "ACC2", "destination": "9990002222"}]})
    summary = r.get_json()["summary"]
    assert summary["blacklisted"] == 1 and summary["queued"] == 1


def test_agenda_endpoint(tmp_path):
    c = client(tmp_path)
    c.post("/api/agenda/tasks", json={"title": "Check the queue", "rule": "daily"})
    r = c.get("/api/agenda?user=analyst")
    assert r.get_json()["total"] == 1

"""Component 9: dashboard metrics on a fixture DB (synthetic), read-only access, and the localhost app."""
import json
import sqlite3
from datetime import date

import pytest

from coldstart.dashboard import metrics as M
from coldstart.store import db

TODAY = date(2026, 12, 9)


def lead(c, company, email, *, name="Jo Doe", state="sent", source="HN Who's Hiring", kind="engineer",
         sent="2026-11-20T09:00:00", origin="cold", next_at=None, last=None):
    cid = c.execute("INSERT INTO contacts(name, email, company, verified_via) VALUES (?,?,?, 'checker')",
                    (name, email, company)).lastrowid
    lid = c.execute("""INSERT INTO leads(company, contact_id, origin, mailbox, state, recipient_kind, source,
                       next_action_at, last_activity_at, created_at, updated_at)
                       VALUES (?,?,?, 'personal', ?,?,?,?,?, 'x', '2026-12-01')""",
                    (company, cid, origin, state, kind, source, next_at, last)).lastrowid
    if sent:
        c.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?, 'sent', ?, ?)",
                  (lid, sent, json.dumps({"attachment": "/r/resume.pdf"})))
    return lid


def event(c, lid, type_, at, **detail):
    c.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?,?,?,?)", (lid, type_, at, json.dumps(detail)))


def draft(c, lid, attempt, status, lint=(), judge=()):
    c.execute("""INSERT INTO drafts(lead_id, attempt, middle, lint_json, grounding_json, judge_json, status, created_at)
                 VALUES (?,?, 'm', ?, '[]', ?, ?, 'x')""",
              (lid, attempt, json.dumps(list(lint)), json.dumps({"violations": list(judge)}), status))


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "c.db"
    c = db.init_db(db.connect(str(p)))
    with c:
        a = lead(c, "Acme", "jo@acme.example", state="replied")
        event(c, a, "reply", "2026-11-23T10:00:00", label="interview")
        draft(c, a, 1, "sent")
        b = lead(c, "Beta", "careers@beta.example", name=None, state="followup_1", source="Apollo export")
        event(c, b, "followup_sent", "2026-11-27T09:00:00")
        draft(c, b, 1, "rejected", lint=["banned_phrase: thrilled"], judge=["judge_specificity: 2/5: vague"])
        draft(c, b, 2, "sent")
        d = lead(c, "Gamma", "x@gamma.example", state="bounced", source="Haize Labs job board")
        event(c, d, "bounce", "2026-11-21T09:00:00")
        e = lead(c, "Delta", "vc@delta.example", kind="vc", state="replied", source="manual list")
        event(c, e, "followup_sent", "2026-11-27T09:00:00")
        event(c, e, "reply", "2026-11-29T09:00:00")
        lead(c, "Eps", "ann@eps.example", state="verified", sent=None)
        w = lead(c, "Warm Co", "w@warm.example", state="your_move", origin="warm", sent=None,
                 next_at="2026-12-01", last="2026-11-25")
        lead(c, "Old Co", "o@old.example", state="your_move", origin="warm", sent=None, next_at="2026-12-05",
             last="2026-11-10")
        c.execute("""INSERT INTO resume_versions(lead_id, status, bank_sha256, critic_json, gaps_json, created_at)
                     VALUES (?, 'passed', 'x', ?, ?, '2026-11-19')""",
                  (a, json.dumps({"optimizer": {"capacity": {"fill": 0.985}}}),
                   json.dumps({"missing": ["Kubernetes", "Triton"]})))
        c.execute("""INSERT INTO resume_versions(lead_id, status, bank_sha256, critic_json, gaps_json, created_at)
                     VALUES (?, 'rejected', 'x', ?, ?, '2026-11-19')""",
                  (b, json.dumps({"attempts": [], "fidelity": ["colour #1155CC"]}), json.dumps({"missing": ["Kubernetes"]})))
        c.execute("INSERT INTO safeguard_trips(day, kind, detail) VALUES ('2026-11-24', 'bounce', '2 notices')")
        c.execute("""INSERT INTO prospects(company, source, status, found_at) VALUES ('Zeta', 'hn', 'rejected', 'x')""")
    c.close()
    return str(p)


def test_metrics_funnel_rates_quality_market_and_actions(path):
    m = M.all_metrics(M.connect_ro(path), today=TODAY, base_resume_name="resume.pdf")
    f = {s["stage"]: s["count"] for s in m["funnel"]}
    assert f == {"sourced": 6, "verified": 5, "drafted": 4, "approved": 4, "sent": 4, "replied": 2, "interviewing": 1}
    conv = m["funnel"][1]["conversion"]
    assert conv == {"k": 5, "n": 6, "rate": 0.8333, "low_n": True}            # n shown, < 10 flagged
    R = m["replies"]
    assert R["overall"] == {"k": 2, "n": 3, "rate": 0.6667, "low_n": True}     # bounced lead excluded
    assert {g["group"]: g["k"] for g in R["by_source"]} == {"apollo": 0, "hn": 1, "manual": 1}
    assert {g["group"] for g in R["by_recipient"]} == {"named person", "generic inbox", "vc"}
    assert {g["group"]: (g["k"], g["n"]) for g in R["by_email"]} == {"first email": (1, 3), "follow-up": (1, 2)}
    assert R["median_days_to_first_reply"]["value"] == 6
    D = m["deliverability"]
    assert D["bounce_rate"]["k"] == 1 and D["safeguard_trips_per_week"] == [
        {"week": "2026-W47", "trips": 0, "bounces": 1}, {"week": "2026-W48", "trips": 1, "bounces": 0}]
    Q = m["quality"]
    assert Q["critic_first_attempt_pass"] == {"k": 1, "n": 2, "rate": 0.5, "low_n": True}
    assert {r["reason"] for r in Q["rejection_reasons"]} == {"banned_phrase", "judge_specificity"}
    assert Q["rewrites_per_approved"]["value"] == 0.5 and Q["resume_fill"]["value"] == 0.985
    assert Q["fidelity_failures"] == {"k": 1, "n": 2, "rate": 0.5, "low_n": True}
    assert m["market"]["gaps"][0] == {"skill": "Kubernetes", "jobs": 2}
    assert [a["company"] for a in m["actions"]] == ["Old Co", "Warm Co", "Acme", "Delta"]   # oldest first
    assert m["actions"][0]["age_days"] == 29


def test_the_dashboard_cannot_write_the_db(path):
    conn = M.connect_ro(path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE leads SET state = 'closed'")


def test_an_old_db_without_newer_tables_still_renders(tmp_path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript("""CREATE TABLE contacts(id INTEGER PRIMARY KEY, name TEXT, email TEXT, company TEXT);
        CREATE TABLE leads(id INTEGER PRIMARY KEY, company TEXT, contact_id INT, origin TEXT, state TEXT,
            recipient_kind TEXT, source TEXT, next_action_at TEXT, last_activity_at TEXT, updated_at TEXT);
        CREATE TABLE events(id INTEGER PRIMARY KEY, lead_id INT, type TEXT, at TEXT, detail TEXT);""")
    c.close()
    m = M.all_metrics(M.connect_ro(p), today=TODAY)
    assert m["funnel"][0]["count"] == 0 and m["deliverability"]["safeguard_recorded"] is False


def test_app_serves_the_page_and_metrics_and_refuses_non_local_clients(path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from coldstart.dashboard.app import create_app
    app = create_app(path, today=TODAY)
    c = TestClient(app)
    assert "Chart" in c.get("/").text and "n&lt;10" in c.get("/").text
    assert c.get("/api/metrics").json()["cold_leads"] == 5
    remote = TestClient(app, client=("10.0.0.5", 5000))
    assert remote.get("/api/metrics").status_code == 403


def test_serve_only_binds_localhost(path):
    from coldstart.dashboard.app import serve
    with pytest.raises(ValueError):
        serve(path, host="0.0.0.0")


def test_safeguard_trip_is_recorded_once_a_day(tmp_path):
    from test_writer import NOW, NewSender, cfg as _cfg  # noqa: F401
    from coldstart import config
    from coldstart.writer.send_new import SendNewRun
    c = db.init_db(db.connect(str(tmp_path / "c.db")))
    conf = config.merge({"sender": {"mailbox": "personal", "mode": "send"}})
    for _ in range(2):
        snr = SendNewRun(c, conf, gmail=NewSender(bounces=3), address="me@example.com", now=NOW, dry_run=True,
                         out=lambda *_: None)
        assert snr.daily_cap() == conf["first_email"]["reduced_daily_cap"]
    assert [tuple(r) for r in c.execute("SELECT day, kind FROM safeguard_trips")] == [("2026-12-09", "bounce")]

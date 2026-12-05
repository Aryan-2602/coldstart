import shutil
import sqlite3
from pathlib import Path

import pytest

from coldstart import cli
from coldstart.store import db, importers, states as S
from coldstart.store.states import IllegalTransition, transition, reopen

DATA = Path(__file__).resolve().parents[1] / "data"
CSVS = ["Recruiter Emails Tracker - Recruiters.csv", "thread_ids.csv", "outreach_tracker.csv"]


@pytest.fixture
def conn(tmp_path):
    c = db.init_db(db.connect(str(tmp_path / "t.db")))
    yield c
    c.close()


def _lead(conn, email, verified_via=None, state="new", company="Acme"):
    with conn:
        cid = conn.execute(
            "INSERT INTO contacts(email, company, verified_via) VALUES (?,?,?)",
            (email, company, verified_via)).lastrowid
        return conn.execute(
            "INSERT INTO leads(company, contact_id, origin, mailbox, state, created_at, updated_at) "
            "VALUES (?, ?, 'cold', 'personal', ?, 'x', 'x')", (company, cid, state)).lastrowid


# ---- schema + trigger -----------------------------------------------------

def test_schema_creates(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert {"contacts", "leads", "events", "idx_leads_state_next", "leads_send_gate_update"} <= names
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("state", sorted(S.SENT_TYPE))
def test_trigger_blocks_raw_update_for_unverified(conn, state):
    lid = _lead(conn, "a@acme.com", state="verified")
    with pytest.raises(sqlite3.IntegrityError, match="send gate"):
        conn.execute(f"UPDATE leads SET state='{state}' WHERE id=?", (lid,))


def test_trigger_blocks_raw_insert_and_allows_verified(conn):
    with pytest.raises(sqlite3.IntegrityError, match="send gate"):
        _lead(conn, "b@acme.com", state="sent")
    lid = _lead(conn, "c@acme.com", verified_via="manual", state="verified")
    conn.execute("UPDATE leads SET state='sent' WHERE id=?", (lid,))


# ---- state machine --------------------------------------------------------

def test_transition_rejects_unverified_send(conn):
    lid = _lead(conn, "a@acme.com", state="verified")
    with pytest.raises(IllegalTransition, match="unverified"):
        transition(conn, lid, "sent")


def test_full_cold_path(conn):
    lid = _lead(conn, "a@acme.com", verified_via="checker")
    for st, at in [("verified", "2026-11-20"), ("sent", "2026-11-25"),
                   ("followup_1", "2026-11-30"), ("followup_2", "2026-12-06"),
                   ("no_reply", "2026-12-13")]:
        transition(conn, lid, st, at=at)
        nxt = conn.execute("SELECT next_action_at FROM leads WHERE id=?", (lid,)).fetchone()[0]
        if st == "sent":
            assert nxt == "2026-11-30"
        if st == "followup_1":
            assert nxt == "2026-12-06"
        if st == "followup_2":
            assert nxt == "2026-12-13"
    assert nxt is None
    n = conn.execute("SELECT count(*) FROM events WHERE lead_id=? AND type='state_change'",
                     (lid,)).fetchone()[0]
    assert n == 5


def test_terminal_rejects_everything_until_reopen(conn):
    lid = _lead(conn, "a@acme.com", verified_via="manual", state="verified")
    transition(conn, lid, "sent")
    transition(conn, lid, "bounced")
    for st in S.STATES:
        with pytest.raises(IllegalTransition):
            transition(conn, lid, st)
    reopen(conn, lid, "verified", note="found a real person")
    assert conn.execute("SELECT state FROM leads WHERE id=?", (lid,)).fetchone()[0] == "verified"


def test_skipping_steps_is_illegal(conn):
    lid = _lead(conn, "a@acme.com", verified_via="manual")
    with pytest.raises(IllegalTransition):
        transition(conn, lid, "sent")          # new -> sent skips verified
    with pytest.raises(IllegalTransition):
        transition(conn, lid, "followup_2")


def test_warm_states_move_freely_and_close(conn):
    lid = _lead(conn, "a@acme.com", state="awaiting_reply")
    for st in ["your_move", "rescheduling", "interviewing", "stalled", "awaiting_reply", "closed"]:
        transition(conn, lid, st)


# ---- importers + CLI against the real tracker exports ---------------------

@pytest.fixture
def imported(tmp_path, conn):
    missing = [f for f in CSVS if not (DATA / f).exists()]
    if missing:
        pytest.skip(f"tracker exports not present in data/: {missing}")
    for f in CSVS:
        shutil.copy(DATA / f, tmp_path / f)
    def run():
        importers.import_recruiters(conn, tmp_path / CSVS[0], tmp_path / CSVS[1])
        importers.import_outreach(conn, tmp_path / CSVS[2], tmp_path / "bounced.txt")
    run()
    run()   # idempotent
    return conn, tmp_path


def test_import_twice_no_duplicates(imported):
    conn, _ = imported
    counts = dict(conn.execute("SELECT origin, count(*) FROM leads GROUP BY origin").fetchall())
    assert counts.get("warm", 0) + counts.get("agency", 0) == 26
    assert counts["cold"] == 15
    assert conn.execute("SELECT count(*) FROM contacts").fetchone()[0] == 41
    assert conn.execute("SELECT count(*) FROM events WHERE type='sent'").fetchone()[0] == 15


def test_haize_bounced_and_suppressed(imported):
    conn, tmp = imported
    row = conn.execute("SELECT id, state FROM leads WHERE company='Haize Labs'").fetchone()
    assert row["state"] == "bounced"
    assert conn.execute("SELECT count(*) FROM events WHERE lead_id=? AND type='bounce'",
                        (row["id"],)).fetchone()[0] == 1
    lines = (tmp / "bounced.txt").read_text().split()
    assert lines.count("contact@haizelabs.com") == 1


def test_due_returns_non_bounced_cold_leads(imported):
    conn, _ = imported
    rows = cli.due_leads(conn, "2026-12-01")
    assert len(rows) == 14
    assert all(r["state"] == "sent" and r["next_action_at"] == "2026-11-30" for r in rows)
    assert all(r["action"] == "followup_1" for r in rows)
    assert "Haize Labs" not in {r["company"] for r in rows}
    assert cli.due_leads(conn, "2026-11-29") == []


def test_salesforce_contact_and_notes(imported):
    conn, _ = imported
    r = conn.execute("SELECT c.email, c.name, c.verified_via, l.notes, l.thread_ref, l.mailbox, l.state "
                     "FROM leads l JOIN contacts c ON c.id=l.contact_id "
                     "WHERE l.company='Salesforce'").fetchone()
    assert r["email"] == "ehenson@salesforce.com"
    assert r["name"] == "Beth Grady" and r["verified_via"] == "inbound"
    assert "Beth Grady" in r["notes"] and "Andy Nguyen" in r["notes"]
    assert (r["thread_ref"], r["mailbox"], r["state"]) == ("1877582473262155996", "personal", "closed")


def test_set_next_layered_trust(imported, capsys):
    conn, _ = imported
    lid = conn.execute("SELECT id FROM leads WHERE company='Layered Trust'").fetchone()[0]
    assert lid not in {r["id"] for r in cli.due_leads(conn, "2026-12-04")}
    cli.set_next(conn, lid, "2026-12-01")
    due = {r["id"]: r for r in cli.due_leads(conn, "2026-12-04")}
    assert due[lid]["action"] == "manual" and due[lid]["state"] == "rescheduling"
    # re-import must not clobber a hand-set next action
    importers.import_recruiters(conn, _ / CSVS[0], _ / CSVS[1])
    assert lid in {r["id"] for r in cli.due_leads(conn, "2026-12-04")}


def test_cli_end_to_end(tmp_path, monkeypatch, capsys):
    if any(not (DATA / f).exists() for f in CSVS):
        pytest.skip("tracker exports not present")
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "cli.db"))
    args = ["--recruiters", str(DATA / CSVS[0]), "--threads", str(DATA / CSVS[1]),
            "--outreach", str(DATA / CSVS[2]), "--bounced", str(tmp_path / "bounced.txt")]
    assert cli.main(["db", "init"]) == 0
    assert cli.main(["import", *args]) == 0
    capsys.readouterr()
    assert cli.main(["due", "--date", "2026-12-01"]) == 0
    assert "due on or before 2026-12-01: 14" in capsys.readouterr().out

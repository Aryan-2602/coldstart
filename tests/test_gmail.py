import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from coldstart import cli
from coldstart.gmail import watcher
from coldstart.gmail.watcher import failed_recipients, is_auto_reply, sync_mailbox, thread_hex
from coldstart.store import db, states as S

FIX = Path(__file__).parent / "fixtures" / "gmail"
TODAY = date(2026, 12, 5)


class FakeGmail:
    """Serves JSON fixtures. A search returns the ids of the first entry whose `match`
    substrings all appear in the query; anything else returns nothing."""

    def __init__(self, *names):
        self.messages, self.threads, self.searches, self.queries = {}, {}, [], []
        for n in names:
            d = json.loads((FIX / f"{n}.json").read_text())
            self.messages.update(d.get("messages", {}))
            self.threads.update(d.get("threads", {}))
            self.searches += d.get("searches", [])

    def profile(self):
        return {"emailAddress": "me@example.com"}

    def list_messages(self, query):
        self.queries.append(query)
        for s in self.searches:
            if all(m in query for m in s["match"]):
                return s["ids"]
        return []

    def get_message(self, id, format="metadata"):
        return self.messages[id]

    def get_thread(self, id, format="metadata"):
        return self.threads.get(id)


@pytest.fixture
def conn(tmp_path):
    c = db.init_db(db.connect(str(tmp_path / "t.db")))
    c.execute("INSERT INTO mailboxes(name, address) VALUES ('personal', 'me@example.com')")
    c.commit()
    yield c
    c.close()


def add_lead(conn, company, email, state, *, origin="cold", thread_ref=None, gmail_thread_id=None,
             last_activity=None, sent_on="2026-11-25"):
    with conn:
        cid = conn.execute("INSERT INTO contacts(email, company, verified_via) VALUES (?,?,'manual')",
                           (email, company)).lastrowid
        lid = conn.execute(
            "INSERT INTO leads(company, contact_id, origin, mailbox, thread_ref, gmail_thread_id, state, "
            "last_activity_at, created_at, updated_at) VALUES (?,?,?,'personal',?,?,?,?,'x','x')",
            (company, cid, origin, thread_ref, gmail_thread_id,
             "verified" if state == "sent" else state, last_activity)).lastrowid
    if state == "sent":
        S.transition(conn, lid, "sent", at=sent_on)
        with conn:
            conn.execute("INSERT INTO events(lead_id, type, at) VALUES (?, 'sent', ?)", (lid, sent_on))
    return lid


def lead(conn, lid):
    return conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()


def events(conn, lid, type_=None):
    q = "SELECT * FROM events WHERE lead_id=?" + (" AND type=?" if type_ else "")
    return conn.execute(q, (lid, type_) if type_ else (lid,)).fetchall()


def run(conn, gmail, tmp_path, apply=True, **kw):
    return sync_mailbox(conn, gmail, "personal", since="2026-11-01", apply=apply, today=TODAY,
                        bounced_path=tmp_path / "bounced.txt", out=lambda *_: None, **kw)


# ---- thread resolution ----------------------------------------------------

def test_decimal_thread_ref_to_hex():
    assert thread_hex("1882248024732662616") == "1a1f169b1d5efb58"


def test_decimal_ref_confirmed_by_threads_get(conn, tmp_path):
    lid = add_lead(conn, "Joulent", "sandy@joulent.dev", "awaiting_reply", origin="warm",
                   thread_ref="1882248024732662616", last_activity="2026-11-18")
    st = run(conn, FakeGmail("resolve"), tmp_path)
    assert lead(conn, lid)["gmail_thread_id"] == "1a1f169b1d5efb58" and st.resolved == 1


def test_cold_lead_one_sent_match_resolves(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "one@coldco.dev", "sent")
    g = FakeGmail("resolve")
    st = run(conn, g, tmp_path)
    assert lead(conn, lid)["gmail_thread_id"] == "t-one"   # two messages, one thread
    assert st.resolved == 1
    assert "after:2026/11/24 before:2026/11/27" in g.queries[0]


def test_two_matching_threads_is_unresolved(conn, tmp_path):
    lid = add_lead(conn, "TwoCo", "two@twoco.dev", "sent")
    st = run(conn, FakeGmail("resolve"), tmp_path)
    assert lead(conn, lid)["gmail_thread_id"] is None and st.unresolved == 1


def test_missing_decimal_thread_falls_back_to_search(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "one@coldco.dev", "sent", thread_ref="12345")
    run(conn, FakeGmail("resolve"), tmp_path)
    assert lead(conn, lid)["gmail_thread_id"] == "t-one"


# ---- bounces --------------------------------------------------------------

def test_dsn_bounce_marks_lead_and_suppresses_once(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "One@ColdCo.dev", "sent")
    for _ in range(2):
        run(conn, FakeGmail("bounces"), tmp_path)
    assert lead(conn, lid)["state"] == "bounced"
    assert len(events(conn, lid, "bounce")) == 1
    assert (tmp_path / "bounced.txt").read_text().split() == ["one@coldco.dev"]


def test_bounce_on_warm_lead_hands_it_back(conn, tmp_path):
    lid = add_lead(conn, "WarmCo", "one@coldco.dev", "awaiting_reply", origin="warm",
                   last_activity="2026-11-19")
    run(conn, FakeGmail("bounces"), tmp_path)
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("your_move", "2026-12-05")
    assert len(events(conn, lid, "bounce")) == 1
    assert (tmp_path / "bounced.txt").read_text().split() == ["one@coldco.dev"]


def test_failed_recipient_fallbacks():
    msgs = json.loads((FIX / "bounces.json").read_text())["messages"]
    assert failed_recipients(msgs["dsn1"]) == ["one@coldco.dev"]    # X-Failed-Recipients
    assert failed_recipients(msgs["dsn2"]) == ["two@twoco.dev"]     # DSN Final-Recipient
    assert failed_recipients(msgs["dsn3"]) == ["three@threeco.dev"] # original message To


# ---- replies --------------------------------------------------------------

def test_cold_reply_becomes_replied_then_your_move_due_today(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "one@coldco.dev", "sent", gmail_thread_id="t-cold")
    st = run(conn, FakeGmail("replies"), tmp_path)
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("your_move", "2026-12-05")      # classified "other"
    moves = [json.loads(e["detail"])["to"] for e in events(conn, lid, "state_change")]
    assert moves[-2:] == ["replied", "your_move"]
    (ev,) = events(conn, lid, "reply")   # the in-thread DSN is not a reply
    d = json.loads(ev["detail"])
    assert ev["gmail_message_id"] == "c2" and "call Tuesday" in d["snippet"]
    assert d["subject"] == "Re: USC MS grad" and "one@coldco.dev" in d["from"]
    assert st.replies == 1 and st.state_changes == 2 and d["label"] == "other"


def test_warm_reply_becomes_your_move(conn, tmp_path):
    lid = add_lead(conn, "WarmCo", "rec@warmco.dev", "awaiting_reply", origin="warm",
                   gmail_thread_id="t-warm", last_activity="2026-11-19")
    run(conn, FakeGmail("replies"), tmp_path)
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("your_move", "2026-12-05")
    assert [e["gmail_message_id"] for e in events(conn, lid, "reply")] == ["w2"]   # w0 predates last activity


def test_tracker_date_covers_that_whole_day(conn, tmp_path):
    # last activity Nov 27 (date only, from the tracker): the Nov 27 reply is already known
    lid = add_lead(conn, "WarmCo", "rec@warmco.dev", "awaiting_reply", origin="warm",
                   gmail_thread_id="t-warm", last_activity="2026-11-27")
    st = run(conn, FakeGmail("replies"), tmp_path)
    assert lead(conn, lid)["state"] == "awaiting_reply" and st.replies == 0


def test_out_of_office_is_auto_reply_only(conn, tmp_path):
    lid = add_lead(conn, "OooCo", "away@oooco.dev", "sent", gmail_thread_id="t-ooo", sent_on="2026-11-19")
    st = run(conn, FakeGmail("replies"), tmp_path)
    assert lead(conn, lid)["state"] == "sent"
    assert len(events(conn, lid, "auto_reply")) == 1 and not events(conn, lid, "reply")
    assert st.auto_replies == 1 and st.state_changes == 0


def test_auto_reply_header_rules():
    def m(**h):
        return {"payload": {"headers": [{"name": k.replace("_", "-"), "value": v} for k, v in h.items()]}}
    assert is_auto_reply(m(Subject="Automatic reply: hi"))
    assert is_auto_reply(m(Precedence="auto_reply"))
    assert is_auto_reply(m(X_Autoreply="yes"))
    assert not is_auto_reply(m(Auto_Submitted="no", Subject="Re: hi"))


def test_same_message_twice_records_one_event(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "one@coldco.dev", "sent", gmail_thread_id="t-cold")
    run(conn, FakeGmail("replies"), tmp_path)
    run(conn, FakeGmail("replies"), tmp_path)
    assert len(events(conn, lid, "reply")) == 1
    with pytest.raises(sqlite3.IntegrityError):   # and the DB itself refuses a duplicate
        conn.execute("INSERT INTO events(lead_id, type, at, gmail_message_id) VALUES (?, 'reply', 'x', 'c2')",
                     (lid,))


def test_classifier_maps_interview_and_failures_are_ignored(conn, tmp_path):
    lid = add_lead(conn, "ColdCo", "one@coldco.dev", "sent", gmail_thread_id="t-cold")
    run(conn, FakeGmail("replies"), tmp_path, classify=lambda text: "interview")
    assert lead(conn, lid)["state"] == "interviewing"

    def boom(text):
        raise RuntimeError("LLM down")
    lid2 = add_lead(conn, "WarmCo", "rec@warmco.dev", "awaiting_reply", origin="warm",
                    gmail_thread_id="t-warm", last_activity="2026-11-19")
    run(conn, FakeGmail("replies"), tmp_path, classify=boom)
    assert lead(conn, lid2)["state"] == "your_move"


# ---- dry run, migration, auth ---------------------------------------------

def test_dry_run_writes_nothing(conn, tmp_path):
    add_lead(conn, "ColdCo", "one@coldco.dev", "sent")
    add_lead(conn, "WarmCo", "rec@warmco.dev", "awaiting_reply", origin="warm",
             gmail_thread_id="t-warm", last_activity="2026-11-19")
    before = conn.execute("SELECT * FROM leads").fetchall(), conn.execute("SELECT * FROM events").fetchall()
    lines = []
    st = sync_mailbox(conn, FakeGmail("resolve", "bounces", "replies"), "personal", since="2026-11-01",
                      apply=False, today=TODAY, bounced_path=tmp_path / "bounced.txt", out=lines.append)
    assert st.bounces == 1 and st.replies == 1 and st.resolved == 1   # changes were planned...
    after = conn.execute("SELECT * FROM leads").fetchall(), conn.execute("SELECT * FROM events").fetchall()
    assert [list(map(tuple, x)) for x in before] == [list(map(tuple, x)) for x in after]  # ...not written
    assert conn.execute("SELECT last_sync_at FROM mailboxes").fetchone()[0] is None
    assert not (tmp_path / "bounced.txt").exists()
    assert "DRY RUN" in lines[0]


V1_SCHEMA = """
CREATE TABLE contacts (id INTEGER PRIMARY KEY, name TEXT, title TEXT,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE, company TEXT NOT NULL, trust TEXT NOT NULL DEFAULT 'genuine',
  verified_via TEXT, verified_at TEXT);
CREATE TABLE leads (id INTEGER PRIMARY KEY, company TEXT NOT NULL, role TEXT, contact_id INTEGER,
  origin TEXT NOT NULL, mailbox TEXT NOT NULL, thread_ref TEXT, state TEXT NOT NULL, next_action_at TEXT,
  last_activity_at TEXT, source TEXT, subject TEXT, highlights TEXT, notes TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL, type TEXT NOT NULL,
  at TEXT NOT NULL, detail TEXT);
INSERT INTO contacts(email, company) VALUES ('a@acme.dev', 'Acme');
INSERT INTO leads(company, contact_id, origin, mailbox, state, created_at, updated_at)
  VALUES ('Acme', 1, 'warm', 'personal', 'stalled', 'x', 'x');
"""


def test_migrates_component_2_db(tmp_path):
    c = sqlite3.connect(tmp_path / "old.db")
    c.executescript(V1_SCHEMA)
    c.close()
    c = db.init_db(db.connect(str(tmp_path / "old.db")))
    assert db.schema_version(c) == db.LATEST
    cols = {r[1] for r in c.execute("PRAGMA table_info(leads)")}
    assert "gmail_thread_id" in cols
    assert c.execute("SELECT count(*) FROM leads").fetchone()[0] == 1
    c.execute("INSERT INTO events(lead_id, type, at, gmail_message_id) VALUES (1, 'note', 'x', 'm1')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO events(lead_id, type, at, gmail_message_id) VALUES (1, 'note', 'x', 'm1')")
    db.init_db(c)   # re-running is a no-op


def test_expired_token_gives_friendly_error(tmp_path, monkeypatch, capsys):
    pytest.importorskip("google.oauth2.credentials")
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "token_personal.json").write_text(json.dumps({
        "token": "x", "refresh_token": "r", "client_id": "c", "client_secret": "s",
        "token_uri": "https://oauth2.googleapis.com/token", "expiry": "2026-01-01T00:00:00Z"}))
    monkeypatch.setenv("COLDSTART_SECRETS", str(secrets))
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "t.db"))

    def refresh(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")
    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert cli.main(["sync", "--mailbox", "personal"]) == 2
    err = capsys.readouterr().err
    assert "token for personal expired (Testing-mode tokens last 7 days): run `coldstart auth personal`" in err
    assert "Traceback" not in err


def test_sync_skips_unauthorized_mailboxes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COLDSTART_SECRETS", str(tmp_path / "nosecrets"))
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "t.db"))
    assert cli.main(["sync"]) == 2
    out = capsys.readouterr()
    assert "[usc] not authorized" in out.out and "coldstart auth personal" in out.err


def test_client_file_per_mailbox(tmp_path, monkeypatch):
    from coldstart.gmail import auth
    monkeypatch.setenv("COLDSTART_SECRETS", str(tmp_path))
    (tmp_path / "client_secret_1.json").write_text("{}")
    assert auth.client_path("usc").name == "client_secret_1.json"
    (tmp_path / "google_client_usc.json").write_text("{}")
    assert auth.client_path("usc").name == "google_client_usc.json"
    assert auth.client_path("personal").name == "client_secret_1.json"


# ---- own replies, classification, reconciling existing leads (fixture: own_reply.json, made-up names) ----

def manual_replies(conn, lid):
    return [e for e in events(conn, lid, "sent") if json.loads(e["detail"] or "{}").get("source") == "manual_reply"]


def test_a_rejection_then_your_own_reply_closes_the_lead_with_nothing_due(conn, tmp_path):
    """The Diffusion shape: a rejection, then your thank-you a minute later."""
    lid = add_lead(conn, "Quarrybright", "hello@quarrybright.dev", "sent", gmail_thread_id="t-rej", sent_on="2026-11-20")
    run(conn, FakeGmail("own_reply"), tmp_path)
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("closed", None)
    (ev,) = events(conn, lid, "reply")
    assert json.loads(ev["detail"])["label"] == "rejection"        # keyword fallback: "not to move forward"


def test_your_own_reply_last_means_awaiting_reply_not_your_move(conn, tmp_path):
    lid = add_lead(conn, "Ferrowind", "pell@ferrowind.dev", "sent", gmail_thread_id="t-asked", sent_on="2026-11-28")
    run(conn, FakeGmail("own_reply"), tmp_path)
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("awaiting_reply", None)
    (ev,) = manual_replies(conn, lid)
    assert ev["gmail_message_id"] == "a3" and ev["at"].startswith("2026-12-02")
    run(conn, FakeGmail("own_reply"), tmp_path)                    # idempotent
    assert len(manual_replies(conn, lid)) == 1 and lead(conn, lid)["state"] == "awaiting_reply"
    from coldstart.dashboard import metrics as M                   # the first email, not the manual reply
    assert M.cold_leads(conn)[0]["sent_at"].startswith("2026-11-28")


def test_a_warm_your_move_lead_you_already_answered_goes_to_awaiting_reply(conn, tmp_path):
    lid = add_lead(conn, "Ferrowind", "pell@ferrowind.dev", "your_move", origin="warm", gmail_thread_id="t-asked",
                   last_activity="2026-12-02")
    with conn:
        conn.execute("UPDATE leads SET next_action_at='2026-12-03' WHERE id=?", (lid,))
    run(conn, FakeGmail("own_reply"), tmp_path)
    assert (lead(conn, lid)["state"], lead(conn, lid)["next_action_at"]) == ("awaiting_reply", None)


def test_interview_words_mean_interviewing_due_today(conn, tmp_path):
    lid = add_lead(conn, "Larchline", "ivo@larchline.dev", "sent", gmail_thread_id="t-sched", sent_on="2026-11-28")
    run(conn, FakeGmail("own_reply"), tmp_path)
    assert (lead(conn, lid)["state"], lead(conn, lid)["next_action_at"]) == ("interviewing", "2026-12-05")


def test_keyword_fallback_rules():
    kc = watcher.keyword_classify
    assert kc("we've decided not to move forward") == "rejection"
    assert kc("we decided to pursue other candidates") == "rejection"
    assert kc("the position has been filled") == "rejection"
    assert kc("not moving forward, but good luck with your interview process") == "rejection"   # rejection first
    assert kc("can we schedule a call?") == "interview" and kc("share your availability") == "interview"
    assert kc("Are you open to relocating?") == "other"


def test_the_llm_label_wins_and_a_dead_llm_falls_back_to_keywords(conn, tmp_path, monkeypatch):
    lid = add_lead(conn, "Larchline", "ivo@larchline.dev", "sent", gmail_thread_id="t-sched", sent_on="2026-11-28")
    run(conn, FakeGmail("own_reply"), tmp_path, classify=lambda text: "question")
    assert lead(conn, lid)["state"] == "your_move"                 # the LLM said question: not an interview
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(watcher, "gemini_classifier", lambda **kw: (lambda text: None))   # API down -> None
    c = watcher.default_classifier(out=lambda *_: None)
    assert c.uses_llm and c("we decided to pursue other candidates") == "rejection" and c("hello") == "other"


def _existing_reply(conn, lid, msg_id, at, label=None):
    with conn:
        conn.execute("INSERT INTO events(lead_id, type, at, detail, gmail_message_id) VALUES (?, 'reply', ?, ?, ?)",
                     (lid, at, json.dumps({"label": label} if label else {}), msg_id))


def test_resync_corrects_a_lead_left_as_your_move_after_a_rejection_and_your_reply(conn, tmp_path):
    """The live data: the rejection was recorded by an older sync without a label, the lead sat in your_move."""
    lid = add_lead(conn, "Quarrybright", "hello@quarrybright.dev", "sent", gmail_thread_id="t-rej", sent_on="2026-11-20")
    S.transition(conn, lid, "replied", at="2026-11-26")
    S.transition(conn, lid, "your_move", at="2026-11-26")
    _existing_reply(conn, lid, "q2", "2026-11-26T18:04:00")
    run(conn, FakeGmail("own_reply"), tmp_path)
    assert (lead(conn, lid)["state"], lead(conn, lid)["next_action_at"]) == ("closed", None)
    (ev,) = events(conn, lid, "reply")
    assert json.loads(ev["detail"]) == {"label": "rejection", "reclassified": True}


@pytest.mark.parametrize("label, state", [("other", "your_move"), ("question", "your_move"), ("rejection", "closed")])
def test_resync_no_roles_to_share_stays_your_move_only_for_question_or_other(conn, tmp_path, label, state):
    lid = add_lead(conn, "BigSearch", "hollis@bigsearch.dev", "your_move", origin="warm", gmail_thread_id="t-roles",
                   last_activity="2026-12-01")
    seen = []
    run(conn, FakeGmail("own_reply"), tmp_path, classify=lambda text: seen.append(text) or label)
    assert lead(conn, lid)["state"] == state and "no roles to share" in seen[0]
    (ev,) = events(conn, lid, "reply")                             # recorded once, labelled, never re-asked
    assert json.loads(ev["detail"])["label"] == label and json.loads(ev["detail"])["reconciled"]
    run(conn, FakeGmail("own_reply"), tmp_path, classify=lambda text: seen.append(text) or label)
    assert len(seen) == 1


def test_a_manual_reply_is_not_a_new_first_email_for_the_daily_cap(conn, tmp_path):
    from coldstart import config
    from coldstart.writer.send_new import SendNewRun
    lid = add_lead(conn, "Ferrowind", "pell@ferrowind.dev", "sent", gmail_thread_id="t-asked", sent_on="2026-11-28")
    run(conn, FakeGmail("own_reply"), tmp_path)
    with conn:
        conn.execute("UPDATE events SET at='2026-12-09T10:00:00' WHERE lead_id=? AND gmail_message_id='a3'", (lid,))
    snr = SendNewRun(conn, config.merge({"sender": {"mailbox": "personal"}}), gmail=FakeGmail(), address="me@example.com",
                     now=__import__("datetime").datetime(2026, 12, 9, 12), dry_run=True, out=lambda *_: None)
    assert snr.sent_today() == 0


def test_a_new_reply_on_a_your_move_lead_goes_through_the_normal_reply_path(conn, tmp_path):
    lid = add_lead(conn, "Larchline", "ivo@larchline.dev", "your_move", origin="warm", gmail_thread_id="t-sched",
                   last_activity="2026-12-01")
    st = run(conn, FakeGmail("own_reply"), tmp_path)
    (ev,) = events(conn, lid, "reply")
    d = json.loads(ev["detail"])
    assert d["label"] == "interview" and "reconciled" not in d and st.replies == 1
    assert lead(conn, lid)["state"] == "interviewing"

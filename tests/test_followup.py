import base64
import email
import email.policy
import json
import plistlib
from datetime import date, datetime, timezone

import pytest

from coldstart import config
from coldstart.followup import schedule, select
from coldstart.followup.compose import MIDDLES, ComposeError, compose
from coldstart.followup.run import FollowupRun
from coldstart.store import db, states as S
from coldstart.style import lint
from test_gmail import FakeGmail, add_lead, events, lead

ME = "Aryan <me@example.com>"
NOW = datetime(2026, 12, 2, 8, 5)   # a Wednesday, Pacific


def ms(iso):
    return str(int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp() * 1000))


def msg(id, when, frm, labels=("INBOX",), subject="USC MS grad", extra=None):
    hs = [{"name": "From", "value": frm}, {"name": "Subject", "value": subject},
          {"name": "Message-ID", "value": f"<{id}@mail.example.com>"}]
    hs += [{"name": k, "value": v} for k, v in (extra or {}).items()]
    return {"id": id, "threadId": "t", "labelIds": list(labels), "snippet": "", "internalDate": ms(when),
            "payload": {"mimeType": "text/plain", "headers": hs, "body": {"size": 0}}}


def sent_thread(tid, *more):
    return {"id": tid, "messages": [msg(f"{tid}-1", "2026-11-25T17:00:00", ME, ["SENT"])] + list(more)}


class FakeSender(FakeGmail):
    def __init__(self, threads, fail=0):
        super().__init__()
        self.threads.update(threads)
        self.sent, self.drafts, self.fail = [], [], fail

    def send_message(self, raw, thread_id=None):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("503 backend error")
        self.sent.append((raw, thread_id))
        return {"id": f"sent{len(self.sent)}"}

    def create_draft(self, raw, thread_id=None):
        self.drafts.append((raw, thread_id))
        return {"id": "d", "message": {"id": f"draft{len(self.drafts)}"}}

    def followups(self):
        return [(email.message_from_bytes(base64.urlsafe_b64decode(r), policy=email.policy.default), t) for r, t in self.sent if t]


@pytest.fixture
def conn(tmp_path):
    c = db.init_db(db.connect(str(tmp_path / "t.db")))
    c.execute("INSERT INTO mailboxes(name, address) VALUES ('personal', 'me@example.com')")
    c.commit()
    yield c
    c.close()


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 fake resume")
    return config.merge({
        "sender": {"mailbox": "personal", "resume_path": str(tmp_path / "resume.pdf"), "mode": "send"},
        "exclude": {"followup_domains": ["diffusion.io"], "followup_names": ["Armin", "Char @ Patronus"],
                    "followup_emails": ["nope@x.dev"]},
    })


def cold(conn, company, addr, *, name=None, sent_on="2026-11-25", thread=None):
    lid = add_lead(conn, company, addr, "sent", gmail_thread_id=thread, sent_on=sent_on)
    if name:
        with conn:
            conn.execute("UPDATE contacts SET name=? WHERE email=?", (name, addr))
    return lid


def make_run(conn, cfg, gmail, tmp_path, *, now=NOW, dry_run=False, sync=True, sleeps=None, **kw):
    r = FollowupRun(conn, cfg, gmail_factory=lambda mb: gmail, mailboxes=["personal"], now=now,
                    dry_run=dry_run, sleep=(sleeps.append if sleeps is not None else lambda s: None),
                    rand=lambda a, b: a, out=lambda *_: None, logs_dir=tmp_path / "logs",
                    bounced_path=tmp_path / "bounced.txt", **kw)
    if not sync:   # skip the mailbox sync so the fresh-thread check is what sees the thread
        def no_sync():
            r.gmail, r.address = gmail, "me@example.com"
        r.sync = no_sync
    return r


# ---- eligibility ----------------------------------------------------------

def test_six_days_not_eligible_seven_days_eligible(conn, cfg):
    six = cold(conn, "SixCo", "a@six.dev", sent_on="2026-11-26", thread="t6")
    seven = cold(conn, "SevenCo", "a@seven.dev", sent_on="2026-11-25", thread="t7")
    eligible, skipped = select.candidates(conn, cfg, date(2026, 12, 2))
    assert [l["id"] for l in eligible] == [seven]
    assert [(s.lead_id, s.reason) for s in skipped] == [(six, "not due: first email 6 days ago (needs 7)")]


def test_excluded_domain_and_name_are_skipped_with_reason(conn, cfg):
    cold(conn, "Diffusion", "will@diffusion.io", thread="t1")
    cold(conn, "SomeCo", "armin@someco.dev", name="Armin Ebrahimi", thread="t2")
    cold(conn, "Letta", "charles@letta.dev", name="Charles Packer", thread="t3")       # "Char" != "Charles"
    cold(conn, "Patronus", "char@patronus.ai", thread="t4")                            # name via address
    eligible, skipped = select.candidates(conn, cfg, date(2026, 12, 2))
    reasons = {s.company: s.reason for s in skipped}
    assert reasons == {"Diffusion": "excluded domain diffusion.io", "SomeCo": "excluded name Armin",
                       "Patronus": "excluded name Char @ Patronus"}
    assert [l["company"] for l in eligible] == ["Letta"]


# ---- fresh thread check ---------------------------------------------------

def test_second_message_already_sent_records_external_followup(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1", msg("t1-2", "2026-11-28T16:00:00", ME, ["SENT"]))})
    rep = make_run(conn, cfg, g, tmp_path, sync=False).run()
    assert g.followups() == [] and not g.drafts
    assert lead(conn, lid)["state"] == "followup_1"
    (ev,) = events(conn, lid, "followup_sent")
    assert json.loads(ev["detail"]) == {"source": "external"} and ev["gmail_message_id"] == "t1-2"
    assert "already followed up in Gmail" in rep.skipped[0].reason


def test_fresh_reply_marks_replied_and_sends_nothing(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1", msg("t1-r", "2026-12-01T18:00:00", "Jo <jo@coldco.dev>",
                                                subject="Re: USC MS grad"))})
    rep = make_run(conn, cfg, g, tmp_path, sync=False).run()
    assert g.followups() == []
    assert lead(conn, lid)["state"] == "replied" and len(events(conn, lid, "reply")) == 1
    assert rep.skipped[0].reason == "thread has a message from jo@coldco.dev"


# ---- composition + lint ---------------------------------------------------

@pytest.mark.parametrize("variant", range(len(MIDDLES)))
@pytest.mark.parametrize("name", ["Jeffrey Ip", None])
def test_every_variant_passes_lint(cfg, variant, name):
    c = compose({"id": 1, "name": name, "company": "Confident AI"}, cfg, variant=variant)
    assert lint(c.text, cfg) == [] and 25 <= c.words <= 50
    assert c.text.startswith("Hi Jeffrey," if name else "Hi Confident AI team,")
    assert c.text.endswith("Resume attached again.\n\nThanks,\nAryan")


def test_lint_catches_em_dash_banned_phrase_and_extra_number(cfg):
    base = compose({"id": 0, "name": "Jo", "company": "X"}, cfg).text   # variant 0 has one number
    assert lint(base, cfg) == []
    assert [v.rule for v in lint(base.replace("buried.", "buried — sorry."), cfg)] == ["banned_char"]
    assert [v.rule for v in lint(base.replace("Just bumping", "Thrilled, just bumping"), cfg)] == ["banned_phrase"]
    assert [v.rule for v in lint(base.replace("January", "Jan 10"), cfg)] == ["too_many_numbers"]
    assert "too_short" in [v.rule for v in lint("Hi Jo,\n\nThanks,\nAryan", cfg)]


def test_compose_refuses_text_that_fails_lint(cfg):
    with pytest.raises(ComposeError, match="too_many_numbers"):
        compose({"id": 1, "name": None, "company": "rule14"}, cfg, variant=1)   # "rule14" + "Jan 10"


# ---- sending --------------------------------------------------------------

def test_mime_reply_in_thread_with_attachment(conn, cfg, tmp_path):
    cold(conn, "ColdCo", "jo@coldco.dev", name="Jo Founder", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    rep = make_run(conn, cfg, g, tmp_path).run()
    ((m, thread_id),) = g.followups()
    assert thread_id == "t1"
    assert m["Subject"] == "Re: USC MS grad" and m["To"] == "jo@coldco.dev"
    assert m["In-Reply-To"] == "<t1-1@mail.example.com>" and "<t1-1@mail.example.com>" in m["References"]
    parts = list(m.iter_attachments())
    assert [(p.get_content_type(), p.get_filename()) for p in parts] == [("application/pdf", "resume.pdf")]
    assert parts[0].get_payload(decode=True) == b"%PDF-1.4 fake resume"
    body = m.get_body(("plain",)).get_content()
    assert body.startswith("Hi Jo,") and lint(body.strip(), cfg) == []
    assert rep.sent == [{"name": "Jo Founder", "company": "ColdCo", "words": rep.sent[0]["words"], "mode": "send"}]


def test_success_records_event_transition_and_next_action(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    make_run(conn, cfg, FakeSender({"t1": sent_thread("t1")}), tmp_path).run()
    l = lead(conn, lid)
    assert (l["state"], l["next_action_at"]) == ("followup_1", "2026-12-09")
    (ev,) = events(conn, lid, "followup_sent")
    d = json.loads(ev["detail"])
    assert ev["gmail_message_id"] == "sent1" and d["mode"] == "send" and 25 <= d["words"] <= 50


def test_draft_mode_creates_drafts_and_never_sends_followups(conn, cfg, tmp_path):
    cfg["sender"]["mode"] = "draft"
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    make_run(conn, cfg, g, tmp_path).run()
    assert g.sent == [] and [t for _, t in g.drafts] == ["t1"]   # no report email in draft mode either
    assert json.loads(events(conn, lid, "followup_sent")[0]["detail"])["mode"] == "draft"


def test_second_run_same_day_sends_nothing_new(conn, cfg, tmp_path):
    cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    cold(conn, "OtherCo", "al@other.dev", thread="t2")
    g = FakeSender({"t1": sent_thread("t1"), "t2": sent_thread("t2")})
    make_run(conn, cfg, g, tmp_path).run()
    assert len(g.followups()) == 2
    # Gmail now shows the follow-ups in the threads
    for t in ("t1", "t2"):
        g.threads[t]["messages"].append(msg(f"{t}-f", "2026-12-02T16:05:00", ME, ["SENT"]))
    rep = make_run(conn, cfg, g, tmp_path, now=datetime(2026, 12, 2, 9, 5)).run()
    assert len(g.followups()) == 2 and rep.sent == []


def test_paced_sends_and_one_retry(conn, cfg, tmp_path):
    for i, co in enumerate(["Alpha", "Beta", "Gamma"]):
        cold(conn, co, f"x@{co.lower()}.dev", thread=f"t{i}")
    g = FakeSender({f"t{i}": sent_thread(f"t{i}") for i in range(3)}, fail=1)
    sleeps = []
    rep = make_run(conn, cfg, g, tmp_path, sleeps=sleeps).run()
    assert len(g.followups()) == 3 and rep.errors == []
    assert sleeps == [60, 60, 60]   # retry of the first send, then before sends 2 and 3


def test_send_failing_twice_is_logged_and_skipped(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")}, fail=2)
    rep = make_run(conn, cfg, g, tmp_path).run()
    assert lead(conn, lid)["state"] == "sent" and "failed after 2 tries" in rep.errors[0]


def test_followup_1_plus_seven_days_becomes_no_reply(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    make_run(conn, cfg, g, tmp_path).run()
    g.threads["t1"]["messages"].append(msg("t1-f", "2026-12-02T16:05:00", ME, ["SENT"]))
    make_run(conn, cfg, g, tmp_path, now=datetime(2026, 12, 8, 8, 5)).run()
    assert lead(conn, lid)["state"] == "followup_1"   # 6 days: not yet
    rep = make_run(conn, cfg, g, tmp_path, now=datetime(2026, 12, 9, 8, 5)).run()
    assert lead(conn, lid)["state"] == "no_reply" and len(rep.no_reply) == 1
    assert len(g.followups()) == 1   # no email for no_reply


# ---- run behaviour --------------------------------------------------------

def test_dry_run_sends_and_writes_nothing(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    lines = []
    g = FakeSender({"t1": sent_thread("t1")})
    r = make_run(conn, cfg, g, tmp_path, dry_run=True)
    r.out = lines.append
    rep = r.run()
    assert g.sent == [] and g.drafts == [] and lead(conn, lid)["state"] == "sent"
    assert not (tmp_path / "logs").exists() and len(rep.planned) == 1
    text = "\n".join(lines)
    assert "To:          jo@coldco.dev" in text and "Subject:     Re: USC MS grad" in text and "Lint:        ok" in text


def test_weekend_sends_nothing(conn, cfg, tmp_path):
    lid = cold(conn, "ColdCo", "jo@coldco.dev", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    rep = make_run(conn, cfg, g, tmp_path, now=datetime(2026, 12, 5, 8, 5)).run()   # Saturday
    assert g.followups() == [] and lead(conn, lid)["state"] == "sent"
    assert rep.skipped[-1].reason == "weekend (weekdays_only)"


def test_report_saved_and_emailed_to_self(conn, cfg, tmp_path):
    cold(conn, "ColdCo", "jo@coldco.dev", name="Jo Founder", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    make_run(conn, cfg, g, tmp_path).run()
    log = (tmp_path / "logs" / "2026-12-02.md").read_text()
    assert "## Sent (1)" in log and "Jo Founder, ColdCo" in log
    (report_mail,) = [email.message_from_bytes(base64.urlsafe_b64decode(r), policy=email.policy.default) for r, t in g.sent if t is None]
    assert report_mail["To"] == "me@example.com"
    assert report_mail["Subject"] == "Coldstart follow-ups – 2026-12-02"


def test_launchd_plist_weekday_hours(cfg):
    p = schedule.build_plist(cfg, "/repo", python="/repo/.venv/bin/python")
    assert p["ProgramArguments"] == ["/repo/.venv/bin/python", "-m", "coldstart.cli", "followups"]
    assert len(p["StartCalendarInterval"]) == 15
    assert {"Weekday": 1, "Hour": 6, "Minute": 5} in p["StartCalendarInterval"]
    assert p["StandardOutPath"] == "/repo/data/logs/launchd.out.log"
    plistlib.dumps(p)   # serializable

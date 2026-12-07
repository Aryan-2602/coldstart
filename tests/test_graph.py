"""Component 8: the LangGraph orchestration, end to end on fakes (Gmail, LLM, sourcing, tailor); no network."""
import json
from datetime import datetime

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langgraph.checkpoint.sqlite")

from coldstart.graph import build as G
from coldstart.graph.deps import Deps
from coldstart.graph.nodes import ORDER
from coldstart.store import db
from coldstart.writer.llm import FakeLLM
from test_writer import CONTEXT, GOOD, NOW, PASS, NewSender, add_verified, cfg  # noqa: F401 (fixture)

SEND_NODES = ["compose", "tailor", "approve", "send"]


def llm():
    """Writer and judge in one fake: the writer prompt gets GOOD, anything else (the judge) gets PASS."""
    return FakeLLM(lambda system, user: GOOD if system.startswith("You write ONLY the subject") else PASS)


class Gmail(NewSender):
    """NewSender + what a shadow comparison reads: today's Gmail sent mail."""

    def __init__(self, sent_today=(), **kw):
        super().__init__(**kw)
        self.today_sent = list(sent_today)
        for i, item in enumerate(self.today_sent):
            to, subject, extra = (item, "hi", {}) if isinstance(item, str) else (item + ({},))[:3]
            hs = [{"name": "To", "value": to}, {"name": "Subject", "value": subject}]
            hs += [{"name": k, "value": v} for k, v in extra.items()]
            self.messages[f"t{i}"] = {"id": f"t{i}", "payload": {"headers": hs}}

    def list_messages(self, query):
        if query.startswith("in:sent after:"):
            self.queries.append(query)
            return [{"id": f"t{i}", "threadId": f"t{i}"} for i in range(len(self.today_sent))]
        return super().list_messages(query)

    def get_message(self, id, format="metadata"):
        return self.messages.get(id) or {"id": id, "payload": {"headers": []}}


def prospect_source(calls):
    """A fake component 7: stores one accepted prospect (status 'new') for the intake node."""
    def run(conn, cfg, **kw):
        calls.append(kw.get("queue"))
        with conn:
            conn.execute("""INSERT INTO prospects(company, domain, role_title, role_url, source, score, score_json,
                               contact_name, contact_title, contact_email, email_source, email_status, company_context,
                               status, found_at, recipient_kind)
                            VALUES ('Acme', 'acme.dev', 'ML Engineer', 'https://acme.dev/jobs/1', 'ats', 0.9, '{}',
                                    'Jo Doe', 'ML Engineer', 'jo@acme.dev', 'apollo', 'verified', ?, 'new', 'x',
                                    'engineer')""", (CONTEXT,))
        return {"found": {"ats": 1}, "dropped": {}, "accepted": [{"company": "Acme"}], "credits": {},
                "top": [{"company": "Acme", "title": "ML Engineer", "score": 0.9}],
                "monitored": {"new": [{"company": "Fluidstack", "lead_id": 8, "state": "awaiting_reply",
                                        "title": "AI Engineer", "url": "https://jobs/x"}]}}
    return run


@pytest.fixture
def env(tmp_path, cfg):
    path = str(tmp_path / "c.db")
    c = db.init_db(db.connect(path))
    c.execute("INSERT INTO mailboxes(name, address) VALUES ('personal', 'me@example.com')")
    c.commit()
    cfg["run"].update({"shadow": False, "graph_db": str(tmp_path / "graph.db")})
    calls, g = [], Gmail()

    def make(**kw):
        d = Deps(cfg=cfg, db_path=path, gmail_factory=kw.pop("gmail_factory", lambda mb: g), mailboxes=["personal"],
                 now=NOW, llm_factory=llm, fetch_factory=lambda: None, source=kw.pop("source", prospect_source(calls)),
                 check=lambda e: {"verdict": "SEND", "reasons": [], "mx": None}, logs_dir=str(tmp_path / "logs"),
                 bounced_path=str(tmp_path / "bounced.txt"), sleep=lambda s: None, rand=lambda a, b: a,
                 out=lambda *_: None, **kw)
        return d
    return {"conn": c, "cfg": cfg, "g": g, "calls": calls, "make": make, "tmp": tmp_path}


def test_the_full_graph_runs_end_to_end_in_order(env):
    status, state, thread = G.start(env["make"](), run_number=1)
    assert status == "done" and thread == "2026-12-09-run1"
    assert state["done"] == ORDER                                   # every node, in order
    assert state["intake"]["queued"][0][:2] == ["Acme", "jo@acme.dev"]
    assert state["compose"]["approved"] == 1 and state["approval"]["approved"] == [1]
    assert [s["to"] for s in state["send"]["sent"]] == ["jo@acme.dev"]
    assert len(env["g"].new_emails()) == 1                          # one first email (the report email aside)
    lead = env["conn"].execute("SELECT state FROM leads").fetchone()
    assert lead["state"] == "sent"
    rep = (env["tmp"] / "logs" / "last_run.md").read_text()
    assert "# Coldstart RUN 1" in rep and "## Your move" in rep and "Fluidstack (lead #8, awaiting_reply): new role" in rep
    assert env["calls"] == [False]                                  # sourcing stored prospects for intake


def test_shadow_writes_nothing_to_gmail_and_compares_with_what_was_actually_sent(env):
    env["conn"].execute("INSERT INTO contacts(email, company, verified_via) VALUES ('old@done.io', 'Done', 'checker')")
    env["conn"].commit()
    g = Gmail(sent_today=["jo@acme.dev",                                        # same person
                          "ceo@acme.dev",                                       # same company, other person
                          "x@else.io",                                          # task only
                          "old@done.io",                                        # Coldstart would refuse
                          ("y@thread.io", "Re: your post", {"In-Reply-To": "<a@b>"}),   # in-thread reply
                          ("z@coldstart.io", "hello", {"X-Coldstart": "first_email"}),  # Coldstart's own
                          "abc123@unsubscribe2.customer.io",                    # automated
                          "me@example.com"])                                    # yourself
    status, state, _ = G.start(env["make"](gmail_factory=lambda mb: g), run_number=1, shadow=True)
    assert status == "done" and g.sent == [] and g.drafts == []        # no Gmail writes at all
    assert [p["to"] for p in state["send"]["planned"]] == ["jo@acme.dev"]
    c = state["shadow_cmp"]
    assert [m["to"] for m in c["same_person"]] == ["jo@acme.dev"]
    assert [(m["to"], m["coldstart_chose"]) for m in c["same_company"]] == [("ceo@acme.dev", "jo@acme.dev")]
    assert [(m["to"], m["why"][:18]) for m in c["refused"]] == [("old@done.io", "already in the DB ")]
    assert [m["to"] for m in c["task_only"]] == ["x@else.io"]
    assert [m["to"] for m in c["in_thread"]] == ["y@thread.io"]
    assert c["coldstart_only"] == [] and c["skipped"] == {"coldstart": 1, "yourself": 1, "automated": 1}
    md = state["report"]["md"]
    assert "## Scheduled task vs Coldstart today" in md
    assert md.index("Scheduled task vs Coldstart today") < md.index("## Caps")     # the first section
    assert "### Task sends Coldstart would have REFUSED (1)\n- old@done.io: already in the DB" in md
    assert env["conn"].execute("SELECT state FROM leads").fetchone()["state"] == "verified"   # nothing sent


def test_shadow_reads_the_sent_folder_since_midnight_pacific(env):
    from coldstart.graph import shadow as SH
    from datetime import date
    g = Gmail()
    G.start(env["make"](gmail_factory=lambda mb: g), run_number=1, shadow=True)
    midnight = SH.midnight_epoch(date(2026, 12, 9), "America/Los_Angeles")
    import calendar
    assert midnight == calendar.timegm((2026, 12, 9, 8, 0, 0))     # 00:00 PST = 08:00 UTC
    assert f"in:sent after:{midnight}" in g.queries


def test_shadow_counts_a_queued_lead_the_task_emailed_as_the_same_person(env):
    add_verified(env["conn"], company="Snorkel", addr="nicole.flannery@snorkel.ai")
    env["cfg"]["first_email"]["max_new_per_run"] = 0                   # nothing planned this run
    g = Gmail(sent_today=["nicoleflannery@snorkel.ai"])
    _, state, _ = G.start(env["make"](gmail_factory=lambda mb: g), run_number=1, shadow=True)
    (m,) = state["shadow_cmp"]["same_person"]
    assert m["company"] == "Snorkel" and m["how"].startswith("in Coldstart's queue (lead #")


def test_every_coldstart_send_carries_the_x_coldstart_header(env):
    import base64
    import email
    status, state, _ = G.start(env["make"](), run_number=1)
    kinds = [email.message_from_bytes(base64.urlsafe_b64decode(r))["X-Coldstart"] for r, _ in env["g"].sent]
    assert sorted(kinds) == ["first_email", "report"]
    from coldstart.followup.send import build_mime
    assert build_mime(from_addr="a@b.c", to="d@e.f", subject="Re: x", body="b", kind="followup")["X-Coldstart"] \
        == "followup"


def test_rerunning_the_same_run_number_redoes_nothing(env):
    deps = env["make"]()
    G.start(deps, run_number=1)
    status, state, _ = G.start(env["make"](), run_number=1)
    assert status == "already_done" and env["calls"] == [False]     # source ran once
    status2, _, thread2 = G.start(env["make"](), run_number=2)
    assert status2 == "done" and thread2 == "2026-12-09-run2"
    assert env["calls"] == [False]                                  # RUN 2 doesn't source ([run] source_runs = [1])


def test_a_crashed_run_resumes_from_its_checkpoint(env):
    crashed = {"n": 0}

    def tailor_crash(conn, cfg, lead_id):
        crashed["n"] += 1
        raise KeyboardInterrupt                                     # not an ordinary node error: the run dies
    env["cfg"]["resume"]["tailor"] = True
    with pytest.raises(KeyboardInterrupt):
        G.start(env["make"](tailor=tailor_crash), run_number=1)
    status, state, _ = G.start(env["make"](tailor=lambda conn, cfg, lead_id: "passed"), run_number=1)
    assert status == "resumed" and env["calls"] == [False]          # sync..compose not redone
    assert state["done"] == ORDER and crashed["n"] == 1


def test_cap_zero_skips_compose_through_send(env):
    env["cfg"]["first_email"]["max_new_per_run"] = 0
    status, state, _ = G.start(env["make"](), run_number=1)
    assert state["done"] == ["sync", "safeguards", "followups", "source", "intake", "report"]
    assert state["caps"]["allowed"] == 0 and env["g"].new_emails() == []


def test_no_verified_leads_skips_compose_through_send(env):
    status, state, _ = G.start(env["make"](source=lambda conn, cfg, **kw: {"found": {}, "dropped": {}}), run_number=1)
    assert not set(SEND_NODES) & set(state["done"]) and state["intake"]["verified_leads"] == 0


def test_a_failing_node_is_recorded_and_the_run_continues(env):
    def broken(conn, cfg, **kw):
        raise RuntimeError("HN is down")
    status, state, _ = G.start(env["make"](source=broken), run_number=1)
    assert status == "done" and state["done"] == ["sync", "safeguards", "followups", "source", "intake", "report"]
    assert state["errors"] == ["source: RuntimeError: HN is down"]
    assert "## Errors (1)" in state["report"]["md"]


def test_a_failed_sync_blocks_sending(env, cfg):
    add_verified(env["conn"])

    def factory(mb):
        raise RuntimeError("token expired")
    status, state, _ = G.start(env["make"](gmail_factory=factory), run_number=1)
    assert any("sync personal" in e for e in state["errors"]) and state["blocked"]
    assert ["followups", "sync of personal failed: nothing is sent this run"] in state["skipped"]
    assert not set(SEND_NODES) & set(state["done"])


def _rejected_version(conn, lead_id, critic, status="rejected"):
    from coldstart.resume import versions as V
    V.store(conn, lead_id, status=status, bank_sha256="x", selection=None, critic=critic, gaps=None)


def test_a_failed_tailor_reports_the_reason(env):
    env["cfg"]["resume"]["tailor"] = True

    def tailor(conn, cfg, lead_id):
        _rejected_version(conn, lead_id, {"attempts": [{"passed": False, "selection": [
            "skill_wrong_label: 'AWS' is a data/infra skill; 'Generative AI' holds framework"],
            "judge_violations": []}]})
        return "rejected"
    _, state, _ = G.start(env["make"](tailor=tailor), run_number=1)
    assert ("base resume for Acme (lead #1): critic (1 attempt): skill_wrong_label: 'AWS' is a data/infra skill"
            in state["report"]["md"])


def test_failure_reason_names_the_stage():
    from coldstart.resume.versions import failure_reason
    row = lambda critic, status="rejected": {"status": status, "critic_json": json.dumps(critic)}  # noqa: E731
    assert failure_reason(row({"attempts": [], "fidelity": ["font Arial on line 3", "colour #1155CC"]})) == \
        "fidelity: font Arial on line 3; colour #1155CC"
    assert failure_reason(row({"attempts": [], "render": "2 pages after dropping 3 bullets"})) == \
        "page: 2 pages after dropping 3 bullets"
    assert failure_reason(row({"attempts": [{"selection": ["a: 1"]}, {"selection": ["b: 2", "c: 3", "d: 4", "e: 5"],
                                                                       "judge_violations": []}]})) == \
        "critic (2 attempts): b: 2; c: 3; d: 4; +1 more"
    assert failure_reason(row([["llm_error: 503"]], status="error")) == "llm error: llm_error: 503"
    assert failure_reason(row({}, status="passed")) is None


def test_a_failed_tailor_falls_back_to_the_base_resume(env):
    env["cfg"]["resume"]["tailor"] = True
    status, state, _ = G.start(env["make"](tailor=lambda conn, cfg, lead_id: "rejected"), run_number=1)
    assert state["tailor"]["base_resume"] == [{"lead_id": 1, "company": "Acme", "why": "rejected"}]
    assert state["send"]["sent"][0]["attachment"] == "resume.pdf"
    assert "base resume for Acme (lead #1): rejected" in state["report"]["md"]


def test_review_mode_pauses_for_approval_and_resumes(env):
    env["cfg"]["run"]["approval"] = "review"
    status, state, thread = G.start(env["make"](), run_number=1)
    assert status == "waiting_approval" and "send" not in state["done"] and env["g"].new_emails() == []
    (tid, drafts), = G.waiting_threads(env["make"]())
    assert tid == thread and drafts[0]["company"] == "Acme"
    assert G.start(env["make"](), run_number=1)[0] == "waiting_approval"     # a re-run doesn't skip the gate
    status, state, _ = G.resume(env["make"](), {"approve": "all", "reject": []})
    assert status == "done" and state["done"] == ORDER and len(env["g"].new_emails()) == 1


def test_review_mode_reject_marks_the_draft_and_sends_nothing(env):
    env["cfg"]["run"]["approval"] = "review"
    G.start(env["make"](), run_number=1)
    status, state, _ = G.resume(env["make"](), {"approve": [], "reject": [1]})
    assert status == "done" and state["approval"]["rejected"] == [1] and env["g"].new_emails() == []
    assert env["conn"].execute("SELECT status FROM drafts WHERE id = 1").fetchone()[0] == "rejected"


def test_run_number_follows_the_pacific_hour():
    assert [G.run_number_for(datetime(2026, 12, 9, h, 5)) for h in (5, 6, 7, 8, 9)] == [1, 1, 2, 3, 3]


def test_schedule_runs_the_graph_at_6_7_8_and_replaces_the_old_job(cfg):
    from coldstart.followup import schedule
    p = schedule.build_plist(cfg, "/repo", python="/py")
    assert schedule.LABEL == "dev.coldstart.run" and "dev.coldstart.followups" in schedule.OLD_LABELS
    assert p["ProgramArguments"] == ["/py", "-m", "coldstart.cli", "run"]
    assert {(i["Hour"], i["Minute"]) for i in p["StartCalendarInterval"]} == {(6, 5), (7, 5), (8, 5)}
    assert {i["Weekday"] for i in p["StartCalendarInterval"]} == {1, 2, 3, 4, 5}
    from coldstart import config
    assert config.merge({})["run"]["shadow"] is True                   # shadow until you flip it

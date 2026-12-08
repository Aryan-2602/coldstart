import base64
import email
import email.policy
import json
from datetime import date, datetime, timedelta

import pytest

from coldstart import config, queue
from coldstart.followup import select
from coldstart.store import db
from coldstart.writer import assemble as A
from coldstart.writer import critic, write
from coldstart.writer.llm import FakeLLM
from coldstart.writer.send_new import SendNewRun
from test_followup import FakeSender

NOW = datetime(2026, 12, 9, 9, 0)   # Wednesday, Pacific
FACTS = ["MS Data Science at USC, finishing Dec 2026.",
         "Inferno: LLM inference engine: INT8 KV-cache quantization (2x memory), continuous batching.",
         "Clausewise: QLoRA fine-tune for legal clause classification."]
CONTEXT = "Acme builds fast inference for coding agents. We are hiring ML engineers to cut serving cost."

ASK = ("Would you be open to a quick 15-minute chat? I'm available to start Jan 10 on OPT, either full-time or "
       "part-time, without immediate sponsorship.")
ASK_VC = ("Would you be open to a quick 15-minute chat about whether any of your portfolio companies are hiring ML "
          "or AI engineers? I'm available to start Jan 10 on OPT, without immediate sponsorship.")
ASK_NT = ("Do you place ML or data roles? If not, could you point me to the recruiter who does? I'm available to "
          "start Jan 10 on OPT, without immediate sponsorship.")
CODE = "Code's here if useful: github.com/Aryan-2602/inferno"
CODE_NLP = "Code's here if useful: github.com/Aryan-2602/clausewise"
CODE_GEN = "Portfolio's here if useful: aryanmaheshwari.is-a.dev"
OPENER = "I'm finishing my MS in Data Science at USC."
CLOSING = "Resume attached.\n\nThanks,\nAryan"

GOOD = {"subject": "USC MS Data Science, ML engineer, interested in Acme",
        "middle": "Acme builds fast inference for coding agents. I built Inferno with KV-cache quantization "
                  "(2x memory).",
        "aryan_claims": [{"text": "I built Inferno with KV-cache quantization (2x memory)", "fact_id": "F2"}],
        "company_claims": [{"text": "Acme builds fast inference for coding agents",
                            "source_quote": "Acme builds fast inference for coding agents"}]}
INFERNO = [{"text": "x", "fact_id": "F2"}]
PASS = {"honesty": {"score": 5, "reason": "all supported"}, "specificity": {"score": 4, "reason": "ties F2 to Acme"},
        "tone": {"score": 5, "reason": "plain"}, "unsupported_statements": []}


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    return config.merge({
        "sender": {"mailbox": "personal", "resume_path": str(tmp_path / "resume.pdf"), "mode": "send"},
        "about": {"facts": FACTS},
        "exclude": {"followup_domains": ["diffusion.io"]},
        "first_email": {"opener": OPENER, "code_line_default": CODE, "code_line_nlp": CODE_NLP,
                        "code_line_general": CODE_GEN, "ask": ASK, "ask_vc": ASK_VC,
                        "ask_nontech_recruiter": ASK_NT, "closing": CLOSING},
    })


@pytest.fixture
def conn(tmp_path):
    c = db.init_db(db.connect(str(tmp_path / "t.db")))
    c.execute("INSERT INTO mailboxes(name, address) VALUES ('personal', 'me@example.com')")
    c.commit()
    yield c
    c.close()


def add_verified(conn, company="Acme", addr="jo@acme.dev", first="Jo", kind="engineer", context=CONTEXT,
                 title="ML Engineer"):
    with conn:
        cid = conn.execute("INSERT INTO contacts(name, first_name, title, email, company, verified_via) "
                           "VALUES (?,?,?,?,?, 'checker')", (f"{first} Doe" if first else None, first, title, addr,
                                                             company)).lastrowid
        lid = conn.execute("INSERT INTO leads(company, contact_id, origin, mailbox, state, recipient_kind, "
                           "company_context, created_at, updated_at) VALUES (?,?, 'cold', 'personal', 'verified', "
                           "?, ?, 'x', 'x')", (company, cid, kind, context)).lastrowid
    return write.lead_row(conn, lid)


def lead_dict(**kw):
    base = {"id": 1, "company": "Acme", "email": "jo@acme.dev", "name": "Jo Doe", "first_name": "Jo",
            "title": "ML Engineer", "recipient_kind": "engineer", "company_context": CONTEXT}
    return base | kw


# ---- assembly -------------------------------------------------------------

def test_recruiter_email_has_exact_fixed_lines(cfg):
    e = A.assemble(cfg, lead_dict(recipient_kind="recruiter"), "Subj", "Middle text here.", INFERNO)
    assert e.body == f"Hi Jo,\n\n{OPENER} Middle text here.\n\n{CODE}\n\n{ASK}\n\n{CLOSING}"


def test_generic_inbox_greets_the_company_team(cfg):
    e = A.assemble(cfg, lead_dict(email="careers@acme.dev", first_name="Jo"), "S", "M.", INFERNO)
    assert e.body.startswith("Hi Acme team,\n\n")


def test_vc_gets_vc_ask(cfg):
    e = A.assemble(cfg, lead_dict(recipient_kind="vc"), "S", "M.", INFERNO)
    assert f"\n\n{ASK_VC}\n\n{CLOSING}" in e.body


def test_nontech_recruiter_gets_its_ask_and_the_portfolio(cfg):
    e = A.assemble(cfg, lead_dict(recipient_kind="nontech_recruiter"), "S", "M.", INFERNO)
    assert e.body == f"Hi Jo,\n\n{OPENER} M.\n\n{CODE_GEN}\n\n{ASK_NT}\n\n{CLOSING}"


def test_a_cited_project_always_gets_its_own_link_even_at_an_nlp_company(cfg):
    legal = lead_dict(company_context="We do document AI for legal contracts.")
    e = A.assemble(cfg, legal, "S", "M.", INFERNO)
    assert e.link_choice == "default" and CODE in e.body and CODE_NLP not in e.body
    e = A.assemble(cfg, legal, "S", "M.", [{"text": "x", "fact_id": "F1"}])     # no project cited: context decides
    assert e.link_choice == "nlp" and CODE_NLP in e.body


def test_grounding_needs_a_quote_for_company_sentences_and_a_fact_for_first_person_ones(cfg):
    facts = cfg["about"]["facts"]
    ok = critic.grounding_checks(facts, CONTEXT, GOOD["middle"], GOOD["aryan_claims"], GOOD["company_claims"],
                                 company="Acme")
    assert ok == []
    v = critic.grounding_checks(facts, CONTEXT, "Your team ships fast. " + GOOD["middle"].split(". ", 1)[1],
                                GOOD["aryan_claims"], [], company="Acme")
    assert [x.rule for x in v] == ["unquoted_company_claim"]
    made_up = "I built Inferno and ran it for three hospitals"
    v = critic.grounding_checks(facts, CONTEXT, f"Acme builds fast inference for coding agents. {made_up}.",
                                [{"text": made_up, "fact_id": "F2"}], GOOD["company_claims"], company="Acme")
    assert [x.rule for x in v] == ["first_person_not_in_fact"] and "of its words are in the fact" in str(v[0])
    assert critic.fact_overlap("I built Inferno with KV-cache quantization (2x memory)", facts[1]) >= 0.6


# ---- grounding ------------------------------------------------------------

def ground(middle, claims, company=()):
    return [v.rule for v in critic.grounding_checks(FACTS, CONTEXT, middle, claims, list(company))]


def test_number_from_cited_fact_passes_and_other_number_fails():
    ok = "Inferno uses INT8 KV-cache quantization for 2x memory savings."
    assert ground(ok, [{"text": "INT8 KV-cache quantization for 2x memory", "fact_id": "F2"}]) == []
    bad = ok.replace("2x", "3x")
    assert ground(bad, [{"text": "INT8 KV-cache quantization for 3x memory", "fact_id": "F2"}]) == \
        ["number_not_in_cited_fact"]


def test_company_quote_must_be_verbatim_in_context():
    claims = [{"text": "Acme serves models on the edge", "source_quote": "Acme serves models on the edge"}]
    assert ground("Acme serves models on the edge.", [], claims) == ["company_quote_not_in_context"]
    ok = [{"text": "hiring ML engineers", "source_quote": "we are  HIRING ml engineers"}]   # case/space-insensitive
    assert ground("You are hiring ML engineers.", [], ok) == []


def test_unknown_fact_and_claim_not_in_middle():
    rules = ground("Short middle.", [{"text": "built a rocket", "fact_id": "F9"}])
    assert rules == ["unknown_fact_id", "claim_not_in_middle"]


def test_regression_hard_part_line_fails_grounding_and_judge(cfg):
    middle = "The hard part was always getting the agent to show its evidence."
    assert ground(middle, []) == ["uncited_first_person_claim"]
    judge = FakeLLM({"honesty": {"score": 2, "reason": "claims an experience not in the facts"},
                     "specificity": {"score": 3, "reason": "vague"}, "tone": {"score": 4, "reason": "ok"},
                     "unsupported_statements": [middle]})
    e = A.assemble(cfg, lead_dict(), "Agents at Acme", middle, [])
    v = critic.critique(cfg, lead_dict(), e, {"aryan_claims": [], "company_claims": []}, judge)
    assert v.judge["honesty"]["score"] < 5 and not v.passed
    assert {"uncited_first_person_claim", "judge_honesty", "judge_unsupported"} <= {x.rule for x in v.violations}


# ---- rules ----------------------------------------------------------------

def rules_for(cfg, middle, subject="USC MS Data Science, ML engineer, interested in Acme"):
    lead = lead_dict()
    return [v.rule for v in critic.rule_checks(cfg, A.assemble(cfg, lead, subject, middle, INFERNO), lead)]


BASE_MIDDLE = "Acme builds fast inference. Inferno uses INT8 KV-cache quantization."


def test_clean_middle_passes_rules(cfg):
    assert rules_for(cfg, BASE_MIDDLE) == []


@pytest.mark.parametrize("middle, rule", [
    (BASE_MIDDLE.replace("inference. Inferno", "inference \u2014 Inferno"), "banned_char"),
    (BASE_MIDDLE + " Let's talk!", "banned_char"),
    ("I'm thrilled that " + BASE_MIDDLE, "banned_phrase"),
    (BASE_MIDDLE.replace("INT8", "INT8 at 2x"), "too_many_numbers"),       # 8 and 2: two in the middle
    (" ".join(["word"] * 45) + ".", "middle_too_long"),
    (" ".join(["word"] * 52) + ".", "too_long"),                             # body > 90
])
def test_each_rule_violation(cfg, middle, rule):
    assert rule in rules_for(cfg, middle)


def test_fixed_lines_numbers_are_exempt(cfg):
    # "15-minute", "Jan 10" and "2602" are in the fixed lines; one number in the middle is still fine
    assert rules_for(cfg, BASE_MIDDLE) == [] and "too_many_numbers" not in rules_for(cfg, BASE_MIDDLE)


# ---- write / rewrite loop -------------------------------------------------

def bad(n):
    return GOOD | {"middle": GOOD["middle"] + " The hard part was learning to love latency." * n}


def test_rewrite_loop_passes_on_third_attempt(conn, cfg):
    lead = add_verified(conn)
    writer = FakeLLM(bad(1), bad(1), GOOD)
    r = write.write_lead(conn, cfg, lead, writer, FakeLLM(PASS))
    assert [a.status for a in r.attempts] == ["rejected", "rejected", "approved"] and r.approved
    assert "uncited_first_person_claim" in writer.calls[1]["user"]   # violations fed back
    rows = conn.execute("SELECT attempt, status FROM drafts ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [(1, "rejected"), (2, "rejected"), (3, "approved")]


def test_three_failures_rejected_and_nothing_sent(conn, cfg, tmp_path):
    lead = add_verified(conn)
    r = write.write_lead(conn, cfg, lead, FakeLLM(bad(1)), FakeLLM(PASS))
    assert len(r.attempts) == 3 and not r.approved
    g = NewSender()
    rep = SendNewRun(conn, cfg, gmail=g, address="me@example.com", now=NOW, out=lambda *_: None,
                     logs_dir=tmp_path / "logs", sleep=lambda s: None, rand=lambda a, b: a).run()
    assert g.new_emails() == [] and rep.rejected and "uncited_first_person_claim" in rep.rejected[0]["reasons"]


def test_judge_error_rejects(conn, cfg):
    lead = add_verified(conn)
    r = write.write_lead(conn, cfg, lead, FakeLLM(GOOD), FakeLLM(RuntimeError("quota")))
    assert not r.approved and all("judge_failed" in [v.rule for v in a.violations] for a in r.attempts)


def test_good_draft_is_approved_and_stored(conn, cfg):
    lead = add_verified(conn)
    r = write.write_lead(conn, cfg, lead, FakeLLM(GOOD), FakeLLM(PASS))
    assert r.approved and len(r.attempts) == 1
    d = conn.execute("SELECT * FROM drafts").fetchone()
    assert d["status"] == "approved" and d["body"].startswith("Hi Jo,\n\nI'm finishing my MS")
    assert json.loads(d["claims_json"])["aryan_claims"][0]["fact_id"] == "F2"


# ---- intake ---------------------------------------------------------------

def test_queue_intake_refusals_and_success(conn, cfg, tmp_path):
    # an Acme lead emailed 5 days ago puts Acme in cooldown
    old = add_verified(conn, company="Acme", addr="old@acme.dev")
    with conn:
        conn.execute("UPDATE leads SET state='sent' WHERE id=?", (old["id"],))
        conn.execute("INSERT INTO events(lead_id, type, at) VALUES (?, 'sent', '2026-12-04')", (old["id"],))
    csv = tmp_path / "q.csv"
    csv.write_text(
        "name,first_name,title,company,email,email_status,recipient_kind,company_context,source,notes\n"
        "Ex Trap,Ex,Recruiter,Trapco,ex@trapco.dev,extrapolated,recruiter,ctx,Apollo,\n"
        "Bad Mx,Bad,Engineer,Deadco,bad@deadco.dev,verified,engineer,ctx,Apollo,\n"
        "Will K,Will,CTO,Diffusion,will@diffusion.io,verified,engineer,ctx,Apollo,\n"
        "New Person,New,Engineer,Acme,new@acme.dev,verified,engineer,ctx,Apollo,\n"
        "Good One,Good,Recruiter,Goodco,good@goodco.dev,Verified,,We build evals.,Apollo,note\n")

    def check(e):
        if e.endswith("deadco.dev"):
            return {"verdict": "REJECT", "reasons": ["no_mx"], "mx": []}
        return {"verdict": "SEND", "reasons": [], "mx": ["mx.example"]}
    res = queue.add_csv(conn, cfg, csv, check=check, today=date(2026, 12, 9))
    reasons = {r.company: r.reason for r in res}
    assert reasons["Trapco"] == "Apollo status extrapolated: never send unverified/extrapolated"
    assert reasons["Deadco"] == "checker REJECT: no_mx"
    assert reasons["Diffusion"] == "excluded domain diffusion.io"
    assert reasons["Acme"].startswith("company cooldown: old@acme.dev")
    assert reasons["Goodco"] is None
    lead = write.lead_row(conn, [r for r in res if r.ok][0].lead_id)
    assert (lead["state"], lead["origin"], lead["verified_via"], lead["recipient_kind"]) == \
        ("verified", "cold", "checker", "recruiter")
    assert lead["company_context"] == "We build evals." and lead["first_name"] == "Good"
    note = conn.execute("SELECT detail FROM events WHERE lead_id=? AND type='note'", (lead["id"],)).fetchone()
    assert json.loads(note[0])["apollo"] == "verified"
    # a second import of the same person is refused (dot-insensitive)
    csv.write_text("name,company,email,email_status\nGood One,Goodco,g.o.o.d@goodco.dev,verified\n")
    (again,) = queue.add_csv(conn, cfg, csv, check=check, today=date(2026, 12, 9))
    assert again.reason.startswith("already in the DB as good@goodco.dev")


# ---- send-new -------------------------------------------------------------

class NewSender(FakeSender):
    def __init__(self, bounces=0, sent_to=()):
        super().__init__({})
        self.bounces = bounces
        for i, (to, when) in enumerate(sent_to):
            self.messages[f"old{i}"] = {"id": f"old{i}", "internalDate": str(int(when.timestamp() * 1000)),
                                        "payload": {"headers": [{"name": "To", "value": to}]}}
        self.sent_to = sent_to

    def list_messages(self, query):
        self.queries.append(query)
        if "mailer-daemon" in query:
            return [{"id": f"b{i}", "threadId": f"b{i}"} for i in range(self.bounces)]
        hits = []
        for i, (to, _) in enumerate(self.sent_to):
            if query.startswith("in:sent to:") and query.split("to:", 1)[1] in to:
                hits.append({"id": f"old{i}", "threadId": f"old{i}"})
        return hits

    def send_message(self, raw, thread_id=None):
        r = super().send_message(raw, thread_id)
        return r | {"threadId": thread_id or f"thread-{r['id']}"}

    def new_emails(self):
        msgs = [email.message_from_bytes(base64.urlsafe_b64decode(r), policy=email.policy.default)
                for r, t in self.sent if t is None]
        return [m for m in msgs if m["X-Coldstart"] != "report"]


def approve(conn, cfg, n, **kw):
    leads = []
    for i in range(n):
        co = f"Company{chr(65 + i)}"
        lead = add_verified(conn, company=co, addr=f"jo@{co.lower()}.dev", context=CONTEXT.replace("Acme", co), **kw)
        good = json.loads(json.dumps(GOOD).replace("Acme", co))
        assert write.write_lead(conn, cfg, lead, FakeLLM(good), FakeLLM(PASS)).approved
        leads.append(lead)
    return leads


def send_new(conn, cfg, g, tmp_path, **kw):
    return SendNewRun(conn, cfg, gmail=g, address="me@example.com", now=kw.pop("now", NOW), out=lambda *_: None,
                      logs_dir=tmp_path / "logs", sleep=lambda s: None, rand=lambda a, b: a, **kw).run()


def test_run_cap_sends_ten_of_twelve(conn, cfg, tmp_path):
    approve(conn, cfg, 12)
    g = NewSender()
    rep = send_new(conn, cfg, g, tmp_path)
    assert len(rep.sent) == 10 and len(rep.remaining) == 2


def test_bounce_safeguard_caps_the_day_at_ten(conn, cfg, tmp_path):
    cfg["first_email"]["max_new_per_run"] = 30
    approve(conn, cfg, 12)
    g = NewSender(bounces=2)
    rep = send_new(conn, cfg, g, tmp_path)
    assert len(rep.sent) == 10 and any("Deliverability safeguard" in c for c in rep.caps)


def test_dot_insensitive_duplicate_is_skipped(conn, cfg, tmp_path):
    lead = add_verified(conn, company="X", addr="jdoe@x.com", context=CONTEXT.replace("Acme", "X"))
    good = json.loads(json.dumps(GOOD).replace("Acme", "X"))
    write.write_lead(conn, cfg, lead, FakeLLM(good), FakeLLM(PASS))
    g = NewSender(sent_to=[("J Doe <j.doe@x.com>", datetime(2026, 10, 1))])
    rep = send_new(conn, cfg, g, tmp_path)
    assert rep.sent == [] and rep.skipped[0].reason == "already emailed in Gmail on 2026-10-01"


def test_gmail_company_cooldown(conn, cfg, tmp_path):
    approve(conn, cfg, 1)
    g = NewSender(sent_to=[("other@companya.dev", datetime(2026, 12, 1))])
    rep = send_new(conn, cfg, g, tmp_path)
    assert rep.sent == [] and rep.skipped[0].reason.startswith("company cooldown: Gmail shows mail to other@companya.dev")


def test_after_send_component_4_takes_over(conn, cfg, tmp_path):
    (lead,) = approve(conn, cfg, 1)
    g = NewSender()
    rep = send_new(conn, cfg, g, tmp_path)
    (m,) = g.new_emails()
    assert m["Subject"] == "USC MS Data Science, ML engineer, interested in CompanyA" and "In-Reply-To" not in m
    assert [p.get_filename() for p in m.iter_attachments()] == ["resume.pdf"]
    row = write.lead_row(conn, lead["id"])
    assert (row["state"], row["next_action_at"], row["gmail_thread_id"]) == ("sent", "2026-12-16", "thread-sent1")
    assert conn.execute("SELECT status FROM drafts WHERE lead_id=?", (lead["id"],)).fetchone()[0] == "sent"
    assert len(rep.sent) == 1
    eligible, _ = select.candidates(conn, cfg, date(2026, 12, 15))
    assert eligible == []
    eligible, _ = select.candidates(conn, cfg, date(2026, 12, 16))
    assert [l["id"] for l in eligible] == [lead["id"]]


def test_send_new_dry_run_writes_nothing(conn, cfg, tmp_path):
    (lead,) = approve(conn, cfg, 1)
    g = NewSender()
    rep = send_new(conn, cfg, g, tmp_path, dry_run=True)
    assert g.sent == [] and len(rep.planned) == 1
    assert write.lead_row(conn, lead["id"])["state"] == "verified" and not (tmp_path / "logs").exists()


def test_weekend_sends_nothing(conn, cfg, tmp_path):
    approve(conn, cfg, 1)
    g = NewSender()
    rep = send_new(conn, cfg, g, tmp_path, now=datetime(2026, 12, 12, 9, 0))
    assert g.new_emails() == [] and rep.skipped[0].reason == "weekend (weekdays_only)"


# ---- non-retryable API errors ---------------------------------------------

from types import SimpleNamespace



def genai_errors():
    """google-genai is an optional extra: only the tests that build its error types need it."""
    pytest.importorskip("google.genai")
    from google.genai import errors
    return errors

from coldstart import cli
from coldstart.writer import llm as llm_mod
from coldstart.writer.llm import LLMConfigError, classify_api_error

MODEL_404 = LLMConfigError("Gemini model 'gemini-nope' not found (404): set GEMINI_MODEL to a valid model name",
                           "GEMINI_MODEL", 404)


def client_error(code, status, message):
    return genai_errors().ClientError(code, {"error": {"code": code, "status": status, "message": message}})


@pytest.mark.parametrize("err, env", [
    (lambda: client_error(404, "NOT_FOUND", "models/gemini-nope is not found"), "GEMINI_MODEL"),
    (lambda: client_error(401, "UNAUTHENTICATED", "Request had invalid authentication credentials."),
     "GEMINI_API_KEY"),
    (lambda: client_error(403, "PERMISSION_DENIED", "Permission denied"), "GEMINI_API_KEY"),
    (lambda: client_error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."),
     "GEMINI_API_KEY"),
    (lambda: client_error(400, "INVALID_ARGUMENT", "response_json_schema is not supported"), "GEMINI_MODEL"),
])
def test_non_retryable_errors_name_the_env_var(err, env):
    e = classify_api_error(err(), model="gemini-nope", model_env="GEMINI_MODEL", key_env="GEMINI_API_KEY")
    assert isinstance(e, LLMConfigError) and e.env_var == env and env in str(e)


@pytest.mark.parametrize("err", [
    lambda: genai_errors().ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE",
                                                       "message": "overloaded"}}),
    lambda: client_error(429, "RESOURCE_EXHAUSTED", "quota"),
    lambda: ValueError("not json"),
])
def test_transient_and_content_errors_are_not_fatal(err):
    assert classify_api_error(err(), model="m", model_env="GEMINI_MODEL", key_env="GEMINI_API_KEY") is None


def test_gemini_client_raises_config_error_for_404():
    g = object.__new__(llm_mod.GeminiLLM)
    g.model, g.temperature, g.model_env, g.key_env = "gemini-nope", 0.4, "GEMINI_MODEL", "GEMINI_API_KEY"

    def generate_content(**kw):
        raise client_error(404, "NOT_FOUND", "models/gemini-nope is not found")
    g._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    with pytest.raises(LLMConfigError) as ei:
        g.complete_json("sys", "user", {"type": "object"})
    assert ei.value.env_var == "GEMINI_MODEL"


def test_writer_config_error_stops_without_rewrites(conn, cfg):
    lead = add_verified(conn)
    writer, judge = FakeLLM(MODEL_404), FakeLLM(PASS)
    with pytest.raises(write.ComposeAborted) as ei:
        write.write_lead(conn, cfg, lead, writer, judge)
    assert len(writer.calls) == 1 and judge.calls == []          # no rewrite, no judge call
    assert ei.value.error.env_var == "GEMINI_MODEL"
    rows = conn.execute("SELECT attempt, status FROM drafts").fetchall()
    assert [tuple(r) for r in rows] == [(1, "error")]


def test_judge_config_error_stops_and_keeps_the_draft_text(conn, cfg):
    lead = add_verified(conn)
    writer = FakeLLM(GOOD)
    judge = FakeLLM(LLMConfigError("Gemini rejected the API key (401 UNAUTHENTICATED): check GEMINI_API_KEY",
                                   "GEMINI_API_KEY", 401))
    with pytest.raises(write.ComposeAborted) as ei:
        write.write_lead(conn, cfg, lead, writer, judge)
    assert len(writer.calls) == 1 and ei.value.error.env_var == "GEMINI_API_KEY"
    d = conn.execute("SELECT status, body, judge_json FROM drafts").fetchone()
    assert d["status"] == "error" and d["body"].startswith("Hi Jo,")
    assert "judge_api_error" in d["judge_json"]


def test_error_draft_does_not_block_a_later_compose(conn, cfg):
    lead = add_verified(conn)
    with pytest.raises(write.ComposeAborted):
        write.write_lead(conn, cfg, lead, FakeLLM(MODEL_404), FakeLLM(PASS))
    assert [r["id"] for r in write.leads_to_write(conn)] == [lead["id"]]


CFG_TOML = """
[sender]
resume_path = "{resume}"
[about]
facts = ["MS Data Science at USC.", "Inferno: KV-cache quantization (2x memory)."]
[first_email]
opener = "I'm finishing my MS."
code_line_default = "Code: x"
code_line_nlp = "Code: y"
code_line_general = "Site: z"
ask = "Open to a quick chat?"
ask_vc = "Open to a quick chat?"
ask_nontech_recruiter = "Do you place ML roles?"
closing = "Thanks,\\nAryan"
"""


def test_cli_compose_stops_whole_run_on_first_config_error(tmp_path, monkeypatch, capsys):
    (tmp_path / "r.pdf").write_bytes(b"x")
    (tmp_path / "outreach.toml").write_text(CFG_TOML.format(resume=tmp_path / "r.pdf"))
    monkeypatch.setenv("COLDSTART_CONFIG", str(tmp_path / "outreach.toml"))
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "cli.db"))
    c = db.init_db(db.connect(str(tmp_path / "cli.db")))
    add_verified(c, company="Acme", addr="a@acme.dev")
    add_verified(c, company="Beta", addr="b@beta.dev")
    c.close()
    fake = FakeLLM(MODEL_404)
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg, **kw: fake)
    assert cli.main(["compose", "--all-verified"]) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("error: Gemini model 'gemini-nope' not found (404)")
    assert "fix GEMINI_MODEL" in err[0]
    assert len(fake.calls) == 1                                   # Beta was never attempted
    c = db.connect(str(tmp_path / "cli.db"))
    assert [tuple(r) for r in c.execute("SELECT lead_id, status FROM drafts")] == [(1, "error")]


# ---- schema v4 ------------------------------------------------------------

def test_v3_drafts_migrate_to_latest_with_error_status(tmp_path):
    c = db.init_db(db.connect(str(tmp_path / "v3.db")))
    lead = add_verified(c)
    c.executescript("""
        DROP TABLE drafts;
        CREATE TABLE drafts (id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id),
          attempt INTEGER NOT NULL, subject TEXT, body TEXT, middle TEXT, link_choice TEXT, claims_json TEXT,
          lint_json TEXT, grounding_json TEXT, judge_json TEXT,
          status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'sent')),
          created_at TEXT NOT NULL, sent_message_id TEXT);
        PRAGMA user_version = 3;""")
    c.execute("INSERT INTO drafts(lead_id, attempt, subject, status, created_at) VALUES (?, 1, 'kept', 'approved', 'x')",
              (lead["id"],))
    c.commit()
    db.init_db(c)
    assert db.schema_version(c) == db.LATEST
    assert c.execute("SELECT subject, status FROM drafts").fetchone()[:] == ("kept", "approved")
    c.execute("INSERT INTO drafts(lead_id, attempt, status, created_at) VALUES (?, 2, 'error', 'x')", (lead["id"],))


# ---- .env -----------------------------------------------------------------

def test_dotenv_loaded_and_shell_wins(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("COLDSTART_T_SHELL=from_file\nCOLDSTART_T_FILE=from_file\n"
                                   f"COLDSTART_DB={tmp_path / 'from_env_file.db'}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLDSTART_T_SHELL", "from_shell")
    for k in ("COLDSTART_T_FILE", "COLDSTART_DB"):
        monkeypatch.delenv(k, raising=False)
    import os
    try:
        assert cli.main(["outbox"]) == 0                          # main() loads .env first
        assert os.environ["COLDSTART_T_SHELL"] == "from_shell"
        assert os.environ["COLDSTART_T_FILE"] == "from_file"
        assert (tmp_path / "from_env_file.db").exists()           # COLDSTART_DB came from .env
    finally:
        for k in ("COLDSTART_T_FILE", "COLDSTART_DB"):
            os.environ.pop(k, None)


# ---- live-run regressions (data/test.db drafts #10, #12, #13-15) ----------

REAL_FACTS = [
    "MS Data Science at USC, finishing Dec 2026. Based in LA. On OPT, start Jan 10, no immediate sponsorship.",
    "Inferno: LLM inference engine: INT8 KV-cache quantization (2x memory, 1.58 PPL), continuous batching, "
    "speculative decoding (Qwen2.5-0.5B drafting for 1.5B), p50/p95/p99 latency harness benchmarked against vLLM.",
    "Clausewise: QLoRA fine-tune for 41-class legal clause classification, 5.4x over baseline on 1,244 test examples.",
    "Hackathon: 1st of 100+ teams with an 8-agent system.",
    "Convexia (YC'25): built evals across 6 models with MLflow/SHAP, 100% reproducible.",
]
DISTYL = ("Distyl partners with the most ambitious enterprises to design and operationalize their AI transformations. "
          "It delivers production AI systems in weeks or months across some of the world's most complex operating "
          "environments, deploying purpose-built products that are customized to the business.")
SNORKEL = ("Snorkel AI builds specialized training data, benchmarks, and evaluation environments. Snorkel partners with "
           "frontier AI teams to build research-grade datasets, evaluation systems, and runnable environments.")
PRIMARY = ("We back founders building things the world hasn't seen yet, at the moment before the world believes. "
           "Primary is a specialized and scaled seed fund designed to actually deliver.")


@pytest.fixture
def real_cfg(cfg):
    cfg["about"]["facts"] = REAL_FACTS
    return cfg


def test_link_inferno_middle_at_distyl_gets_inferno_link(real_cfg):
    lead = lead_dict(company="Distyl", company_context=DISTYL, title="Recruiter", recipient_kind="recruiter")
    e = A.assemble(real_cfg, lead, "S", "M.", [{"text": "I built Inferno", "fact_id": "F2"}])
    assert e.link_choice == "default" and e.fixed["code_line"] == CODE


def test_link_convexia_evals_middle_at_snorkel_gets_portfolio(real_cfg):
    lead = lead_dict(company="Snorkel AI", company_context=SNORKEL, title="Senior Technical Recruiter & Sourcer",
                     recipient_kind="recruiter")
    e = A.assemble(real_cfg, lead, "S", "M.", [{"text": "I built evals across 6 models", "fact_id": "F5"}])
    assert e.link_choice == "general" and e.fixed["code_line"] == CODE_GEN


def test_link_clausewise_or_nlp_context_gets_nlp_and_vc_always_portfolio(real_cfg):
    lead = lead_dict(company="Distyl", company_context=DISTYL, title="Recruiter", recipient_kind="recruiter")
    assert A.assemble(real_cfg, lead, "S", "M.", [{"text": "x", "fact_id": "F3"}]).link_choice == "nlp"
    nlp_ctx = lead | {"company_context": "We fine-tune models for document AI."}
    assert A.assemble(real_cfg, nlp_ctx, "S", "M.", [{"text": "x", "fact_id": "F2"}]).link_choice == "default"
    assert A.assemble(real_cfg, nlp_ctx, "S", "M.", [{"text": "x", "fact_id": "F5"}]).link_choice == "nlp"
    vc = lead | {"recipient_kind": "vc"}
    assert A.assemble(real_cfg, vc, "S", "M.", [{"text": "x", "fact_id": "F3"}]).link_choice == "general"


def test_writer_schema_has_no_link_choice():
    assert "link_choice" not in write.WRITER_SCHEMA["properties"]
    assert "link_choice" not in write.WRITER_SCHEMA["required"]


def live_ground(middle, claims, company, context, kind="recruiter"):
    return critic.grounding_checks(REAL_FACTS, context, middle, claims["aryan_claims"], claims["company_claims"],
                                   company=company, kind=kind)


def test_regression_draft_10_since_distyl_invents_a_reason():
    middle = ("Since Distyl delivers production AI systems, I built Inferno, an LLM inference engine with "
              "continuous batching and speculative decoding.")
    claims = {"aryan_claims": [{"text": "I built Inferno, an LLM inference engine with continuous batching and "
                                        "speculative decoding", "fact_id": "F2"}],
              "company_claims": [{"text": "Distyl delivers production AI systems",
                                  "source_quote": "It delivers production AI systems"}]}
    rules = {v.rule for v in live_ground(middle, claims, "Distyl", DISTYL)}
    assert {"invented_reason", "company_and_aryan_in_one_sentence"} <= rules
    fixed = ("Distyl delivers production AI systems in weeks or months. I built Inferno, an LLM inference engine "
             "with continuous batching and speculative decoding.")
    claims["company_claims"][0] = {"text": "Distyl delivers production AI systems in weeks or months",
                                   "source_quote": "delivers production AI systems in weeks or months"}
    assert live_ground(fixed, claims, "Distyl", DISTYL) == []


def test_regression_draft_12_and_11_snorkel_reasons():
    since = ("Since Snorkel builds specialized training data, benchmarks, and evaluation environments, I wanted to "
             "share that I built evals across 6 models with MLflow and SHAP.")
    claims = {"aryan_claims": [{"text": "I built evals across 6 models with MLflow and SHAP", "fact_id": "F5"}],
              "company_claims": [{"text": "Snorkel builds specialized training data, benchmarks, and evaluation "
                                          "environments",
                                  "source_quote": "Snorkel AI builds specialized training data, benchmarks, and "
                                                  "evaluation environments."}]}
    assert "invented_reason" in {v.rule for v in live_ground(since, claims, "Snorkel AI", SNORKEL)}
    as_company = ("I built evals across 6 models with MLflow and SHAP as Snorkel AI partners with frontier AI teams.")
    violations = live_ground(as_company, claims | {"company_claims": []}, "Snorkel AI", SNORKEL)
    assert any(v.rule == "invented_reason" and "as snorkel" in v.detail for v in violations)


def test_regression_draft_13_vc_connects_to_thesis():
    middle = ("Primary backs founders building things the world hasn't seen yet, which connects to my work building "
              "an LLM inference engine with INT8 KV-cache quantization.")
    claims = {"aryan_claims": [{"text": "building an LLM inference engine with INT8 KV-cache quantization",
                                "fact_id": "F2"}],
              "company_claims": [{"text": "Primary backs founders building things the world hasn't seen yet",
                                  "source_quote": "We back founders building things the world hasn't seen yet"}]}
    rules = [v.rule for v in live_ground(middle, claims, "Primary Venture Partners", PRIMARY, kind="vc")]
    assert "invented_reason" in rules and "company_and_aryan_in_one_sentence" in rules


def test_vc_shape_one_fact_and_a_fund_quote():
    two_facts = {"aryan_claims": [{"text": "I built Inferno", "fact_id": "F2"},
                                  {"text": "a QLoRA fine-tune", "fact_id": "F3"}], "company_claims": []}
    middle = "I built Inferno. I also did a QLoRA fine-tune."
    shape = [v.detail for v in live_ground(middle, two_facts, "Primary Venture Partners", PRIMARY, kind="vc")
             if v.rule == "vc_shape"]
    assert shape == ["cite exactly one fact about Aryan (got 2)", "quote what the fund focuses on from the context"]
    good = {"aryan_claims": [{"text": "I built Inferno, an LLM inference engine", "fact_id": "F2"}],
            "company_claims": [{"text": "Primary is a specialized and scaled seed fund",
                                "source_quote": "Primary is a specialized and scaled seed fund"}]}
    middle = "Primary is a specialized and scaled seed fund. I built Inferno, an LLM inference engine."
    assert live_ground(middle, good, "Primary Venture Partners", PRIMARY, kind="vc") == []


def test_judge_rubric_is_kind_specific():
    vc, rec = critic.judge_system("vc"), critic.judge_system("recruiter")
    assert "why a portfolio company would want to hire him" in vc and "matches the fund" not in rec
    assert "Do NOT score whether his work matches the fund's thesis" in vc
    for text in (vc, rec):
        assert "invented reason is dishonest -> honesty <= 3" in text


def test_judge_gets_the_vc_rubric(conn, cfg):
    lead = add_verified(conn, kind="vc", company="Acme")
    judge = FakeLLM(PASS)
    write.write_lead(conn, cfg, lead, FakeLLM(GOOD), judge)
    assert "portfolio company" in judge.calls[0]["system"]


def test_writer_prompt_has_shape_examples_and_vc_instructions(conn, cfg):
    system, user = write.writer_prompt(cfg, add_verified(conn, kind="vc"))
    assert "GOOD: \"Distyl delivers production AI systems" in system and "BAD:  \"Since Distyl" in system
    assert "USC MS Data Science, ML engineer, interested in <Company>" in system
    assert "VC / TALENT NETWORK" in user


@pytest.mark.parametrize("subject, rule", [
    ("AI engineering role", "generic_subject"),
    ("MS Data Science student seeking ML roles", "generic_subject"),
    ("MS Data Science student for evaluation systems", "generic_subject"),
    ("Data Science MS student exploring venture opportunities", "generic_subject"),
    ("USC MS Data Science grad, ML engineer, interested in Acme and its agents", "subject_too_long"),
    ("Hello from Los Angeles", "subject_not_specific"),
])
def test_subject_rules(cfg, subject, rule):
    from coldstart.style import lint_subject
    got = [v.rule for v in lint_subject(subject, cfg, company="Acme", title="Recruiter", context=CONTEXT)]
    assert rule in got


@pytest.mark.parametrize("subject", ["USC MS Data Science, ML engineer, interested in Acme",
                                     "ML engineer for coding agents"])
def test_subject_ok(cfg, subject):
    from coldstart.style import lint_subject
    assert lint_subject(subject, cfg, company="Acme", title="Recruiter", context=CONTEXT) == []


# ---- --redo ---------------------------------------------------------------

def test_compose_redo_supersedes_old_approved_drafts(tmp_path, monkeypatch, capsys):
    (tmp_path / "r.pdf").write_bytes(b"x")
    (tmp_path / "outreach.toml").write_text(CFG_TOML.format(resume=tmp_path / "r.pdf"))
    monkeypatch.setenv("COLDSTART_CONFIG", str(tmp_path / "outreach.toml"))
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "cli.db"))
    c = db.init_db(db.connect(str(tmp_path / "cli.db")))
    lead = add_verified(c, company="Acme", addr="a@acme.dev")
    c.execute("INSERT INTO drafts(lead_id, attempt, subject, status, created_at) VALUES (?, 1, 'old', 'approved', 'x')",
              (lead["id"],))
    c.commit()
    c.close()
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg, **kw: FakeLLM(RuntimeError("content")))
    assert cli.main(["compose", "--all-verified"]) == 0
    assert "nothing to write" in capsys.readouterr().out          # without --redo, approved leads are skipped
    cli.main(["compose", "--all-verified", "--redo"])
    c = db.connect(str(tmp_path / "cli.db"))
    statuses = [r[0] for r in c.execute("SELECT status FROM drafts ORDER BY id")]
    assert statuses[0] == "superseded" and statuses[1:] == ["rejected"] * 3


# ---- transient API errors (503 / 429) never spend a rewrite ---------------

def overloaded():
    return genai_errors().ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE",
                                                    "message": "This model is currently experiencing high demand."}})


def test_transient_writer_error_is_retried_inside_the_attempt(conn, cfg):
    lead = add_verified(conn)
    writer, sleeps = FakeLLM(overloaded(), overloaded(), GOOD), []
    r = write.write_lead(conn, cfg, lead, writer, FakeLLM(PASS), sleep=sleeps.append)
    assert r.approved and len(r.attempts) == 1 and r.attempts[0].number == 1    # no rewrite spent
    assert len(writer.calls) == 3 and sleeps == [2.0, 4.0]                       # exponential backoff


def test_persistent_transient_error_stores_error_and_moves_on(conn, cfg):
    lead = add_verified(conn)
    writer = FakeLLM(overloaded())
    r = write.write_lead(conn, cfg, lead, writer, FakeLLM(PASS), sleep=lambda s: None)   # no ComposeAborted
    assert [a.status for a in r.attempts] == ["error"] and len(writer.calls) == 4
    assert r.final.violations[0].rule == "writer_unavailable"
    assert [x["id"] for x in write.leads_to_write(conn)] == [lead["id"]]                 # retried next run


def test_judge_rate_limit_is_retried_then_stored_as_error(conn, cfg):
    lead = add_verified(conn)
    judge = FakeLLM(client_error(429, "RESOURCE_EXHAUSTED", "quota"))
    writer = FakeLLM(GOOD)
    r = write.write_lead(conn, cfg, lead, writer, judge, sleep=lambda s: None)
    assert [a.status for a in r.attempts] == ["error"] and len(writer.calls) == 1 and len(judge.calls) == 4
    d = conn.execute("SELECT status, body, judge_json FROM drafts").fetchone()
    assert d["status"] == "error" and d["body"] and "judge_unavailable" in d["judge_json"]


def test_cli_compose_continues_past_a_transient_error(tmp_path, monkeypatch, capsys):
    (tmp_path / "r.pdf").write_bytes(b"x")
    (tmp_path / "outreach.toml").write_text(CFG_TOML.format(resume=tmp_path / "r.pdf"))
    monkeypatch.setenv("COLDSTART_CONFIG", str(tmp_path / "outreach.toml"))
    monkeypatch.setenv("COLDSTART_DB", str(tmp_path / "cli.db"))
    c = db.init_db(db.connect(str(tmp_path / "cli.db")))
    add_verified(c, company="Acme", addr="a@acme.dev")
    add_verified(c, company="Beta", addr="b@beta.dev")
    c.close()
    calls = {"n": 0}

    def flaky(system, user):     # every call for lead 1 is overloaded; lead 2 gets content failures
        calls["n"] += 1
        if "COMPANY: Acme" in user:
            raise overloaded()
        raise ValueError("bad json")
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg, **kw: FakeLLM(flaky))
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert cli.main(["compose", "--all-verified"]) == 0
    out = capsys.readouterr().out
    assert "lead #1 left for the next run" in out and "0 approved, 1 rejected, 1 error" in out
    c = db.connect(str(tmp_path / "cli.db"))
    assert [tuple(r) for r in c.execute("SELECT lead_id, status FROM drafts ORDER BY id")] == \
        [(1, "error"), (2, "rejected"), (2, "rejected"), (2, "rejected")]


def test_judge_rubric_states_the_honest_shape_and_vc_expectations():
    rec, vc = critic.judge_system("recruiter"), critic.judge_system("vc")
    for text in (rec, vc):
        assert "Two separate sentences side by side are NOT an invented reason" in text
        assert 'HONEST (required shape): "Distyl delivers production AI systems' in text
    assert "Naming specific portfolio companies is NOT expected" in vc
    assert "Quoting the fund's own description of its focus is REQUIRED" in vc
    assert "portfolio companies is NOT expected" not in rec


# ---- company sentence vs verbatim quote (data/test.db drafts #24-26) -------

DRAFT_24_MIDDLE = ("Distyl delivers production AI systems in weeks or months. I built Inferno, an LLM inference "
                   "engine with INT8 KV-cache quantization.")
INFERNO_CLAIM = {"text": "I built Inferno, an LLM inference engine with INT8 KV-cache quantization", "fact_id": "F2"}


def test_regression_draft_24_with_verbatim_quote_passes():
    claims = {"aryan_claims": [INFERNO_CLAIM],
              "company_claims": [{"text": "Distyl delivers production AI systems in weeks or months",
                                  "source_quote": "It delivers production AI systems in weeks or months"}]}
    assert live_ground(DRAFT_24_MIDDLE, claims, "Distyl", DISTYL) == []


def test_regression_draft_24_rewritten_quote_still_fails_the_verbatim_check():
    claims = {"aryan_claims": [INFERNO_CLAIM],
              "company_claims": [{"text": "Distyl delivers production AI systems in weeks or months",
                                  "source_quote": "Distyl delivers production AI systems in weeks or months"}]}
    assert [v.rule for v in live_ground(DRAFT_24_MIDDLE, claims, "Distyl", DISTYL)] == \
        ["company_quote_not_in_context"]


def test_company_sentence_not_supported_by_its_quote_fails():
    middle = "Distyl builds autonomous trucks for mining sites. I built Inferno, an LLM inference engine with INT8 KV-cache quantization."
    claims = {"aryan_claims": [INFERNO_CLAIM],
              "company_claims": [{"text": "Distyl builds autonomous trucks for mining sites",
                                  "source_quote": "It delivers production AI systems in weeks or months"}]}
    assert [v.rule for v in live_ground(middle, claims, "Distyl", DISTYL)] == \
        ["company_sentence_not_supported_by_quote"]


@pytest.mark.parametrize("sentence, quote, ok", [
    ("Distyl delivers production AI systems in weeks or months", "It delivers production AI systems in weeks or months", True),
    ("Distyl delivers production AI systems within weeks", "It delivers production AI systems in weeks or months", True),   # light paraphrase
    ("Primary backs founders building things the world hasn't seen yet",
     "We back founders building things the world hasn't seen yet", True),       # 8/9 words: "backs" vs "back"
    ("Snorkel AI builds robots for warehouses", "Our partners include frontier AI teams", False),
    ("Distyl is the leading AI company for enterprises", "It delivers production AI systems in weeks or months", False),
])
def test_sentence_support_threshold(sentence, quote, ok):
    company = sentence.split()[0] if not sentence.startswith("Snorkel") else "Snorkel AI"
    assert critic.sentence_supported(sentence, quote, company) is ok


def test_writer_told_to_quote_verbatim_and_vc_to_prefer_investment_focus(conn, cfg):
    system, _ = write.writer_prompt(cfg, add_verified(conn, kind="recruiter"))
    assert "source_quote: an exact span copied VERBATIM from COMPANY CONTEXT" in system
    assert 'source_quote "It delivers production AI systems in weeks or months"' in system
    props = write.WRITER_SCHEMA["properties"]["company_claims"]["items"]["properties"]
    assert "verbatim" in props["source_quote"]["description"]
    _, user = write.writer_prompt(cfg, add_verified(conn, kind="vc", company="Fund", addr="p@fund.vc"))
    assert "prefer a context sentence about what the fund invests in or who it backs" in user

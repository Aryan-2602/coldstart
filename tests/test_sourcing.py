"""Component 7: lead sourcing. Fixture responses for HN Algolia, the three ATS feeds, Apollo and Crustdata;
a fake fetcher, FakeLLM; no network."""
import json
from datetime import date

import pytest

from coldstart import config, queue
from coldstart.sourcing import ats as A
from coldstart.sourcing import contacts as CT
from coldstart.sourcing import hn as HN
from coldstart.sourcing import run as SR
from coldstart.sourcing import score as S
from coldstart.sourcing.http import HTTPError
from coldstart.sourcing.roles import Role
from coldstart.store import db
from coldstart.writer.llm import FakeLLM

TODAY = date(2026, 12, 6)


class FakeFetcher:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _get(self, url):
        self.calls.append(url)
        for k, v in self.routes.items():
            if url == k or url.startswith(k + "?") or url.rstrip("/") == k.rstrip("/"):
                if isinstance(v, Exception):
                    raise v
                return v
        raise HTTPError(url, 404)

    def get_json(self, url, params=None, headers=None):
        return self._get(url)

    def get_text(self, url, params=None, headers=None):
        return self._get(url)

    def post_json(self, url, body, headers=None):
        self.calls.append((url, json.dumps(body, sort_keys=True)))
        v = self.routes.get(url)
        if v is None:
            raise HTTPError(url, 404)
        return v(body) if callable(v) else v


@pytest.fixture
def cfg(tmp_path):
    c = config.merge({"sourcing": {"watchlist_file": str(tmp_path / "watchlist.yaml"), "daily_new_prospects": 4},
                      "exclude": {"followup_domains": ["blocked.ai"]}})
    return c


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.init_db(c)
    return c


def always_send(email):
    return {"email": email, "verdict": "SEND", "reasons": [], "mx": None}


# ---- HN ----------------------------------------------------------------------------------------------

ACME = ("<p>Acme AI | Founding Engineer, ML Engineer | San Francisco, CA | ONSITE | "
        "<a href=\"https://acme.ai\">https://acme.ai</a></p><p>We build LLM inference serving for enterprises "
        "with vLLM and CUDA kernels.</p><p>Email jobs@acme.ai with your resume.</p>")
BARISTA = "<p>Bean Co | Barista | Portland, OR | We make coffee.</p>"
OBFUSCATED = ("<p>Zeta Labs | AI Engineer | Remote (US) | <a href=\"https://zeta.dev\">zeta.dev</a></p>"
              "<p>We build RAG agents. Reach hiring at zeta dot dev.</p>")


def hn_routes():
    return {
        "https://hn.algolia.com/api/v1/search_by_date": {"hits": [
            {"title": "Ask HN: Who wants to be hired? (December 2026)", "objectID": "1", "created_at": "2026-12-01"},
            {"title": "Ask HN: Who is hiring? (December 2026)", "objectID": "42", "created_at": "2026-12-01"}]},
        "https://hn.algolia.com/api/v1/items/42": {"id": 42, "children": [
            {"id": 101, "text": ACME, "created_at": "2026-12-01T16:00:00Z"},
            {"id": 102, "text": BARISTA, "created_at": "2026-12-01T16:01:00Z"},
            {"id": 103, "text": OBFUSCATED, "created_at": "2026-12-01T16:02:00Z"},
            {"id": 104, "text": None, "created_at": "2026-12-01T16:03:00Z"}]},
    }


def hn_llm_output():
    return {"posts": [
        {"comment_id": "101", "company": "Acme AI", "company_quote": "Acme AI", "domain": "acme.ai",
         "roles": ["Founding Engineer", "ML Engineer"], "roles_quote": "Founding Engineer, ML Engineer",
         "location": "San Francisco, CA", "remote": False, "visa_note": "", "posted_email": "jobs@acme.ai",
         "apply_url": "https://acme.ai", "blurb": "We build LLM inference serving for enterprises with vLLM and CUDA kernels."},
        {"comment_id": "103", "company": "Zeta Labs", "company_quote": "Zeta Labs", "domain": "zeta.dev",
         "roles": ["AI Engineer"], "roles_quote": "AI Engineer", "location": "Remote (US)", "remote": True,
         "visa_note": "", "posted_email": "hiring@zeta.dev",            # obfuscated in the text: must be dropped
         "apply_url": "", "blurb": "We build RAG agents."}]}


def test_hn_parser_extracts_company_roles_and_email_with_quotes_and_drops_non_matching(cfg):
    llm = FakeLLM(hn_llm_output())
    roles, stats = HN.fetch_roles(FakeFetcher(hn_routes()), llm, cfg["sourcing"]["role_keywords"], out=lambda *_: None)
    assert stats["thread"] == "Ask HN: Who is hiring? (December 2026)" and stats["comments"] == 3
    assert stats["keyword_matches"] == 2                             # the barista comment never reaches the LLM
    assert "Bean Co" not in llm.calls[0]["user"]
    acme, zeta = roles
    assert (acme.company, acme.title, acme.domain, acme.posted_email) == ("Acme AI", "Founding Engineer", "acme.ai",
                                                                          "jobs@acme.ai")
    assert acme.quotes["company"] == "Acme AI" and acme.quotes["roles"] == "Founding Engineer, ML Engineer"
    assert acme.url == "https://news.ycombinator.com/item?id=101" and "LLM inference serving" in acme.description
    assert acme.quotes["blurb"].startswith("We build LLM inference")
    assert zeta.posted_email == "" and zeta.remote is True           # "zeta dot dev" is never turned into an address


def test_hn_post_whose_company_or_roles_are_not_verbatim_is_dropped(cfg):
    out = hn_llm_output()
    out["posts"][0]["company_quote"] = "Acme Artificial Intelligence"
    roles, stats = HN.fetch_roles(FakeFetcher(hn_routes()), FakeLLM(out), cfg["sourcing"]["role_keywords"],
                                  out=lambda *_: None)
    assert [r.company for r in roles] == ["Zeta Labs"] and ("101", "not_verbatim") in stats["dropped"]


# ---- ATS feeds ----------------------------------------------------------------------------------------

GREENHOUSE = {"jobs": [{"title": "Machine Learning Engineer", "location": {"name": "New York, NY"},
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                        "content": "&lt;p&gt;Build &lt;b&gt;LLM&lt;/b&gt; evals.&lt;/p&gt;",
                        "updated_at": "2026-12-02T10:00:00-05:00", "first_published": "2026-11-30T10:00:00-05:00"}]}
LEVER = [{"text": "AI Engineer", "categories": {"location": "Remote - US"}, "hostedUrl": "https://jobs.lever.co/acme/2",
          "descriptionPlain": "Agents and RAG.", "lists": [{"text": "You have", "content": "<li>Python</li>"}],
          "createdAt": 1764979200000, "workplaceType": "remote"}]
ASHBY = {"jobs": [{"title": "Applied Scientist", "location": "San Francisco", "isRemote": False,
                   "jobUrl": "https://jobs.ashbyhq.com/acme/3", "descriptionPlain": "Inference at scale.",
                   "publishedAt": "2026-12-01T00:00:00.000Z", "isListed": True,
                   "secondaryLocations": [{"location": "Seattle"}]}]}


def test_each_ats_feed_normalizes_to_role():
    g, = A.greenhouse(GREENHOUSE, "Acme", "acme.ai")
    assert (g.title, g.location, g.url, g.posted_at, g.ats) == ("Machine Learning Engineer", "New York, NY",
                                                                 "https://boards.greenhouse.io/acme/jobs/1",
                                                                 "2026-11-30", "greenhouse")
    assert g.description == "Build LLM evals." and g.domain == "acme.ai" and g.source == "ats"
    lv, = A.lever(LEVER, "Acme")
    assert (lv.title, lv.location, lv.remote, lv.posted_at) == ("AI Engineer", "Remote - US", True, "2025-12-06")
    assert "Agents and RAG." in lv.description and "Python" in lv.description
    a, = A.ashby(ASHBY, "Acme")
    assert (a.title, a.location, a.url, a.posted_at) == ("Applied Scientist", "San Francisco, Seattle",
                                                         "https://jobs.ashbyhq.com/acme/3", "2026-12-01")


def test_ats_detection_probes_the_three_public_apis():
    f = FakeFetcher({"https://api.lever.co/v0/postings/acme": LEVER})
    assert A.detect(f, "Acme AI", "acme.ai") == ("lever", "acme")
    assert A.detect(FakeFetcher({}), "Nobody", "nobody.io") == (None, None)


# ---- filtering ---------------------------------------------------------------------------------------

def role(**kw):
    base = dict(company="Acme AI", title="ML Engineer", source="ats", location="San Francisco, CA",
                description="We build LLM inference.", posted_at="2026-12-01", domain="acme.ai")
    base.update(kw)
    return Role(**base)


def test_filters_record_their_reasons(conn, cfg):
    roles = [role(description="US citizenship required for this role."),
             role(company="B", title="Senior Staff ML Engineer"),
             role(company="C", location="London, UK"),
             role(company="D", location="Remote (anywhere)", remote=True),
             role(company="E", domain="blocked.ai"),
             role(company="Rejected Co"),
             role(company="F")]
    cfg["sourcing"]["exclude_companies"] = ["Rejected Co"]
    kept, dropped = S.filter_roles(conn, cfg, roles, TODAY)
    why = {r.company: reason for r, reason in dropped}
    assert why["Acme AI"] == "posting: mentions 'us citizen'"
    assert why["B"].startswith("seniority:") and why["C"].startswith("location:")
    assert why["E"] == "excluded: domain blocked.ai" and why["Rejected Co"] == "excluded: company Rejected Co"
    assert [r.company for r in kept] == ["D", "F"]


def test_companies_already_in_the_db_are_dropped(conn, cfg):
    conn.execute("INSERT INTO contacts(email, company) VALUES ('jo@acme.ai', 'Acme AI')")
    conn.execute("""INSERT INTO leads(company, contact_id, origin, mailbox, state, created_at, updated_at)
                    VALUES ('Acme AI', 1, 'cold', 'personal', 'new', '2026-12-01', '2026-12-01')""")
    kept, dropped = S.filter_roles(conn, cfg, [role(), role(company="Acme Inc.", domain="acme.ai")], TODAY)
    assert kept == [] and all(r.startswith("in_db: already lead #1") for _, r in dropped)


# ---- scoring -------------------------------------------------------------------------------------------

BANK = {"skills": [{"name": "Python", "level": "proficient"}, {"name": "vLLM", "level": "proficient"},
                   {"name": "Rust", "level": "familiar"}],
        "experience": [{"id": "x", "bullets": [{"id": "x1", "text": "Built **LLM** inference with CUDA and PyTorch"}]}],
        "projects": []}


def fit_llm(cats):
    def answer(system, user):
        return {"roles": [{"id": k, "category": c, "quote": q} for k, (c, q) in cats.items()]}
    return FakeLLM(answer)


def test_scoring_is_deterministic_and_explainable(cfg):
    rs = [role(company="A", description="We serve LLM inference with vLLM and CUDA. Rust is a plus.", startup=True),
          role(company="B", description="Recommendation systems for sports fans in Python.", source="ats"),
          role(company="C", description="We sell shoes.")]
    cats = {"0": ("llm inference/serving/infra", "We serve LLM inference"),
            "1": ("ai for healthcare/energy/fintech/sports/recsys", "Recommendation systems for sports fans"),
            "2": ("none", "")}
    a = S.score_roles(fit_llm(cats), rs, BANK, cfg, TODAY)
    b = S.score_roles(fit_llm(cats), rs, BANK, cfg, TODAY)
    assert [(s.role.company, s.score, s.parts) for s in a] == [(s.role.company, s.score, s.parts) for s in b]
    top = a[0]
    assert top.role.company == "A"
    p = top.parts
    assert p["fit"] == 1.0 and p["fit_category"] == "llm inference/serving/infra"
    assert set(p["matched_terms"]) >= {"cuda", "vllm", "llm"} and "rust" not in p["matched_terms"]   # familiar
    assert p["startup_bonus"] == 0.10 and p["recency_bonus"] == 0.05
    assert p["total"] == round(min(1.0, p["fit"] * p["evidence"] + 0.15), 4) == top.score
    assert next(s for s in a if s.role.company == "B").parts["fit"] == round(1 - 5 / 6, 3)
    assert next(s for s in a if s.role.company == "C").score <= 0.05 + 1e-9
    # a category without a verbatim quote counts as none
    bad = S.score_roles(fit_llm({"0": ("llm inference/serving/infra", "made-up words")}), rs[:1], BANK, cfg, TODAY)
    assert bad[0].parts["fit_category"] == "none" and bad[0].parts["fit"] == 0.0


def test_startup_share_is_respected_in_the_final_queue():
    def sc(name, score, startup):
        return S.Scored(role(company=name), score, {}, startup=startup)
    pool = [sc(f"S{i}", 0.9 - i / 100, True) for i in range(5)] + [sc(f"O{i}", 0.95 - i / 100, False) for i in range(5)]
    chosen = S.pick(pool, 4, 0.75)
    assert sum(s.startup for s in chosen) == 3 and len(chosen) == 4
    assert {s.role.company for s in chosen if not s.startup} == {"O0"}
    few = S.pick([sc("S0", 0.5, True)] + [sc(f"O{i}", 0.6, False) for i in range(5)], 4, 0.75)
    assert len(few) == 4 and sum(s.startup for s in few) == 1          # topped up from the others


# ---- contacts ------------------------------------------------------------------------------------------

def test_apollo_guessed_or_extrapolated_email_is_refused():
    f = FakeFetcher({"https://api.apollo.io/api/v1/contacts/search": {"contacts": [
        {"name": "Gail Guess", "title": "Recruiter", "email": "gail@acme.ai", "email_status": "guessed"},
        {"name": "Ext Ra", "title": "Recruiter", "email": "ext@acme.ai", "email_status": "extrapolated"},
        {"name": "Vera Fied", "title": "Technical Recruiter", "email": "vera@acme.ai", "email_status": "verified"}]}})
    ok, refused = CT.apollo_saved(f, "key", "Acme AI", "acme.ai")
    assert [c.email for c in ok] == ["vera@acme.ai"] and ok[0].email_status == "verified"
    assert refused == [("gail@acme.ai", "apollo email_status guessed"), ("ext@acme.ai", "apollo email_status extrapolated")]


def test_public_page_accepts_only_literal_on_page_addresses_and_never_constructs_one():
    f = FakeFetcher({
        "https://acme.ai": "<html><body>Write to <a href='mailto:press@othermail.com'>press</a></body></html>",
        "https://acme.ai/careers": "<p>We're hiring! Reach recruiting at acme dot ai or "
                                   "<a href='mailto:careers@acme.ai?subject=hi'>apply</a>.</p>",
        "https://acme.ai/team": "<li>Jane Doe, CTO</li><li>John Roe, Head of Talent</li>"})
    ok, refused = CT.public_page(f, "acme.ai")
    assert [(c.email, c.source) for c in ok] == [("careers@acme.ai", "https://acme.ai/careers")]
    assert refused == [("press@othermail.com", "not at acme.ai")]
    assert not any(c.email.startswith(("jane", "john", "recruiting")) for c in ok)   # names on a page != addresses
    posted, _ = CT.public_page(FakeFetcher({}), "", posted_email="founder@gmail.com",
                               posted_url="https://news.ycombinator.com/item?id=9")
    assert posted[0].email_status == "published" and posted[0].source.endswith("id=9")


def test_preference_recruiter_over_founder_over_eng_lead_over_careers(cfg):
    f = FakeFetcher({"https://api.apollo.io/api/v1/contacts/search": {"contacts": [
        {"name": "Ann", "title": "CTO & Co-founder", "email": "ann@acme.ai", "email_status": "verified"},
        {"name": "Bo", "title": "Engineering Manager", "email": "bo@acme.ai", "email_status": "verified"}]},
        "https://acme.ai/careers": "<a href='mailto:careers@acme.ai'>x</a>"})
    c, _ = CT.find_contact(f, cfg, role(), startup=True, check=always_send, env={"APOLLO_API_KEY": "k"})
    assert (c.email, c.rank, c.kind) == ("ann@acme.ai", 2, "engineer")
    c, _ = CT.find_contact(f, cfg, role(), startup=False, check=always_send, env={"APOLLO_API_KEY": "k"})
    assert c.email == "ann@acme.ai" or c.email == "bo@acme.ai"           # founder ranks with eng leads at non-startups
    f.routes["https://api.apollo.io/api/v1/contacts/search"]["contacts"].append(
        {"name": "Rae", "title": "Talent Partner", "email": "rae@acme.ai", "email_status": "verified"})
    c, _ = CT.find_contact(f, cfg, role(), startup=True, check=always_send, env={"APOLLO_API_KEY": "k"})
    assert (c.email, c.rank, c.kind) == ("rae@acme.ai", 1, "recruiter")
    rejected, notes = CT.find_contact(f, cfg, role(), startup=True, env={"APOLLO_API_KEY": "k"},
                                      check=lambda e: {"verdict": "REJECT", "reasons": ["no_mx"]})
    assert rejected is None and any("checker REJECT" in n for n in notes)


def test_crustdata_cap_stops_further_lookups_that_day(conn, cfg):
    cfg["contacts"]["crustdata_daily_credit_cap"] = 2
    cfg["contacts"]["providers"] = ["crustdata"]
    search = "https://api.crustdata.com/screener/person/search"
    f = FakeFetcher({search: {"profiles": [{"name": "Rae", "title": "Recruiter",
                                            "linkedin_profile_url": "https://linkedin.com/in/rae"}]},
                     "https://api.crustdata.com/screener/person/enrich": [
                         {"business_email": ["rae@acme.ai"], "business_email_verified": True}]})
    credits = CT.Credits(conn, "crustdata", 2, TODAY)
    c, _ = CT.find_contact(f, cfg, role(), startup=True, credits=credits, check=always_send,
                           env={"CRUSTDATA_API_KEY": "k"})
    assert c.email == "rae@acme.ai" and credits.used == 2
    n_calls = len(f.calls)
    c2, notes = CT.find_contact(f, cfg, role(company="Beta", domain="beta.ai"), startup=True, credits=credits,
                                check=always_send, env={"CRUSTDATA_API_KEY": "k"})
    assert c2 is None and len(f.calls) == n_calls and any("2/2 credits used today" in n for n in notes)
    assert CT.Credits(conn, "crustdata", 2, TODAY).used == 2                    # persisted for the day
    assert CT.Credits(conn, "crustdata", 2, date(2026, 12, 7)).used == 0        # a new day starts at 0


# ---- end to end: prospects through queue add --------------------------------------------------------------

def test_accepted_prospects_pass_through_queue_add_and_a_duplicate_is_refused(conn, cfg):
    routes = hn_routes()
    routes["https://acme.ai/careers"] = "<p><a href='mailto:careers@acme.ai'>careers@acme.ai</a></p>"
    cats = {"0": ("llm inference/serving/infra", "We build LLM inference serving"),
            "1": ("agents/rag/llm apps", "We build RAG agents.")}
    llm = FakeLLM(hn_llm_output(), lambda s, u: {"roles": [{"id": k, "category": c, "quote": q} for k, (c, q) in cats.items()]})
    llm.responses = [hn_llm_output(), lambda s, u: {"roles": [{"id": k, "category": c, "quote": q}
                                                              for k, (c, q) in cats.items()]}]
    rep = SR.run(conn, cfg, llm=llm, fetch=FakeFetcher(routes), bank=BANK, dry_run=False, today=TODAY,
                 check=always_send, env={}, out=lambda *_: None, sources=("hn",))
    assert rep["queue"] == {"queued": 1, "refused": 0}
    lead = conn.execute("SELECT l.*, c.email, c.verified_via FROM leads l JOIN contacts c ON c.id = l.contact_id").fetchone()
    assert (lead["company"], lead["email"], lead["state"], lead["verified_via"]) == ("Acme AI", "jobs@acme.ai",
                                                                                     "verified", "checker")
    assert "LLM inference serving" in lead["company_context"] and lead["recipient_kind"] == "recruiter"
    p = conn.execute("SELECT * FROM prospects WHERE status = 'queued'").fetchone()
    assert p["email_status"] == "published" and p["email_source"].endswith("item?id=101")
    assert json.loads(p["score_json"])["fit_category"] == "llm inference/serving/infra"
    z = conn.execute("SELECT * FROM prospects WHERE company = 'Zeta Labs'").fetchone()
    assert z["status"] == "rejected" and z["reject_reason"].startswith("no contact")
    # the same address again: queue add refuses it as a duplicate
    row = {"company": "Acme Two", "email": "jobs@acme.ai", "email_status": "published",
           "email_source": "https://acme.ai/careers", "recipient_kind": "recruiter"}
    reason, _ = queue.precheck(conn, cfg, row, check=always_send, today=TODAY)
    assert reason.startswith("already in the DB as jobs@acme.ai")
    assert queue.precheck(conn, cfg, {**row, "email": "x@acme2.ai", "email_source": ""}, check=always_send,
                          today=TODAY)[0].startswith("a published address needs email_source")
    report = SR.last_report(conn)
    assert report["contacts"]["found"] == 1 and report["top"][0]["company"] == "Acme AI"


def test_a_dry_run_writes_no_prospects_or_leads_and_spends_nothing(conn, cfg):
    llm = FakeLLM(hn_llm_output(), {"roles": []})
    llm.responses = [hn_llm_output(), {"roles": []}]
    SR.run(conn, cfg, llm=llm, fetch=FakeFetcher(hn_routes()), bank=BANK, dry_run=True, today=TODAY,
           check=always_send, env={"APOLLO_API_KEY": "k", "CRUSTDATA_API_KEY": "k"}, out=lambda *_: None,
           sources=("hn",))
    assert conn.execute("SELECT count(*) FROM prospects").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM leads").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM sourcing_credits").fetchone()[0] == 0
    assert SR.last_report(conn)["dry_run"] is True



def test_only_hiring_addresses_are_accepted_from_pages():
    assert CT.rank_of("", "customer-rfq@via.io", True) == (None, None)            # sales inbox on a page
    assert CT.rank_of("", "deals@leny.com", True) == (None, None)
    assert CT.rank_of("", "careers@leny.com", True) == (4, "recruiter")
    assert CT.rank_of("", "kasey@bantor.ai", True, posted=True) == (2, "engineer")  # the HN poster's own address
    assert CT.rank_of("", "hello@bantor.ai", True, posted=True) == (None, None)


# ---- watchlist: new targets only; DB companies are monitored ---------------------------------------------

def test_prune_removes_db_seeded_and_non_hiring_entries_and_keeps_hand_added_ones():
    from coldstart.sourcing import watchlist as W
    companies = [{"name": "Distyl", "domain": "distyl.ai", "source": "history"},
                 {"name": "Primary Venture Partners", "domain": "primary.vc", "source": "manual"},
                 {"name": "Curate Partners", "domain": "curatepartners.com", "source": "manual"},
                 {"name": "Talentum", "domain": "talentuminc.com", "source": "manual"},
                 {"name": "Acme AI", "domain": "acme.ai", "source": "manual", "ats": "lever", "board_token": "acme"}]
    kept, removed = W.prune(companies)
    assert [c["name"] for c in kept] == ["Acme AI"]
    assert dict(removed)["Distyl"].startswith("seeded from the DB")
    assert {n for n, why in removed if why.startswith("not a hiring")} == {"Primary Venture Partners",
                                                                         "Curate Partners", "Talentum"}


def test_watchlist_import_detects_boards_and_reports_the_rest(tmp_path, conn):
    from coldstart.sourcing import monitor as M
    from coldstart.sourcing import watchlist as W
    from coldstart.sourcing.roles import Role
    add_lead(conn, "Known AI", "jo@known.ai", "sent")
    csv_path = tmp_path / "targets.csv"
    csv_path.write_text("name,domain\nAcme AI,acme.ai\nNo Board Co,noboard.io\nSequoia Capital,sequoiacap.com\n"
                        "Known AI,known.ai\n")
    f = FakeFetcher({"https://api.lever.co/v0/postings/acme": LEVER})
    leads = M.db_leads(conn)
    companies = []
    rep = W.import_csv(companies, csv_path, f,
                       lambda n, d: M.lead_for(conn, Role(company=n, title="", source="ats", domain=d), leads) is not None)
    assert rep["added"] == [("Acme AI", "lever", "acme")]
    assert rep["no_board"] == ["No Board Co"]
    assert dict(rep["skipped"]) == {"Sequoia Capital": "not a hiring company (VC / talent network / agency)",
                                    "Known AI": "already in the DB: monitored, not a new target"}
    assert [c["name"] for c in companies] == ["Acme AI", "No Board Co"]


def add_lead(conn, company, email, state):
    cid = conn.execute("INSERT INTO contacts(email, company, verified_via) VALUES (?, ?, 'checker')",
                       (email, company)).lastrowid
    return conn.execute("""INSERT INTO leads(company, contact_id, origin, mailbox, state, created_at, updated_at)
                           VALUES (?, ?, 'cold', 'personal', ?, '2026-11-20', '2026-11-20')""",
                        (company, cid, state)).lastrowid


MON_GREENHOUSE = {"jobs": [
    {"title": "Machine Learning Engineer", "location": {"name": "San Francisco, CA"},
     "absolute_url": "https://boards.greenhouse.io/acme/jobs/7", "content": "LLM inference.", "updated_at": "2026-12-02"},
    {"title": "Senior Staff ML Engineer", "location": {"name": "San Francisco, CA"},
     "absolute_url": "https://boards.greenhouse.io/acme/jobs/8", "content": "LLM inference.", "updated_at": "2026-12-02"},
    {"title": "Office Manager", "location": {"name": "San Francisco, CA"},
     "absolute_url": "https://boards.greenhouse.io/acme/jobs/9", "content": "Snacks.", "updated_at": "2026-12-02"}]}


def test_new_roles_at_db_companies_become_notes_never_prospects(conn, cfg):
    warm = add_lead(conn, "Acme AI", "jo@acme.ai", "awaiting_reply")
    cold = add_lead(conn, "Beta Labs", "bo@beta.io", "sent")
    routes = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs": MON_GREENHOUSE,
              "https://api.lever.co/v0/postings/beta": LEVER}
    detect = {"Acme AI": ("greenhouse", "acme"), "Beta Labs": ("lever", "beta")}

    def go(dry_run=False):
        return SR.run(conn, cfg, llm=FakeLLM({"roles": []}), fetch=FakeFetcher(routes), bank=BANK, dry_run=dry_run,
                      today=TODAY, check=always_send, env={}, out=lambda *_: None, sources=("monitored",),
                      detect=lambda f, name, domain: detect.get(name, (None, None)))
    dry = go(dry_run=True)
    assert len(dry["monitored"]["new"]) == 2
    assert conn.execute("SELECT count(*) FROM events WHERE type = 'note'").fetchone()[0] == 0     # dry run: nothing
    rep = go()
    new = {n["company"]: n for n in rep["monitored"]["new"]}
    assert set(new) == {"Acme AI", "Beta Labs"} and new["Acme AI"]["next_action_today"] is True
    assert new["Beta Labs"]["next_action_today"] is False and rep["monitored"]["filtered"] == 1   # the Senior Staff role
    notes = {r["lead_id"]: json.loads(r["detail"])["note"] for r in conn.execute("SELECT * FROM events WHERE type='note'")}
    assert notes[warm] == "new role: Machine Learning Engineer https://boards.greenhouse.io/acme/jobs/7"
    assert notes[cold] == "new role: AI Engineer https://jobs.lever.co/acme/2"
    nxt = {r["id"]: r["next_action_at"] for r in conn.execute("SELECT id, next_action_at FROM leads")}
    assert nxt[warm] == TODAY.isoformat() and nxt[cold] is None
    assert conn.execute("SELECT count(*) FROM prospects").fetchone()[0] == 0
    assert rep["contacts"]["tried"] == 0                                           # never a cold prospect
    again = go()
    assert again["monitored"]["new"] == []                                         # noted once
    assert conn.execute("SELECT count(*) FROM events WHERE type = 'note'").fetchone()[0] == 2


def test_an_hn_role_at_a_db_company_is_a_note_not_a_prospect(conn, cfg):
    lid = add_lead(conn, "Acme AI", "jo@acme.ai", "your_move")
    llm = FakeLLM(hn_llm_output(), {"roles": []})
    llm.responses = [hn_llm_output(), {"roles": []}]
    rep = SR.run(conn, cfg, llm=llm, fetch=FakeFetcher(hn_routes()), bank=BANK, dry_run=False, today=TODAY,
                 check=always_send, env={}, out=lambda *_: None, sources=("hn",))
    assert [n["company"] for n in rep["monitored"]["new"]] == ["Acme AI"]
    assert conn.execute("SELECT company FROM prospects").fetchall() == [("Zeta Labs",)] or \
        [r[0] for r in conn.execute("SELECT company FROM prospects")] == ["Zeta Labs"]
    assert conn.execute("SELECT next_action_at FROM leads WHERE id = ?", (lid,)).fetchone()[0] == TODAY.isoformat()


# ---- robustness: timeouts, the ATS cache, retries, Ctrl-C -----------------------------------------------

def test_a_hanging_request_times_out_after_one_retry(monkeypatch):
    import socket
    from coldstart.sourcing import http as H
    calls = []

    def hang(req, timeout):
        calls.append(timeout)
        raise socket.timeout("_ssl.c:989: The handshake operation timed out")
    monkeypatch.setattr(H.urllib.request, "urlopen", hang)
    f = H.Fetcher(sleep=lambda s: None)
    with pytest.raises(H.NetworkError, match="timed out"):
        f.get_json("https://boards-api.greenhouse.io/v1/boards/x/jobs")
    assert calls == [8.0, 8.0]                                        # 8s timeout, one retry


def test_a_hanging_board_is_skipped_at_the_time_budget_and_reported(conn, cfg):
    import time as _time
    add_lead(conn, "Slow Co", "a@slow.co", "sent")
    add_lead(conn, "Acme AI", "jo@acme.ai", "awaiting_reply")

    class Slow(FakeFetcher):
        def get_json(self, url, params=None, headers=None):
            if "slow" in url:
                _time.sleep(1.5)                                      # a stalled TLS handshake, say
            return super().get_json(url, params, headers)
    routes = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs": MON_GREENHOUSE,
              "https://boards-api.greenhouse.io/v1/boards/slow/jobs": MON_GREENHOUSE}
    cfg["sourcing"]["step_budget_seconds"] = 0.5
    detect = {"Acme AI": ("greenhouse", "acme", "found"), "Slow Co": ("greenhouse", "slow", "found")}
    lines = []
    t0 = _time.monotonic()
    rep = SR.run(conn, cfg, llm=FakeLLM({"roles": []}), fetch=Slow(routes), bank=BANK, dry_run=True, today=TODAY,
                 check=always_send, env={}, out=lines.append, sources=("monitored",),
                 detect=lambda f, n, d, budget=None: detect[n])
    assert _time.monotonic() - t0 < 1.4                               # didn't wait for the slow board
    assert rep["sources"]["monitored"]["skipped"] == ["Slow Co"]
    assert any(l.startswith("  monitor 1/2 Acme AI") for l in lines)      # progress
    assert [n["company"] for n in rep["monitored"]["new"]] == ["Acme AI"]
    out = []
    SR.print_report(rep, out=out.append)
    assert any("monitor: skipped after the time budget: Slow Co" in l for l in out)


def test_a_cached_none_is_not_re_probed_within_7_days_and_errors_after_1(conn):
    from datetime import timedelta
    from coldstart.sourcing import boards as BD
    from coldstart.sourcing import cache as C
    probes = []

    def detect(fetch, name, domain, budget=None):
        probes.append(name)
        return None, None, "none"
    companies = [{"name": "NoBoard", "domain": "noboard.io"}]
    BD.resolve(conn, FakeFetcher({}), companies, label="t", today=TODAY, detect=detect, out=lambda *_: None)
    assert probes == ["NoBoard"] and C.lookup(conn, "noboard.io", TODAY) == (None, None, "none")
    for d in (1, 6):
        BD.resolve(conn, FakeFetcher({}), companies, label="t", today=TODAY + timedelta(days=d), detect=detect,
                   out=lambda *_: None)
    assert probes == ["NoBoard"]                                      # cached: not probed again
    BD.resolve(conn, FakeFetcher({}), companies, label="t", today=TODAY + timedelta(days=7), detect=detect,
               out=lambda *_: None)
    assert probes == ["NoBoard", "NoBoard"]                           # re-checked after 7 days
    C.store(conn, "flaky.io", None, None, "error", TODAY)
    assert C.lookup(conn, "flaky.io", TODAY) is not None and C.lookup(conn, "flaky.io", TODAY + timedelta(days=1)) is None
    C.store(conn, "found.io", "lever", "found", "found", TODAY)
    assert C.lookup(conn, "found.io", TODAY + timedelta(days=400)) == ("lever", "found", "found")
    # a dry run reads the cache but never writes it
    BD.resolve(conn, FakeFetcher({}), [{"name": "New", "domain": "new.io"}], label="t", today=TODAY, detect=detect,
               dry_run=True, out=lambda *_: None)
    assert C.lookup(conn, "new.io", TODAY) is None


def test_detection_reports_error_on_timeouts_not_none():
    from coldstart.sourcing.http import NetworkError
    f = FakeFetcher({k: NetworkError(k, TimeoutError()) for k in (
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs",)})
    assert A.detect_status(f, "Acme", "")[2] == "error"
    assert A.detect_status(FakeFetcher({}), "Acme", "")[2] == "none"


def test_503_twice_then_success_processes_the_batch(cfg):
    errors = pytest.importorskip("google.genai.errors")
    from coldstart.writer.llm import RetryingLLM

    def e503():
        return errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
    base = FakeLLM(e503(), e503(), hn_llm_output())
    base.responses = [e503(), e503(), hn_llm_output()]
    slept = []
    llm = RetryingLLM(base, retries=4, jitter=True, sleep=slept.append)
    roles, stats = HN.fetch_roles(FakeFetcher(hn_routes()), llm, cfg["sourcing"]["role_keywords"], out=lambda *_: None)
    assert [r.company for r in roles] == ["Acme AI", "Zeta Labs"] and stats["failed_batches"] == []
    assert len(base.calls) == 3 and len(slept) == 2 and 2.0 <= slept[0] <= 3.0 and 4.0 <= slept[1] <= 6.0


def test_exhausted_retries_use_the_fallback_model_once_then_report_the_batch(cfg):
    errors = pytest.importorskip("google.genai.errors")
    from coldstart.writer.llm import RetryingLLM

    def e503():
        return errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
    primary = FakeLLM(e503())
    primary.responses = [e503() for _ in range(5)]
    fallback = FakeLLM(hn_llm_output())
    llm = RetryingLLM(primary, retries=4, sleep=lambda s: None, fallback=fallback)
    roles, stats = HN.fetch_roles(FakeFetcher(hn_routes()), llm, cfg["sourcing"]["role_keywords"], out=lambda *_: None)
    assert len(primary.calls) == 5 and len(fallback.calls) == 1 and len(roles) == 2 and llm.used_fallback == 1
    dead = FakeLLM(e503())
    dead.responses = [e503() for _ in range(10)]
    lines = []
    roles, stats = HN.fetch_roles(FakeFetcher(hn_routes()), RetryingLLM(dead, retries=4, sleep=lambda s: None),
                                  cfg["sourcing"]["role_keywords"], out=lines.append)
    assert roles == [] and stats["failed_batches"][0]["batch"] == 1 and stats["failed_batches"][0]["comments"] == 2
    assert any("batch 1 (2 comments) failed" in l for l in lines)


def test_retry_failed_reruns_only_the_failed_batches(conn, cfg):
    errors = pytest.importorskip("google.genai.errors")
    from coldstart.writer.llm import RetryingLLM
    e = errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
    dead = FakeLLM(e)
    dead.responses = [e] * 5 + [{"roles": []}]
    SR.run(conn, cfg, llm=RetryingLLM(dead, retries=4, sleep=lambda s: None), fetch=FakeFetcher(hn_routes()),
           bank=BANK, dry_run=True, today=TODAY, check=always_send, env={}, out=lambda *_: None, sources=("hn",))
    ids = SR.failed_batch_ids(SR.last_report(conn))
    assert ids == ["101", "103"]
    ok = FakeLLM(hn_llm_output(), {"roles": []})
    ok.responses = [hn_llm_output(), {"roles": []}]
    rep = SR.run(conn, cfg, llm=ok, fetch=FakeFetcher(hn_routes()), bank=BANK, dry_run=True, today=TODAY,
                 check=always_send, env={}, out=lambda *_: None, retry_ids=ids)
    assert rep["sources"]["hn"]["comments"] == 2 and rep["found"] == {"hn": 2}
    assert "Bean Co" not in ok.calls[0]["user"]


def test_an_interrupted_run_saves_and_prints_a_partial_report(conn, cfg, monkeypatch, capsys):
    from coldstart import cli

    def interrupt(system, user):
        raise KeyboardInterrupt                                        # Ctrl-C while scoring
    llm = FakeLLM(hn_llm_output(), interrupt)
    llm.responses = [hn_llm_output(), interrupt]
    with pytest.raises(SR.Interrupted) as ei:
        SR.run(conn, cfg, llm=llm, fetch=FakeFetcher(hn_routes()), bank=BANK, dry_run=True, today=TODAY,
               check=always_send, env={}, out=lambda *_: None, sources=("hn",))
    rep = ei.value.report
    assert rep["interrupted"] == "score" and rep["found"] == {"hn": 2}
    assert SR.last_report(conn)["interrupted"] == "score"              # saved
    lines = []
    SR.print_report(rep, out=lines.append)
    assert any("INTERRUPTED during score" in l for l in lines)
    # the CLI prints the partial report and exits 130 without a traceback
    monkeypatch.setattr(cli, "_load_cfg", lambda: cfg)
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda c, **kw: FakeLLM({}))
    monkeypatch.setattr(SR, "run", lambda *a, **k: (_ for _ in ()).throw(SR.Interrupted(rep)))
    assert cli.main(["--db", ":memory:", "source", "run", "--dry-run"]) == 130
    out = capsys.readouterr()
    assert "interrupted (Ctrl-C)" in out.out and "Traceback" not in out.err


def test_dry_runs_save_their_report_and_source_report_last_shows_it(conn, cfg, monkeypatch, capsys, tmp_path):
    from coldstart import cli
    llm = FakeLLM(hn_llm_output(), {"roles": []})
    llm.responses = [hn_llm_output(), {"roles": []}]
    SR.run(conn, cfg, llm=llm, fetch=FakeFetcher(hn_routes()), bank=BANK, dry_run=True, today=TODAY,
           check=always_send, env={}, out=lambda *_: None, sources=("hn",))
    row = conn.execute("SELECT dry_run FROM source_runs").fetchone()
    assert row["dry_run"] == 1 and conn.execute("SELECT count(*) FROM ats_cache").fetchone()[0] == 0
    db_path = tmp_path / "s.db"
    disk = db.connect(str(db_path))
    db.init_db(disk)
    disk.execute("INSERT INTO source_runs(at, dry_run, report_json) SELECT at, dry_run, report_json FROM source_runs "
                 "WHERE 0")
    disk.execute("INSERT INTO source_runs(at, dry_run, report_json) VALUES (?, 1, ?)",
                 ("2026-12-06T10:00:00", json.dumps(SR.last_report(conn))))
    disk.commit()
    monkeypatch.setattr(cli, "_load_cfg", lambda: cfg)
    assert cli.main(["--db", str(db_path), "source", "report", "--last"]) == 0
    assert "DRY RUN" in capsys.readouterr().out


# ---- scoring fixes: evidence volume, seniority, stable ranking ------------------------------------------

def test_a_single_term_match_is_capped():
    bantor = role(company="Bantor", title="Founding Engineer", source="hn",
                  description="Part of an agentic workflow for revenue teams.", startup=True)
    cats = {"0": ("agents/rag/llm apps", "part of an agentic workflow")}
    cfg_ = config.merge({})
    s, = S.score_roles(fit_llm(cats), [bantor], BANK | {"experience": [{"id": "x", "bullets": [
        {"id": "x1", "text": "Built an agentic workflow"}]}]}, cfg_, TODAY)
    assert s.parts["n_matched"] == 1 and s.parts["volume"] == round(1 / 3, 3) and s.parts["overlap"] == 0.2
    assert s.score <= 0.6                                              # was 0.983 before the volume rule
    rich = role(company="Rich", title="ML Engineer", source="hn", startup=True,
                description="LLM inference with vLLM, CUDA kernels and PyTorch in Python.")
    r, = S.score_roles(fit_llm({"0": ("llm inference/serving/infra", "LLM inference with vLLM")}), [rich], BANK, cfg_, TODAY)
    assert r.parts["n_matched"] >= 3 and r.parts["volume"] == 1.0 and r.score > s.score
    nothing = role(company="Quiet", title="ML Engineer", source="hn", description="Make it faster.", startup=True)
    q, = S.score_roles(fit_llm({"0": ("agents/rag/llm apps", "Make it faster.")}), [nothing], BANK, cfg_, TODAY)
    assert q.parts["evidence"] == 0.25                                 # no shared terms: no evidence credit


def test_cto_and_founder_to_cto_titles_are_above_mid():
    for t in ("Founding Engineer → CTO", "Founding Engineer -> CTO", "CTO", "VP of AI", "Head of ML",
              "Director, Applied AI", "Principal Engineer", "Staff ML Engineer", "ML Lead", "Tech Lead, LLM"):
        assert S.seniority_drop(t, "mid"), t
    for t in ("Founding Engineer", "ML Engineer", "AI Engineer (Forward Deployed)", "Applied Scientist"):
        assert S.seniority_drop(t, "mid") is None, t


def test_ranking_is_stable():
    cats = {str(i): ("agents/rag/llm apps", "We build LLM agents") for i in range(4)}
    rs = [role(company=c, title="AI Engineer", source="hn", description="We build LLM agents.", startup=True)
          for c in ("Delta", "alpha", "Charlie", "Bravo")]
    a = [s.role.company for s in S.score_roles(fit_llm(cats), rs, BANK, config.merge({}), TODAY)]
    b = [s.role.company for s in S.score_roles(fit_llm(cats), list(reversed(rs)), BANK, config.merge({}), TODAY)]
    assert a == b == ["alpha", "Bravo", "Charlie", "Delta"]            # equal scores: by company name
    out = []
    SR.print_report({"at": "x", "dry_run": True, "sources": {}, "found": {}, "dropped": {}, "drop_examples": {},
                     "top": [{"company": "Acme", "title": "AI Engineer", "source": "hn", "url": "", "score": 0.5,
                              "parts": {"fit_category": "agents/rag/llm apps", "fit": 0.83, "fit_quote": "q",
                                        "overlap": 0.4, "volume": 1.0, "matched_terms": ["llm", "rag", "python"],
                                        "evidence": 0.55, "startup_basis": "x", "startup_bonus": 0.1,
                                        "recency_bonus": 0.05}}],
                     "contacts": {}, "credits": {}}, out=out.append)
    assert any("0.500 (3 terms)  Acme" in l for l in out)

"""Component 9: the eval suite in --offline mode (FakeLLMs, synthetic fixtures; no network)."""
import json
import re
from pathlib import Path

import pytest

from coldstart.evals import common as C
from coldstart.evals import critic_eval, replies_eval, resume_eval, runner, sourcing_eval, writer_eval
from coldstart.writer.llm import FakeLLM

FIX = C.FIXTURES
QUIET = dict(out=lambda *_: None)


@pytest.fixture
def cfg():
    return C.eval_config()


def test_fixtures_are_synthetic():
    """Every address is on the reserved .example TLD (or example.com); no real lead or person data."""
    for name in ("leads.yaml", "replies.yaml", "candidate.yaml", "critic_set.yaml", "resume_bank.yaml"):
        text = (FIX / name).read_text()
        for addr in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", text):
            assert addr.endswith((".example", "@example.com", "googlemail.com")), (name, addr)
    assert "evals/fixtures/sourcing_labels.csv" in Path(".gitignore").read_text()


def test_critic_set_has_40_plus_labelled_middles_covering_every_failure_type():
    items = critic_eval.items()
    labels = {it["label"] for it in items}
    assert len(items) >= 40 and labels == {"good"} | set(critic_eval.EXPECTED)
    assert all(sum(it["label"] == lab for it in items) >= 4 for lab in labels)


def test_critic_eval_offline_every_good_middle_passes_and_deterministic_failures_are_caught(cfg):
    res = critic_eval.run(cfg, critic_eval.offline_judge(), **QUIET)
    assert res["false_rejections"] == [] and res["precision"]["rate"] == 1.0
    by = res["by_type"]
    for lab in ("number_swap", "banned_phrase", "invented_reason"):
        assert by[lab]["recall"]["rate"] == 1.0, lab
    # deterministic honesty: grounding alone (offline judge always passes) meets the targets
    assert by["unquoted_company_claim"]["by_deterministic_checks"]["rate"] >= 0.9
    assert by["invented_experience"]["by_deterministic_checks"]["rate"] >= 0.75
    assert "wrong_link" not in by and res["link"]["disagreements"] == []
    assert "| hard_part |" in res["md"]


def test_critic_eval_counts_a_judge_rejection(cfg):
    strict = FakeLLM({"honesty": {"score": 2, "reason": "x"}, "specificity": {"score": 5, "reason": "x"},
                      "tone": {"score": 5, "reason": "x"}, "unsupported_statements": []})
    res = critic_eval.run(cfg, strict, **QUIET)
    assert res["recall"]["rate"] == 1.0 and len(res["false_rejections"]) == res["n_good"]
    assert res["precision"]["k"] == res["n_failures"]


def test_writer_eval_offline(cfg):
    res = writer_eval.run(cfg, lambda: writer_eval.offline_llm(), runs=2, sleep=lambda s: None, **QUIET)
    assert res["n"] == 20 and res["first_attempt_pass"]["rate"] == 1.0 and res["final_pass"]["rate"] == 1.0
    assert res["judge_score_stdev_across_runs"] == {"honesty": 0.0, "specificity": 0.0, "tone": 0.0}
    assert 50 <= res["words"]["min"] <= res["words"]["max"] <= 90


def test_resume_eval_offline_is_grounded_deterministic_and_contradiction_free():
    from coldstart.resume import bank as B
    full = resume_eval.offline_bank()
    res = resume_eval.run(C.eval_config(), full, B.eligible(full), lambda: resume_eval.offline_llm(full),
                          fit=resume_eval.offline_fit, runs=2, sleep=lambda s: None, **QUIET)
    assert res["n"] == 10 and res["grounding_pass"]["rate"] == 1.0 and res["one_page"]["rate"] == 1.0
    assert res["deterministic"]["rate"] == 1.0 and res["contradictions_on_page"] == 0


def test_resume_eval_flags_nondeterminism_and_contradictions():
    rows = [{"jd": "J1", "run": 1, "grounded": True, "approved": True, "codes": [], "gaps": [], "selection": "a",
             "pages": 1, "fill": 0.98, "bottom": 750.0, "estimate": "x", "contradictions": [("a1", "a2")]},
            {"jd": "J1", "run": 2, "grounded": True, "approved": True, "codes": [], "gaps": [], "selection": "b",
             "pages": 2, "fill": 1.02, "bottom": 770.0, "estimate": "x", "contradictions": []}]
    res = resume_eval.summarize(rows, 2)
    assert res["deterministic"]["rate"] == 0.0 and res["nondeterministic_jds"] == ["J1"]
    assert res["contradictions_on_page"] == 1 and res["one_page"]["rate"] == 0.5


def test_page_contradictions_finds_two_bullets_that_disagree():
    sel = {"bullets": {"acme": [{"bank_id": "a1", "text": "Cut latency by 40% with caching"},
                                {"bank_id": "a2", "text": "Cut latency by 25% with caching"}]}}
    assert resume_eval.page_contradictions(sel, {"projects": []}) == [("a1", "a2")]


def test_sourcing_eval_skips_without_labels_and_scores_with_them(tmp_path, cfg):
    res = sourcing_eval.run(cfg, FakeLLM({"roles": []}), {}, path=tmp_path / "missing.csv", **QUIET)
    assert res["skipped"] and "sourcing_labels.example.csv" in res["note"] and str(tmp_path) not in res["note"]
    csv = tmp_path / "labels.csv"
    csv.write_text((FIX / "sourcing_labels.example.csv").read_text())
    from coldstart.resume import bank as B
    bank = B.eligible(resume_eval.offline_bank())

    def fit(system, user):          # the good roles get the top category, the bad ones none
        ids = re.findall(r"=== (\d+) === (.+?):", user)
        good = {"Harborlight", "Fernmoss", "Quillwork"}
        quote = {"Harborlight": "batching", "Fernmoss": "ranking metrics", "Quillwork": "LoRA"}
        return {"roles": [{"id": k, "category": cfg["sourcing"]["fit_order"][0], "quote": quote[c]}
                          for k, c in ids if c in good]}
    res = sourcing_eval.run(cfg, FakeLLM(fit), bank, path=csv, **QUIET)
    assert res["n"] == 5 and res["n_good"] == 3 and res["auc"] == 1.0
    assert res["precision_at_10"] == {"rate": 0.6, "k": 3, "n": 5}


def test_auc_and_precision_helpers():
    assert C.auc([0.9, 0.8, 0.1], [1, 0, 0]) == 1.0 and C.auc([0.1, 0.9], [1, 0]) == 0.0
    assert C.auc([0.5, 0.5], [1, 0]) == 0.5 and C.auc([1.0], [1]) is None
    assert C.precision_at([0.9, 0.1, 0.5], [1, 1, 0], 2) == {"rate": 0.5, "k": 1, "n": 2}


def test_replies_eval_offline_uses_header_rules_and_a_classifier_when_given():
    res = replies_eval.run(None, **QUIET)
    assert res["by_label"]["bounce"]["rate"] == 1.0 and res["by_label"]["auto_reply"]["rate"] == 1.0
    assert res["by_label"]["interview"]["k"] == 0          # no classifier: interviews read as plain replies

    def classify(text):
        t = text.lower()
        return "interview" if re.search(r"call|interview|screen|chat", t) else (
            "rejection" if re.search(r"unfortunately|other candidates|won't|can't move|not be able", t) else "other")
    res = replies_eval.run(classify, **QUIET)
    assert res["by_label"]["interview"]["rate"] == 1.0 and res["by_label"]["rejection"]["rate"] == 1.0


def test_runner_offline_writes_dated_md_and_json_without_real_data(tmp_path):
    from datetime import date
    results, md, js = runner.run("all", runs=1, offline=True, out_dir=tmp_path, today=date(2026, 12, 9),
                                 sleep=lambda s: None, **QUIET)
    assert md == tmp_path / "2026-12-09.md" and js == tmp_path / "2026-12-09.json"
    text = md.read_text()
    for h in ("## Critic", "## Writer", "## Resume", "## Sourcing", "## Replies", "Mode: **offline"):
        assert h in text
    data = json.loads(js.read_text())
    assert set(data) == {"date", *runner.SUITES} and data["sourcing"]["skipped"] is True
    assert str(Path.home()) not in text and str(Path.home()) not in js.read_text()


def test_eval_cli_offline(tmp_path, monkeypatch, capsys):
    from coldstart import cli
    monkeypatch.setattr(C, "RESULTS", tmp_path)
    assert cli.main(["--db", str(tmp_path / "c.db"), "eval", "replies", "--offline", "--runs", "1"]) == 0
    assert "wrote" in capsys.readouterr().out and list(tmp_path.glob("*.md"))


def test_link_check_finds_a_link_that_disagrees_with_the_cited_project(cfg, monkeypatch):
    assert critic_eval.link_disagreements(cfg)["disagreements"] == []          # the real assembler: never
    from coldstart.writer import assemble as A
    monkeypatch.setattr(A, "link_choice", lambda cfg, lead, claims=(): "nlp")   # an assembler that ignores the fact
    bad = critic_eval.link_disagreements(cfg)["disagreements"]
    assert bad and all("cites default, links nlp" in b for b in bad)


def test_writer_runs_at_temperature_0_with_the_seed(monkeypatch):
    from coldstart import config
    from coldstart.writer import llm
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    w = llm.writer_from_config(config.merge({"llm": {"temperature": 0.4}}))
    assert w.temperature == 0.0 and w.seed == 7
    from coldstart.writer import write
    assert "Use at most ONE number in the middle, counting digits in names" in write.WRITER_SYSTEM


def test_runs_the_api_never_answered_are_not_measured_not_failures():
    ok = {"lead": "L01", "run": 1, "unmeasured": False, "first_pass": True, "final_pass": True, "attempts": 1,
          "status": "approved", "scores": {"honesty": 5}, "words": 60, "codes": []}
    down = {**ok, "run": 2, "unmeasured": True, "first_pass": False, "final_pass": False, "status": "error",
            "codes": ["writer_unavailable"]}
    res = writer_eval.summarize([ok, down, {**down, "run": 3}], 3)
    assert res["final_pass"] == {"rate": 1.0, "k": 1, "n": 1} and res["not_measured"] == 2
    assert "INVALID: most runs were not measured" in res["md"]
    res = replies_eval.run(lambda text: None, **QUIET)          # the classifier's API is down
    assert res["not_measured"] == 13 and res["accuracy"]["n"] == 8   # header-rule labels still measured


class QuotaError(Exception):
    """Shaped like google-genai's ClientError for a 429."""

    def __init__(self):
        super().__init__("429 RESOURCE_EXHAUSTED")
        self.code, self.status = 429, "RESOURCE_EXHAUSTED"
        self.message = "You exceeded your current quota. Quota exceeded for metric: free_tier_requests, limit: 500"


def _quota_env(cfg):
    def dead():
        return FakeLLM(QuotaError())
    return runner.Env(real_cfg=None, llm_factory=dead, judge_factory=dead)


def test_a_quota_hit_section_is_invalid_records_the_api_error_and_keeps_the_good_file(tmp_path, monkeypatch):
    from datetime import date
    from coldstart.writer import llm
    monkeypatch.setattr(llm, "is_transient", lambda e: isinstance(e, QuotaError))    # a 429 is retried
    day = date(2026, 12, 9)
    good, _, _ = runner.run(["replies"], offline=True, out_dir=tmp_path, today=day, **QUIET)
    before = (tmp_path / "2026-12-09.md").read_text()
    results, md, js = runner.run(["writer", "replies"], runs=1, env=_quota_env(None), out_dir=tmp_path, today=day,
                                 sleep=lambda s: None, **QUIET)
    assert md.name == "2026-12-09-invalid.md" and js.name == "2026-12-09-invalid.json"
    assert (tmp_path / "2026-12-09.md").read_text() == before           # the good results file is untouched
    w = results["writer"]
    assert w["invalid"].startswith("API unavailable: 429 RESOURCE_EXHAUSTED: You exceeded your current quota")
    assert "first_attempt_pass" not in w and w["llm_failed"] == w["llm_calls"] > 0
    assert "**INVALID (API unavailable: 429 RESOURCE_EXHAUSTED" in md.read_text()
    data = json.loads(js.read_text())
    row = data["writer"]["rows"][0]
    assert row["api_errors"][0]["code"] == 429 and "quota" in row["api_errors"][0]["message"]
    assert data["writer"]["api_errors"][0]["count"] == w["llm_failed"]


def test_a_few_failed_calls_keep_the_section_valid_with_the_errors_recorded():
    stats = C.CallStats()
    stats.calls, stats.errors = 10, [{"code": 503, "status": "UNAVAILABLE", "message": "overloaded"}]
    res = C.apply_validity("writer", {"md": "## Writer\n", "final_pass": {"rate": 1.0}}, stats)
    assert "invalid" not in res and res["final_pass"] and res["api_errors"] == [{"error": "503 UNAVAILABLE: overloaded",
                                                                                 "count": 1}]


def test_the_replies_classifier_reports_why_it_failed(monkeypatch):
    import io
    import urllib.error
    from coldstart.gmail import watcher
    monkeypatch.setenv("GEMINI_EVAL_API_KEY", "k")
    body = io.BytesIO(json.dumps({"error": {"message": "Quota exceeded for metric x"}}).encode())

    def boom(*a, **k):
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, body)
    monkeypatch.setattr(watcher.urllib.request, "urlopen", boom)
    errs = []
    classify = watcher.gemini_classifier(out=lambda *_: None, key_env="GEMINI_EVAL_API_KEY", on_error=errs.append)
    assert classify("Subject: hi") is None
    assert errs == [{"code": 429, "status": "Too Many Requests", "message": "Quota exceeded for metric x"}]


def test_evals_use_their_own_key_when_set(monkeypatch):
    from coldstart import config
    from coldstart.writer import llm
    cfg = config.merge({})
    monkeypatch.delenv("GEMINI_EVAL_API_KEY", raising=False)
    assert llm.eval_key_env(cfg) == "GEMINI_API_KEY"
    monkeypatch.setenv("GEMINI_EVAL_API_KEY", "eval-key")
    monkeypatch.setenv("GEMINI_API_KEY", "prod-key")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    assert llm.eval_key_env(cfg) == "GEMINI_EVAL_API_KEY"
    seen = []
    monkeypatch.setattr(llm, "GeminiLLM", lambda model, key, *a, **k: seen.append((key, k["key_env"])))
    llm.writer_from_config(cfg, key_env=llm.eval_key_env(cfg))
    llm.writer_from_config(cfg)                                        # production stays on its own key
    assert seen == [("eval-key", "GEMINI_EVAL_API_KEY"), ("prod-key", "GEMINI_API_KEY")]

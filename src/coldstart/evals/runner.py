"""`coldstart eval [critic|writer|resume|sourcing|replies|all] [--runs N] [--offline]`.

Real mode (default): the configured LLM (writer, judge, tailor, sourcing fit, reply classifier) on the
synthetic fixtures; the resume eval uses your reviewed bank and reads your template (never writes it).
--offline: FakeLLMs and the synthetic bank, no network; this is what the tests run.
Results: evals/results/<date>.md + .json (metrics only: no bank text, no real lead)."""
from datetime import date

from . import common as C
from . import critic_eval, replies_eval, resume_eval, sourcing_eval, writer_eval

SUITES = ("critic", "writer", "resume", "sourcing", "replies")


class Env:
    """What a real run needs, built lazily by the CLI (so --offline never touches it)."""

    def __init__(self, *, real_cfg=None, llm_factory=None, judge_factory=None, tailor_llm_factory=None,
                 sourcing_llm=None, classifier=None, bank=None, full_bank=None, cands=None, fit=None):
        self.real_cfg, self.llm_factory, self.judge_factory = real_cfg, llm_factory, judge_factory
        self.tailor_llm_factory, self.sourcing_llm, self.classifier = tailor_llm_factory, sourcing_llm, classifier
        self.bank, self.full_bank, self.cands, self.fit = bank, full_bank, cands, fit


def run(names, *, runs=3, offline=False, env=None, fixtures=None, out_dir=None, out=print, today=None,
        sleep=None):
    names = list(SUITES) if names in (None, "all", ["all"]) else ([names] if isinstance(names, str) else names)
    env = env or Env()
    cfg = C.eval_config(env.real_cfg, fixtures)
    mode = "offline (FakeLLM, synthetic bank: plumbing, not quality)" if offline else "real LLM"
    results = {}
    for name in names:
        out(f"== {name}")
        try:
            results[name] = _one(name, cfg, env, runs=runs, offline=offline, fixtures=fixtures, out=out,
                                 today=today, sleep=sleep)
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:300]}"
            out(f"  error: {msg}")
            results[name] = {"error": msg, "md": f"## {name.capitalize()}\n\nfailed: {msg}\n"}
        results[name]["mode"] = "offline" if offline else "real"
    header = f"Mode: **{mode}**. Runs per item: {runs}. Fixtures are synthetic (evals/fixtures)."
    md, js = C.write_results(results, day=today, out_dir=out_dir, header=header)
    return results, md, js


def _one(name, cfg, env, *, runs, offline, fixtures, out, today, sleep):
    if name == "critic":
        judge = critic_eval.offline_judge() if offline else env.judge_factory()
        res = critic_eval.run(cfg, judge, fixtures, out=out)
        res["md"] = critic_eval.markdown(res, "Judge: offline FakeLLM that always passes (rules + grounding only)."
                                         if offline else "Judge: the configured LLM (rules + grounding + judge).")
        return res
    if name == "writer":
        factory = (lambda: writer_eval.offline_llm(fixtures)) if offline else env.llm_factory
        res = writer_eval.run(cfg, factory, runs=runs, fixtures=fixtures, out=out, sleep=sleep)
        res["md"] = writer_eval.markdown(res, "Writer and judge: " + ("offline FakeLLM." if offline else
                                                                      "the configured LLM, nothing stored."))
        return res
    if name == "resume":
        if offline:
            from ..resume import bank as B
            full = resume_eval.offline_bank(fixtures)
            bank, cands, fit = B.eligible(full), None, resume_eval.offline_fit
            factory = lambda: resume_eval.offline_llm(full)       # noqa: E731
            rcfg = cfg
        else:
            full, bank, cands, fit, factory = env.full_bank, env.bank, env.cands, env.fit, env.tailor_llm_factory
            rcfg = env.real_cfg
        res = resume_eval.run(rcfg, full, bank, factory, fit=fit, runs=runs, cands=cands, fixtures=fixtures,
                              out=out, sleep=sleep)
        res["md"] = resume_eval.markdown(res, "Bank: " + ("synthetic (fixtures/resume_bank.yaml); page: offline line "
                                                          "estimate." if offline else
                                                          "your reviewed bank; page: the layout model on your "
                                                          "template (read only)."))
        return res
    if name == "sourcing":
        if offline:
            from ..writer.llm import FakeLLM
            from ..resume import bank as B
            llm, bank = FakeLLM({"roles": []}), B.eligible(resume_eval.offline_bank(fixtures))
        else:
            llm, bank = env.sourcing_llm, env.bank
        return sourcing_eval.run(env.real_cfg or cfg, llm, bank, fixtures=fixtures, out=out,
                                 today=today or date.today())
    if name == "replies":
        res = replies_eval.run(None if offline else env.classifier, fixtures, out=out)
        res["md"] = replies_eval.markdown(res, "Classifier: " + ("none (header and sender rules only)." if offline
                                                                 else "the sync's Gemini classifier."))
        return res
    raise ValueError(f"unknown eval {name!r} (use {', '.join(SUITES)} or all)")

# Coldstart

A job search harness: it finds roles, checks contacts, writes tailored outreach
against a written standard, and follows up on a schedule — with a human approval
gate before anything is sent.

> Named for the ML cold-start problem: no history, no warm intros, and you still
> have to make good recommendations.

## Components (built in this order)

| # | Component | Status |
|---|-----------|--------|
| 1 | **Verify** — free pre-send address gate (syntax, typos, disposable, bounces, already-contacted, MX when DNS is available) | ✅ v0 |
| 2 | **Store** — leads table and state machine (`new → verified → sent → followup_1 → followup_2 → replied / bounced / no_reply`) | ⏳ |
| 3 | **Inbox watcher** — Gmail bounce and reply detection, thread tracking | ⏳ |
| 4 | **Follow-up scheduler** — day 4–5 and day 10 nudges in-thread; stops on any reply | ⏳ |
| 5 | **Mail standards + writer/critic** — `style.yaml` rubric, LLM writer, LLM judge | ⏳ |
| 6 | **Resume tailor** — selection from a verified bullet bank, never generation | ⏳ |
| 7 | **Sourcer + enricher** — HN Who's Hiring, Ashby/Greenhouse/Lever, contact lookup | ⏳ |
| 8 | **Orchestration** — LangGraph graph with an approval interrupt | ⏳ |
| 9 | **Dashboard + evals** — reply rate by source, rubric pass rate, resume grounding | ⏳ |

## Quickstart

```bash
pip install -e ".[dev,dns]"
coldstart-verify careers@buildq.ai jane@gmial.com --suppress data/bounced.txt --sent data/sent.txt
pytest
```

`data/` is git-ignored: bounce lists, sent logs and leads stay on your machine.

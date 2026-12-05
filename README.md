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
| 2 | **Store** — SQLite leads/contacts/events, state machine (`new → verified → sent → followup_1 → followup_2 → replied / bounced / no_reply`, plus warm states), send gate enforced by trigger, tracker importers, `coldstart` CLI | ✅ v0 |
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

coldstart db init                  # data/coldstart.db (or $COLDSTART_DB)
coldstart import                   # recruiter tracker + thread ids + outreach tracker; safe to re-run
coldstart due                      # what needs action today (--date YYYY-MM-DD)
coldstart show "Layered Trust"     # lead, contact and event history
coldstart list --state sent
coldstart move 42 followup_1 --note "nudged in-thread"
coldstart set-next 3 2026-12-01    # hand-set when a warm lead needs you
coldstart verify-contact jane@acme.com   # checker SEND -> contact verified_via='checker'
pytest
```

The store never lets a lead enter `sent`/`followup_1`/`followup_2` unless its contact is
verified (`checker`, `inbound` or `manual`). That rule lives in `store/states.py` and in a
SQLite trigger, so raw SQL can't bypass it. Terminal states (`bounced`, `no_reply`, `closed`)
only change via `coldstart move --reopen`.

`data/` is git-ignored: bounce lists, sent logs and leads stay on your machine.

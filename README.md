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
| 3 | **Inbox watcher** — read-only Gmail sync: thread id resolution, bounce (DSN) and reply / auto-reply detection, dry run by default | ✅ v0 |
| 4 | **Follow-up scheduler** — day 4–5 and day 10 nudges in-thread; stops on any reply | ⏳ |
| 5 | **Mail standards + writer/critic** — `style.yaml` rubric, LLM writer, LLM judge | ⏳ |
| 6 | **Resume tailor** — selection from a verified bullet bank, never generation | ⏳ |
| 7 | **Sourcer + enricher** — HN Who's Hiring, Ashby/Greenhouse/Lever, contact lookup | ⏳ |
| 8 | **Orchestration** — LangGraph graph with an approval interrupt | ⏳ |
| 9 | **Dashboard + evals** — reply rate by source, rubric pass rate, resume grounding | ⏳ |

## Quickstart

```bash
pip install -e ".[dev,dns,gmail]"
coldstart-verify careers@buildq.ai jane@gmial.com --suppress data/bounced.txt --sent data/sent.txt

coldstart db init                  # data/coldstart.db (or $COLDSTART_DB)
coldstart import                   # recruiter tracker + thread ids + outreach tracker; safe to re-run
coldstart due                      # what needs action today (--date YYYY-MM-DD)
coldstart show "Layered Trust"     # lead, contact and event history
coldstart list --state sent
coldstart move 42 followup_1 --note "nudged in-thread"
coldstart set-next 3 2026-12-01    # hand-set when a warm lead needs you
coldstart verify-contact jane@acme.com   # checker SEND -> contact verified_via='checker'

coldstart auth personal            # browser sign-in (see Gmail setup below)
coldstart sync --since 2026-11-01  # dry run: prints planned changes, writes nothing
coldstart sync --apply             # write them (--mailbox M, --classify optional)
pytest
```

The store never lets a lead enter `sent`/`followup_1`/`followup_2` unless its contact is
verified (`checker`, `inbound` or `manual`). That rule lives in `store/states.py` and in a
SQLite trigger, so raw SQL can't bypass it. Terminal states (`bounced`, `no_reply`, `closed`)
only change via `coldstart move --reopen`.

## Gmail setup (component 3)

The watcher only **reads** mail (it never sends, labels or modifies anything). It requests
`gmail.send` too, so component 4 won't need a second consent.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Gmail API**.
2. **OAuth consent screen**: User type *External*, publishing status *Testing*. Under **Test users**, add
   every address you will sign in with (your Gmail, and your USC address if you want that mailbox).
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Download the JSON and save it as
   `secrets/google_client.json` (a single `secrets/client_secret_*.json` also works). `secrets/` is git-ignored.
   A mailbox can have its own client in `secrets/google_client_<mailbox>.json`. This is useful when Google
   rejects a second account with `client_user_mismatch`.
4. `coldstart auth personal` (and optionally `coldstart auth usc`). Tokens are saved to
   `secrets/token_<mailbox>.json` with mode 600.

**Testing-mode tokens expire after 7 days.** When that happens, `coldstart sync` says so and asks you to
re-run `coldstart auth <mailbox>`. USC's Workspace admin may block unverified apps; if `auth usc` fails,
everything still works with only `personal` authorized, and USC leads are skipped.

`coldstart sync` resolves each lead's Gmail thread (decimal UI ids are converted to API hex ids, other leads
are found with an `in:sent to:` search and are left unresolved unless exactly one thread matches), marks
leads bounced from mailer-daemon/postmaster notices (and adds them to `data/bounced.txt`), and records replies:
cold leads move to `replied`, warm ones to `your_move`, both due today. Out-of-office replies are recorded as
events only. Each Gmail message is recorded at most once. `--classify` asks Gemini (`GEMINI_API_KEY`,
`GEMINI_MODEL`) to tag replies as interview/rejection/question/other; if that fails, the sync carries on.

`data/` is git-ignored: bounce lists, sent logs and leads stay on your machine.

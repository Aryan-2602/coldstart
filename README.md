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
| 4 | **Follow-up sender** — one in-thread nudge 7+ days after a cold email (resume attached), fresh-thread check before every send, lint-gated template text, paced sends, daily report, launchd schedule | ✅ v0 |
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

cp config/outreach.example.toml config/outreach.toml   # then fill it in (git-ignored)
coldstart followups --dry-run      # sync, then print every follow-up it would send
coldstart followups                # one real run (what the schedule runs)
coldstart report                   # what the last run did
coldstart schedule install         # launchd: weekdays at run_hours:run_minute (uninstall to stop)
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

## Follow-ups (component 4)

`coldstart followups` runs: sync both mailboxes, mark `followup_1` leads `no_reply` once the follow-up
has waited `no_reply_after_days` with no reply, then send one follow-up to each eligible cold lead.

A lead is eligible when it is `origin = cold`, `state = sent`, has a Gmail thread and a verified contact,
its first email is at least `min_days_after_first` days old (Pacific dates), and no `[exclude]` rule
matches its email, domain or name. Right before sending, the thread is fetched again:
- someone else has posted → the watcher records it (reply, auto-reply or bounce) and the lead is skipped
- you already sent a second message → it is recorded as an external follow-up (`followup_1`), nothing is sent

The text is deterministic: a greeting, one of three rotating middles, and a fixed close, checked by
`coldstart/style/lint.py` (word count, banned characters and phrases, at most one number). Mail is a
reply in the original thread (`Re:` subject, `In-Reply-To`/`References`) with the resume attached.
Sends are spaced 60–90 s apart with one retry. Nothing is sent on weekends when `weekdays_only` is set.
Warm and agency leads are never sent automatically; when due they are listed under "Your move".

Every run's report is printed, appended to `data/logs/<date>.md`, and in `send` mode emailed to
yourself. Of the three daily runs, a quiet run only emails if no report has gone out that day.
`mode = "draft"` creates Gmail drafts instead. That needs the `gmail.compose` permission, so run
`coldstart auth <mailbox>` once more after switching. In draft mode a lead moves to `followup_1` when
its draft is created.

`data/` is git-ignored: bounce lists, sent logs and leads stay on your machine.

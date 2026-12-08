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
| 5 | **First-email writer + critic + sender** — code writes the fixed lines, an LLM writes only a cited middle, a rules → grounding → LLM-judge critic with up to 2 rewrites, Apollo intake, capped and de-duplicated sending | ✅ v0 |
| 6 | **Resume tailor** — selection and light rephrasing from a reviewed bullet bank (never generation), title/number/term/skill checks plus a meaning judge, rendered by editing a copy of the original Google Doc (identical format, fidelity-checked, 1 page), the same file attached to the first email and its follow-up | ✅ v0 |
| 7 | **Lead sourcing** — HN Who's Hiring (LLM structures, code verifies verbatim), Greenhouse/Lever/Ashby boards, seniority/visa/location/company filters, explainable fit × evidence score, one contact per company (Apollo verified → Crustdata with a daily credit cap → literal on-page addresses), fed into `queue add` | ✅ v0 |
| 8 | **Orchestration** — one LangGraph run (sync → safeguards → follow-ups → source → intake → compose → tailor → approve → send → report), checkpointed per day + RUN, an approval interrupt, shadow mode that compares with what was actually sent | ✅ v0 |
| 9 | **Dashboard + evals** — local read-only dashboard (funnel, reply rates by source / recipient / resume / follow-up, deliverability, quality, market gaps, your move; n on every rate), and an eval suite on synthetic fixtures (critic precision/recall by failure type, writer stability, resume grounding / fill / determinism, sourcing precision@10 + AUC, reply classification) | ✅ v0 |

## Quickstart

```bash
pip install -e ".[dev,dns,gmail,llm,resume,graph,dashboard]"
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
coldstart sync --apply             # write them (--mailbox M); every reply is classified

cp config/outreach.example.toml config/outreach.toml   # then fill it in (git-ignored)
coldstart followups --dry-run      # sync, then print every follow-up it would send
coldstart followups                # one real run (what the schedule runs)
coldstart report                   # what the last run did
coldstart queue add --csv leads.csv           # Apollo export -> verified cold leads (or refusals)
coldstart compose --all-verified               # write + critique first emails into the outbox (--redo to rewrite)
coldstart outbox --status approved             # list drafts; `outbox show <id>` for every check
coldstart send-new --dry-run                   # print what would go out
coldstart run                                  # one RUN through the graph (RUN 1/2/3 from the Pacific hour)
coldstart run --shadow --run-number 1          # everything except Gmail writes, + a comparison with today's sent mail
coldstart approve                              # [run] approval = review: list the paused RUN's drafts
coldstart approve --all                        # ... approve them (or `approve <id> ...`, `reject <id> ...`)
coldstart resume extract           # resume PDF -> resume/bank.yaml (review it, then set reviewed: true)
coldstart resume markup            # add the PDF's **bold** and [links](url) to bank bullets (keeps your edits)
coldstart resume check             # validate the bank
coldstart auth personal --scopes resume   # adds Google Docs + Drive to the Gmail token (re-consent once)
coldstart resume render-base       # copy the resume doc unchanged, export, prove the format is identical
coldstart resume suggest --github you --site https://you.dev   # proposals -> resume/bank.suggestions.yaml
coldstart resume tailor 42 --jd jd.txt   # -> resume/out/<company>_<date>.pdf
coldstart resume show 42           # diff vs. the base resume, titles, gaps
coldstart schedule install         # launchd: weekdays at run_hours:run_minute (uninstall to stop)
coldstart watchlist add "Acme AI" --domain acme.ai   # a NEW target company; auto-detects Greenhouse / Lever / Ashby
coldstart watchlist import --csv targets.csv         # name, domain; reports which have no detectable board
coldstart watchlist prune          # drop DB-seeded entries and VCs / talent networks (keeps hand-added ones)
coldstart watchlist detect         # fill the ATS cache (companies in the DB + watchlist entries without a board)
coldstart source run --dry-run     # HN + boards -> filter -> score -> contacts; no paid lookups, nothing written
coldstart source run               # ... and `queue add` the accepted prospects as verified leads
coldstart source report --last     # the latest run (dry or real): sources, drops, top 20 with scores, credits
coldstart source run --retry-failed   # re-run only the HN batches the last run lost to the API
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
leads bounced from mailer-daemon/postmaster notices (and adds them to `data/bounced.txt`), and records replies.
Out-of-office replies are recorded as events only. Each Gmail message is recorded at most once.

Every human reply is classified: Gemini (`GEMINI_API_KEY`, `GEMINI_MODEL`) says interview / rejection /
question / other, and when it can't answer (no key, API down, quota) keyword rules decide (“not to move
forward”, “decided to pursue other candidates”, “position has been filled” → rejection; “schedule”,
“availability”, “interview” → interview). A cold lead moves to `replied`, then: rejection → `closed`
(nothing due), interview → `interviewing` (due today), anything else → `your_move` (due today).

If the newest message in a thread is your own reply, it isn't your move: the reply is recorded as a `sent`
event (`{"source": "manual_reply"}`, not counted as a first email or toward the daily cap), `next_action_at`
is cleared, and a lead waiting on you (`replied`, `your_move`, `stalled`, `rescheduling`) goes to
`awaiting_reply` (an `interviewing` lead keeps its state). Each sync also re-checks `replied` / `your_move`
leads whose latest reply was never classified (older syncs only did with `--classify`, now a no-op), so
existing leads are corrected.

## How a first email is written and checked (component 5)

The rule: **code writes every line that can be fixed; the model writes only what has to be specific,
and has to show its sources.**

```
Hi Jo,                                          <- code: first name, or "Hi Acme team," for careers@/jobs@/...

I'm finishing my MS in Data Science at USC.     <- code: opener
  + 1-3 sentences tying a fact to the company   <- LLM: the "middle", the only free text

Code's here if useful: github.com/...           <- code: link picked from the cited project, kind and tags

Would you be open to a quick 15-minute chat?... <- code: ask for engineer/recruiter, VC, or non-tech recruiter

Resume attached. Thanks, Aryan                  <- code: closing
```

1. **Intake.** `coldstart queue add` accepts an Apollo export only where Apollo marked the address `verified`,
   the component 1 checker says SEND, no exclusion rule matches, the person isn't already in the DB
   (dot-insensitive), and nobody at the company was emailed in the last 14 days.
2. **Write.** The model gets the company's own text (`company_context`), the recipient's title, and Aryan's
   facts numbered F1..Fn. It returns JSON: a subject, the middle, and **citations** for every claim:
   `{text, fact_id}` for each statement about Aryan, `{text, source_quote}` for each statement about the company.
   The middle has a fixed shape: one sentence about the company, then a separate sentence about Aryan. The
   model never picks the link: code does, and a cited project always gets its own repo (Clausewise → NLP
   repo, Inferno → inference repo); with no cited project, NLP/legal/document-AI context → NLP repo, else
   portfolio; a VC or non-technical recruiter → portfolio. The writer and its judge run at temperature 0
   with a fixed seed, and the prompt spells out the number rule with an example ("at most one number,
   counting digits in names").
3. **Critique.** Three layers, all violations collected:
   - *Rules* (`style/lint.py`): body 50–90 words, middle ≤ 40, no em dash or "!", no banned phrases, at most one
     number in the text the model wrote (the fixed lines' "15-minute" and "Jan 10" are exempt); a subject of
     at most 9 words that names the company or a role, never "AI engineering role".
   - *Grounding* (deterministic, no model): cited facts exist; each claim really appears in the middle; every
     number in the middle appears in a cited fact (cite "2x memory" from F2, and "3x" fails); every company quote
     is verbatim in `company_context`; no uncited first-person or experiential line; **a sentence that names the
     company or says you / your / they / their must carry a company quote** (*"Brambleby recently raised a
     large round"* with no quote fails); **a first-person sentence (I / my / me) must restate a fact it
     cites**: at least 60% of its content words (stopwords and generic verbs aside) must be in that fact
     (*"I built Inferno and ran it for three hospitals"* citing the Inferno fact fails). A sentence like *"The hard
     part was always getting the agent to show its evidence."* sounds human and is exactly what gets rejected:
     it claims an experience that isn't in the facts. So is an **invented reason**: *"Since Distyl delivers
     production AI systems, I built Inferno"* joins two true facts with a false "since". Aryan didn't build
     Inferno because of Distyl, so a company fact and an Aryan fact may not share a sentence or be linked by
     "since / because / so / aligns with / as <Company>".
   - *Judge* (a second, separate model call): honesty, specificity, tone scored 1–5 with reasons, plus a list of
     unsupported statements. It passes only at honesty 5, specificity ≥ 4, tone ≥ 4 and nothing flagged. If the
     judge call fails, the email fails. The rubric depends on the recipient: for a VC or talent network,
     specificity means "is it clear why a portfolio company would want him", not "does he match the fund".
4. **Rewrite.** Only content failures (rules, grounding, judge scores) are rewritten. An API error that a
   rewrite can't fix (model not found, bad or unauthorized key, invalid request) stops the whole compose
   run at once, is stored as an `error` draft rather than `rejected`, and names the variable to fix
   (`GEMINI_MODEL` or `GEMINI_API_KEY`). Temporary failures (503, 429, network) are retried with backoff
   inside the same attempt; if they persist, that lead's draft is stored as `error` and the run moves on.
   The violations go back to the writer verbatim, up to two rewrites. Every attempt is stored in the
   outbox (`coldstart outbox show <id>` shows each check). A draft that still fails is `rejected` and is never sent.
5. **Send.** `send-new` re-checks before each email: deliverability (≥ 2 bounces in 3 days caps the day at 10),
   daily and per-run caps, Gmail sent mail and the DB for duplicates (dot-insensitive), company cooldown, and the
   DB's verified-contact gate. The email goes out as a new thread with the resume, 60–90 s apart; the lead becomes
   `sent` with a follow-up due in 7 days, so component 4 picks it up without any hand-off.

## How a resume is tailored (component 6)

The rule: **the resume is selected from a reviewed bullet bank and lightly rephrased, never written.**
Every line on a tailored resume traces to a bank entry; a JD keyword Aryan doesn't have is reported as a
gap and never added.

1. **Extract, once.** `coldstart resume extract` reads the PDF's text and link targets; an LLM only sorts
   that text into fields. Code assigns ids, derives each bullet's numbers, sets `approved_titles` to the
   official title, every skill to `proficient`, and `reviewed: false`. Then it diffs the bank against the
   PDF: every bullet must appear in the PDF text (fuzzy ≥ 0.9), every name, title, date and skill exactly,
   every link must be one of the PDF's own links. One miss and nothing is written. It never overwrites an
   existing bank without `--force`.
2. **Review.** Add honest alternative titles to `approved_titles`, set skill levels
   (`expert | proficient | familiar`; familiar skills are never listed), then `reviewed: true`.
   `resume tailor` refuses to run until then. `coldstart resume check` then finds the skills your bullets
   name (an LLM lists them; code keeps a name only if it is verbatim in every bullet it cites) and writes
   `resume/skills_evidence.yaml`: each skill, its category, its bullet ids, and whether it is a new
   candidate, already in the bank, or excluded because the bank has it at `familiar`. It is rebuilt when
   bank.yaml changes (or with `--force`); edit or prune it freely — every entry is re-verified on load.
3. **Suggest (optional).** `coldstart resume suggest` reads public GitHub READMEs (unauthenticated REST API),
   the personal site, and optionally LinkedIn's data export (`--linkedin-export DIR`: Positions.csv,
   Projects.csv, Skills.csv; LinkedIn is never scraped). Each proposal must carry a source URL and a quote
   that is verbatim in that source (and contains every number in the bullet). They go to
   `resume/bank.suggestions.yaml`; nothing enters the bank until Aryan copies it over.
4. **Tailor.** From the job description (`--jd FILE`) and/or the lead's `company_context`, the LLM returns
   only a selection: a title per role, bank bullet ids with (possibly rephrased) text, 2–3 projects, the
   skills section, JD keywords. The critic collects every violation:
   - each title is in that role's `approved_titles` (exact match)
   - each bullet id exists and belongs to that role or project; a rephrase keeps every number (23% stays
     23%), adds no number, adds no proper noun / tool / tech name the original lacks ("Kubernetes",
     even lower-case), and is at most 1.15× the original's length
   - 2–3 projects, at most `max_bullets_per_role` bullets per role or project
   - **layout is code's, not the LLM's.** The LLM picks which bullets and which skills (and their order);
     code gives every role it skipped its best-scored bullet, and builds the skills section: each skill
     goes on a line whose label takes its type (Languages, Machine Learning, Generative AI, a cloud/infra
     label, ...), at most 3 lines (the ones with the most job-matching skills win; skills of a dropped
     line move to a kept line that takes them), a cloud/infra line for deployment-focused jobs, and each
     line trimmed so it fits on one line. None of these are failures the LLM is asked to fix.
   - **skills** may be added, removed, reordered or renamed, from evidence only. A candidate is a
     bank skill that isn't `familiar`, or a skill in `skills_evidence.yaml` (Pinecone named in the EduMate
     bullet can be added; Kubernetes only in the JD cannot, and is a gap; a `familiar` skill never appears,
     even if a bullet names it). A rename only fixes spelling, casing or the standard name of the same
     skill (VLLM → vLLM, "LLM Fine-Tuning" → "Fine-tuning (QLoRA, PEFT)" when QLoRA is evidenced): it must
     share a word with the original or be its acronym, any tool it adds must itself be a candidate, and the
     judge must score it 5 ("Reinforcement Learning" → "Robotics" fails). Code puts the skills the job
     names first in each line
   - a separate judge call: meaning preserved 5/5 for every rephrased bullet and every skill rename,
     relevance to the job ≥ 3
   - gaps are computed by code (keywords that appear in the job text but nowhere in the bank) and reported
   Failures go back for up to two rewrites, with the same API-error handling as the email writer.
5. **Render: through the original Google Doc** (`renderer = "gdocs"`, the default), so the format is
   *identical* to the resume Aryan already sends. `resume/out/<company>_<date>.pdf` comes from:
   - `drive.files.copy(template_doc_id)` → "Resume – <Company> – <date>" in the "Coldstart resumes" folder.
     The template itself is never written: every write goes through a guard that refuses its id.
   - `documents.get` on the copy, mapped to the bank: roles and projects by their header line, bullets by
     their text, skills lines by their "<Category>:" label. A doc that doesn't match the bank is refused.
   - one `documents.batchUpdate`, edits processed from the end of the document backwards so indexes stay
     valid. A rephrased bullet's new text inherits the paragraph's own character style; only bold and links
     are set (from the bank's `**bold**` / `[text](url)` markup, recovered from the PDF by
     `resume markup`). Dropped bullets and projects are deleted as whole paragraphs; a project moved up
     gets its header's text runs copied with their styles; extra bullet paragraphs are made only by
     splitting an existing bullet. The title swap replaces just the title text; skills replace just the
     list after the bold label. No font, size or paragraph style is ever made up.
   - `drive.files.export` as PDF. Each skills line must still fit on ONE line: if one wraps, its least
     relevant (last) skill is dropped and the doc redone in a fresh copy, before any bullet is touched.
     Then exactly one page, else drop the lowest-ranked bullet and redo in a fresh copy (up to 5 times). Then an ATS text check, and a **fidelity check** against the original PDF
     (pdfplumber): page size, left/top/right content edges, fonts and sizes, and median line pitch must match
     within 0.5pt, with no character in a font the original doesn't use. Any difference → the version is
     stored as rejected and never attached.
   - `coldstart resume render-base` copies the template with no changes, exports it and runs the strict
     check (all four edges, the exact set of fonts). It proves the pipeline is lossless, and tailoring is
     refused until it has passed for the current template and original PDF.
   `renderer = "typst"` keeps the local Typst template (no Google access); its output is an approximate
   format and is labelled so. Each tailor run is stored in `resume_versions` (path, sha256, bank sha256,
   Google Doc id, selection, critic, gaps). `coldstart resume show <lead>` prints the titles, the bullet
   diff, the skills diff (added with the bullets that evidence them, removed, renamed) and the gaps.
   **v2: one full page.** With the gdocs renderer the LLM also scores every bullet, role, project
   and achievement (0–1) for the job, and the page is *optimized* instead of taken from that pick:
   - `layout.py` measures every line with the real Times New Roman metrics and wraps like Docs; it is
     calibrated on the base export (all 59 lines predicted exactly, bottom within 0.7pt). Capacity is the
     original's last bottom (755.2pt) + 3pt; the page must be ≥ 97% full.
   - skills: the 1–3 line scheme that frees the most lines without dropping a JD-matching skill
     (merges such as "ML & GenAI" only under labels from your resumes or `skill_labels`/`skill_merges`).
   - `optimize.py`: a group knapsack over predicted line counts (relevance × lines; role blocks, project blocks,
     achievements; every template role keeps ≥ 1 bullet; ≤ `max_bullets_per_role`; template order, added
     roles placed by date). Value = score + recency + quantified result + JD-keyword coverage − 0.2 for a
     widow (last line < 20%), unless a light rewrite that passes the critic and the judge removes it.
   - render, export, measure: overflow → re-plan one line shorter; underfill → one longer (≤ 5 times,
     a fresh copy each). New bullets are split from a bullet of the same block; a new role/project block
     is inserted before an existing header (inheriting its tab stops) with the template's title and
     bullet paragraph styles copied; every run is styled from template runs; stray fonts are cleaned.
   - `resume show` adds lines used / capacity, the scheme, units added/dropped with scores, and widows.
   **Bank v2**: `coldstart resume merge` folds your other resumes (resume/*.pdf) into the bank with
   provenance; same-role bullets become alternatives, duplicates collapse, new roles/projects/skills
   arrive unreviewed, and the same achievement with different numbers goes to `resume/conflicts.yaml`
   (neither version is used until you set `chosen:`). `coldstart resume review` lists what's waiting
   (`--approve ID ...`); unreviewed items are simply left out of tailoring.
6. **Attach.** With `[resume] tailor = true`, `send-new` attaches the lead's latest passing tailored resume
   (if the file is still there with its recorded sha256), else `sender.resume_path`, and records the file in
   the `sent` event. The follow-up attaches that same file; if it has gone missing the follow-up is skipped
   rather than sent with a different resume. `tailor` defaults to false.

Google Docs access: enable the **Google Docs API** and **Google Drive API** in the same Cloud project,
then `coldstart auth <mailbox> --scopes resume` (the mailbox that owns the resume doc). This adds
`documents` and `drive` to the existing Gmail token; running `coldstart auth` later keeps them.

## How leads are sourced (component 7)

`coldstart source run` finds open roles and one contact per company and hands them to `queue add`
(component 5), which still enforces every intake rule: verified/published address, no duplicate,
company cooldown, exclusions and the component 1 checker. It never sends anything.

1. **Roles.** The latest "Ask HN: Who is hiring?" (HN Algolia API): comments that mention a
   `role_keywords` entry go to the LLM (temperature 0), which only *structures* them; code keeps a field
   only if its quote is verbatim in the comment, and an email only if that exact address is written in
   it (an obfuscated "jobs at acme dot com" is never turned into one). Plus every company in
   `config/watchlist.yaml` with a public Greenhouse / Lever / Ashby board (`watchlist add` probes the
   three APIs; `watchlist import --csv` adds many). The watchlist is for NEW target companies only.
   Companies already in the DB are **monitored** instead: their boards are polled too (detection cached),
   and a new matching role there never becomes a cold prospect: it becomes a note on the existing lead
   ("new role: <title> <url>"), and a warm lead (awaiting_reply / stalled / your_move) gets
   next_action_at = today. `source report` lists them under "New roles at companies you're talking to".
2. **Filters**, each recorded with its reason: titles above `seniority_max`, postings that mention an
   `exclude_if_posting_mentions` phrase (the phrase is recorded), non-US locations unless remote for the
   US/anywhere, excluded companies/domains, the 14-day company cooldown, and companies already in the DB.
3. **Score** = fit × evidence + startup + recency, stored per role: the LLM's `fit_order` category
   (with a verbatim quote; the first category = 1.0, stepping down), × 0.25 + 0.75 × overlap × volume
   (overlap = the posting's tech terms your approved bullets and skills also name / max(its terms, 5);
   volume = min(1, matched / 3), so one shared term can't make a perfect match), + 0.10 for a startup,
   + 0.05 if posted in the last 14 days. Titles above `seniority_max` include Head of / Director / VP /
   CTO ("Founding Engineer → CTO").
4. **Contacts** for the best role per company, `startup_share` of `daily_new_prospects` from startups:
   Apollo saved contacts (verified only), Crustdata people search + enrichment (verified only, stops at
   `crustdata_daily_credit_cap` credits a day), then the company's own careers/team/contact pages
   (addresses literally on the page at its domain, or posted in the HN comment; the URL is recorded).
   Preference: recruiter/talent > founder/CTO at a startup > engineering lead > careers@. Then the
   component 1 checker.
5. **Robustness.** Every request has an 8s connect/read timeout and one retry. Board detection is cached
   in `ats_cache` (a 'none' is re-checked after 7 days, an 'error' after 1; `watchlist detect` fills it,
   since a dry run never writes it). Detection and polling run on 8 workers with a per-step time budget
   (`step_budget_seconds`, 90): what's left is skipped and reported, with progress lines as it goes.
   LLM calls retry 429/5xx with exponential backoff and jitter (5 tries), then try
   `GEMINI_FALLBACK_MODEL` once; a batch that still fails is reported by number, and `--retry-failed`
   re-runs just those. Ctrl-C prints the partial report and exits 130.
6. **Output**: `prospects` rows (score breakdown, contact, email source, the posting text as
   `company_context` for component 5's grounding), and the accepted ones go through `queue add`. A dry
   run makes no paid lookups and writes no prospects or leads, only the run report.

## How a RUN is orchestrated (component 8)

`coldstart run` (and the launchd job at 6:05, 7:05 and 8:05 PT on weekdays) runs one LangGraph
`StateGraph`, checkpointed with `SqliteSaver` in `data/graph.db`. Every node calls the existing
component code:

| node | what it does |
|---|---|
| sync | inbox watcher on every authorized mailbox (Gmail read, DB updated) first, so nothing below acts on stale state |
| safeguards | bounce safeguard + daily / per-run caps (send-new's rules) |
| followups | component 4 for due cold leads, with the fresh-thread check |
| source | component 7 on the `[run] source_runs` (default RUN 1 only); accepted prospects wait as `new` |
| intake | `queue add` for those prospects (verification, duplicates, cooldowns, exclusions) |
| compose | component 5 writer + critic for verified leads, up to the remaining cap |
| tailor | component 6 for approved drafts when `[resume] tailor = true`; a failure keeps the base resume (noted) |
| approve | `[run] approval = "auto"` passes approved drafts; `"review"` pauses (LangGraph `interrupt()`) until `coldstart approve` / `reject` resumes it |
| send | send-new for the approved drafts (pacing, retries, attachments) within the caps |
| report | follow-ups, new emails, replies/bounces, your move (incl. new roles at monitored companies), intake refusals, credits, errors → `data/logs`, emailed to yourself |

```mermaid
flowchart TD
    START((start)) --> sync
    sync["sync<br/>(Gmail read, DB updated)"] --> safeguards
    safeguards["safeguards<br/>(bounce safeguard, caps)"] --> followups
    followups["followups<br/>(skipped when sync failed)"] --> source
    source["source<br/>(only on [run] source_runs)"] --> intake
    intake -->|"blocked, cap 0 or<br/>no verified leads"| report
    intake -->|"room and verified leads"| compose
    compose --> tailor
    tailor["tailor<br/>(failure: base resume + reason)"] --> approve
    approve -->|"approval = auto"| send
    approve -.->|"approval = review:<br/>interrupt()"| wait[["paused: coldstart approve / reject"]]
    wait -.->|"Command(resume=decision)"| send
    send["send<br/>(shadow: plans only)"] --> report
    report["report<br/>(shadow: Scheduled task vs Coldstart today)"] --> END((end))
```

A cap of 0, a failed sync (sending is blocked) or no verified leads skips compose → send. A node that
fails records the error and the run goes on where that's safe. The thread id is `<date>-run<N>`: re-running
the same RUN that day redoes nothing (a crashed run resumes from its last checkpoint; a paused one waits).

**Shadow** (`--shadow`, and `[run] shadow = true`, the default until you flip it): everything except
Gmail writes (no send, no draft, the report isn't emailed). The report opens with **Scheduled task vs
Coldstart today**: the Gmail sent folder since midnight PT, minus Coldstart's own sends (every message
Coldstart sends carries an `X-Coldstart: first_email | followup | report` header), mail to yourself and
automated addresses, matched to what Coldstart would have sent (this run's plan plus its queue): same
person, same company / different person (and who Coldstart chose), task sends Coldstart would have
**refused** (with the reason: already emailed, cooldown, excluded, checker), task-only, Coldstart-only, and
the task's in-thread replies / follow-ups listed separately. A tailor failure is reported with its reason
(the critic violation, fidelity problem or page overflow), not just "rejected".

## Dashboard (component 9)

`coldstart dashboard [--port 8765]` serves one page on `http://127.0.0.1:8765` (FastAPI, Chart.js). It
binds to localhost only, refuses non-local clients, and opens the DB read-only for every request.

| panel | what it shows |
|---|---|
| Funnel | sourced → verified → drafted → approved → sent → replied → interviewing, with conversion % (stages are cumulative) |
| Reply rate | overall, and by source (hn / ats / apollo / crustdata / manual), recipient (named person / generic inbox / vc), tailored vs base resume, first email vs follow-up; median days to the first reply |
| Deliverability | bounce rate by source; days the bounce safeguard cut the cap, per week (`safeguard_trips`, schema v12) |
| Quality | critic pass rate on the first attempt, top 10 rejection reasons, rewrites per approved draft, tailored-resume fill, fidelity failures, tailor failures by stage |
| Market signal | the resume `gaps` (skills jobs ask for that the bank lacks), counted once per tailored job |
| Your move | leads waiting on you, with their age in days, oldest first |

Every rate shows its n; rates with n < 10 are greyed out and marked “n<10”.

## Evals (component 9)

```bash
coldstart eval all --runs 3          # the configured LLM on the synthetic fixtures
coldstart eval critic                # or writer | resume | sourcing | replies
coldstart eval all --offline         # FakeLLMs, no network (what the tests run)
```

**Key:** `coldstart eval` uses `GEMINI_EVAL_API_KEY` when it is set (put it in `.env`), else
`GEMINI_API_KEY`. Give evals their own key (a second Google AI Studio project) so a full run (~400
requests at `--runs 3`) can't use up the free-tier quota (500 requests/day per model) that the scheduled
RUNs need; the command prints which key it used.

**API failures:** every LLM call is counted, and each failed one is recorded in the JSON with its status
code and message (per row in `api_errors`, plus a per-section summary). Runs the API never answered are left out of
the rates. If more than half of a section's calls fail, that section is reported as `INVALID (API
unavailable: <reason>)` with no rates, the run is saved as `evals/results/<date>-invalid.md` + `.json`,
the day's good results file is left alone, and the command exits 1.

Results go to `evals/results/<date>.md` + `.json` (metrics only). Fixtures in `evals/fixtures/` are
synthetic: an invented candidate (`candidate.yaml`), 10 invented leads on `.example` domains, 42 labelled
middles, 5 job descriptions, 21 inbound messages. The only real-data inputs stay on your machine: the
resume eval reads your reviewed bank and your template (read-only, `render_optimized(predict_only=True)`:
no copy, edit or export), and the sourcing eval reads `evals/fixtures/sourcing_labels.csv` (git-ignored;
~30 real roles you label good/bad by hand, role text only; see `sourcing_labels.example.csv`).

| suite | measures |
|---|---|
| critic | precision / recall of rejections on 14 good + 28 injected failures (invented experience, the “hard part” line, invented-reason “since”, number swaps, unquoted company claims, banned phrases), by type and by which layer caught them; plus an exhaustive check that no lead × fact assembly links a project other than the cited one |
| writer | 10 leads × N runs: first-attempt and final pass rate, judge score stdev across runs, word counts |
| resume | 5 JDs × N runs: grounding pass rate, approval, 1-page rate, fill (bottom vs 755.2pt), identical selection across runs, contradictions on a page |
| sourcing | precision@10 and AUC of the score against your labels (skipped with a note without the file) |
| replies | accuracy of reply / auto_reply / bounce / interview / rejection |

<!-- EVAL-HEADLINE -->
Latest valid run (2026-12-07, real LLM, 3 runs; full report in `evals/results/2026-12-07.md`). **These
numbers predate commit 636d737** (resume layout moved to code, deterministic honesty checks, writer at
temperature 0, link from the cited fact): the re-run that measures those changes hit the Gemini free-tier
quota and is pending. Offline, grounding alone now catches 6/6 invented experiences and 6/6 unquoted
company claims with no good middle rejected.

| suite | headline |
|---|---|
| critic | recall 100% (28/28), precision 93% (28/30); rules + grounding alone catch 18/28, the judge the rest (all 4 wrong links) |
| writer | first-attempt pass 80% (24/30), final 90% (27/30); honesty 5.0 in every run |
| resume | grounding 60% (9/15), 1 page 100% (9/9), fill 100%, identical selection 5/5 JDs, 0 contradictions |
| sourcing | skipped (no `sourcing_labels.csv` yet) |
| replies | 100% (21/21) |

Reproduce: `coldstart eval all --runs 3` (needs `GEMINI_EVAL_API_KEY` or `GEMINI_API_KEY`; the resume page
fill needs a passing `resume render-base`).
<!-- /EVAL-HEADLINE -->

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

Settings such as `GEMINI_API_KEY` and `GEMINI_MODEL` can live in a git-ignored `.env` in the repo root;
the CLI loads it at startup, and variables already set in your shell take precedence.

`data/` and `resume/` are git-ignored: bounce lists, sent logs, leads, the bullet bank and tailored PDFs
stay on your machine.

# Club Sports Budget

A budget tracker for a club sports team, with an AI agent (coming in milestones 3-5) that categorizes
transactions, flags anomalies, answers questions and proposes next year's budget. The agent proposes;
three humans (president, financial officer, advisor) approve. Every number traces to a ledger row.

**Status: milestone 3 of 6 built, first live eval run 2026-12-17: test 0.947, $0.48.** Ledger, CSV import, budget vs actual, web UI with roles,
an approval queue (president, then financial officer, then advisor) and a categorization agent verified by code.
The agent has only been tested with scripted stand-ins ($0). No paid model call has been made. See `evals/LOG.md`.

## Setup

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/make_sample_data.py   # regenerates the fake CSVs in sample_data/
.venv/bin/python -m pytest -q
```

Run the app:

```bash
.venv/bin/python scripts/seed_demo.py            # fake data + sign-in tokens in .dev/tokens.json
.venv/bin/uvicorn budget_app.api:app --port 8100
# open http://localhost:8100 and paste a token (president, financial_officer, advisor)
```

The agent endpoint is off unless `AGENT_ENABLED=1` and has run and daily dollar caps. Score the agent with
`.venv/bin/python -m evals.run_eval --iterate` ($0) or `--model live --estimate` (no spend). Keys will go in a git-ignored `.env` or come from `ant auth login`.

## Design principles

- **Ledger first.** `transactions` is append-only (SQLite triggers reject UPDATE and DELETE). A mistake
  is fixed by a reversing row. Money is integer cents; income positive, expenses negative.
- **Labels are separate and append-only too.** Which category or event a transaction belongs to is a
  history of decisions (`labels`); the newest wins. Later, the agent's suggestions will only become
  labels after approval.
- **Summaries are code, not model output.** `budget_app/summary.py` computes everything, and each line
  carries the transaction ids it came from.
- **Account scoping.** Every function takes `account_id`; another club's row raises `NotFound`
  (a 404 at the API layer, never 403).
- **Untrusted input is validated** with pydantic. Bad CSV rows are reported by line number and skipped.
- **Fake data only.** Nothing in this repo is real money or real people.

## Layout

| File | Purpose |
|---|---|
| `budget_app/db.py` | SQLite schema and append-only triggers |
| `budget_app/ledger.py` | add, reverse, label, list transactions; budgets |
| `budget_app/importer.py` | CSV import (two fake formats), dedupe, error reporting |
| `budget_app/summary.py` | budget vs actual, per-event totals |
| `budget_app/auth.py` | users, roles, hashed dev tokens |
| `budget_app/api.py` | FastAPI endpoints; account comes from the token, other club's ids give 404 |
| `budget_app/web/index.html` | the whole UI: plain JS, no framework, never uses innerHTML |
| `scripts/seed_demo.py` | demo DB with two clubs (the second exists to prove scoping) |
| `budget_app/queue.py` | proposals and the three-step approval; applying is plain code |
| `budget_app/agent.py` | tool-use loop, read-only tools, proposal tools, code-side verification, spend caps |
| `evals/` | labeled eval set (dev/test split), scripted baselines, scorer, `LOG.md`, `runs.jsonl` |
| `docs/web-findings.md` | assumptions checked against public sources, with links |
| `budget_app/seed.py` | default categories, demo club |
| `scripts/make_sample_data.py` | deterministic fake data, with a planted duplicate and a ~10x outlier for the anomaly work |

## Honest limitations

- The two CSV formats are **invented**; real Grant Stanford and Venmo exports will need their own parsers.
- "Semester" is Fall = Aug-Dec, Spring = Jan-Jul. Stanford uses quarters; this is one function (`semester_of`).
- Dedupe is by a hash of the row's fields, so a bank that changes a description between exports would
  create a duplicate.
- Auth is dev-grade: random tokens, no expiry, rotation or SSO. Not safe for the internet as is.
- Presidents and financial officers can change labels and budgets directly (recorded as `human:<name>`).
  Only agent proposals go through the three-step queue; whether human edits should too is an open decision.
- The model's free-text rationale is shown as unverified. Only ids, directions and duplicate/outlier claims are
  checked in code. The agent does not yet use `output_config` structured outputs or `strict` tool schemas; inputs
  are validated with pydantic and bad calls are fed back as errors. Refusals fail safe (rows stay uncategorized)
  but the server-side refusal fallback is not enabled.
- Single currency (USD). The demo seed uses crude keyword rules to pre-sort most rows; the vague ones
  stay uncategorized for the agent.

## Funding rules as data (the club-agnostic part)

Nothing about one club or one university is hard-coded. A *policy pack* in `policies/` lists a funder's accounts,
per-unit caps, forbidden items, required documents and grant-level limits. `budget_app/policy.py` enforces a pack;
`budget_app/application.py` imports a past application and what the funder decided, so history is evidence.
To support another funder, add a pack.

- `policies/assu_annual_grants.json`: ASSU rules, transcribed by hand from the funder's documents (`"verified": false`).
  Where the 2024-25 guidelines and the 2026 email differ, the email wins (for example the $7,500 minimum).
- Findings have three severities: `error` (breaks a published rule), `warning` (discretion or precedent), `document`
  (allowed, but paperwork is needed). A model can draft lines; only this code decides whether a line complies.
- 12 policy tests; the checker was mutation-tested (10 of 10 deliberate breaks caught).
- Limits: the pack covers one funder; one funding cycle of history is a small sample; the rules were not confirmed with ASSU.

## Budget agents (Accountant, Policy, Skeptic)

`budget_app/budgeter.py`. A plain-code orchestrator runs three model-backed agents over one draft:
the **Accountant** drafts lines from past spending and the last application; the **Policy agent** rates how likely the
funder is to pay each line; the **Skeptic**, who never sees the Accountant's reasoning, tries to find reasons a line
will be cut; then the Accountant gets one revision pass. Code decides everything that matters:

- A line is stored only if `policy.check_line` finds no error, its arithmetic holds, its evidence ids exist in this
  club, and the total stays under the funder's ceiling. A rejected line goes back to the model as a readable error.
- Skeptic objections of verified types (`precedent_unfunded`, `exceeds_precedent`, `account_unfunded`) are stored only
  if code confirms them against the funder's real past decisions. Everything else the models write is shown as unverified.
- Drafts are append-only (revisions and drops are new rows) and are never applied to anything.
- Tests: 502 pass, including 200 hostile-model runs against the categorizer and 150 against the budget agents. `scripts/mutation_check.py` breaks a safety check on purpose, one line at a time, and confirms the tests fail: 42 of 43 caught across the categorizer, rule checker, budget agents and anonymizer. The one survivor is a provably equivalent mutant (a redundant older check kept as a second guard). The tool refuses to run on uncommitted files and always restores them.
- Evidence of quality: see `evals/BUDGET_LOG.md`. The $0 results use scripted stand-ins and a funder I invented, so
  they prove the machinery, not accuracy. One live run on one synthetic club (2026-12-21, $0.48) passed every check except the Skeptic's objection precision, which rested on only 2 objections; see the log.

## Working with real data (kept out of git)

- Put real files under `private/` (git-ignored). `scripts/anonymize_venmo.py` pseudonymizes a Venmo export and refuses to write
  anywhere git does not ignore. The `university_transfers` importer format reads a university transfers report; names are scrubbed
  by `budget_app/spend.py` before anything is imported.
- `scripts/run_real.py` runs the budget pipeline on a past application (plus an optional transfers report) and writes an HTML report
  and a GrantEd-style CSV. Scripted agents by default ($0, nothing leaves the machine); `--live --confirm-spend` uses the real models.
- Nothing in the report is a submission. A human reviews every line, and the funder's rules here are transcribed by hand and unconfirmed.

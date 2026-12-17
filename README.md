# Club Sports Budget

A budget tracker for a club sports team, with an AI agent (coming in milestones 3-5) that categorizes
transactions, flags anomalies, answers questions and proposes next year's budget. The agent proposes;
three humans (president, financial officer, advisor) approve. Every number traces to a ledger row.

**Status: milestone 2 of 6** (ledger, CSV import, budget vs actual, web UI with roles). No agent yet.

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

No API key is needed until milestone 3. Keys will go in a git-ignored `.env` or come from `ant auth login`.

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
| `budget_app/seed.py` | default categories, demo club |
| `scripts/make_sample_data.py` | deterministic fake data, with a planted duplicate and a ~10x outlier for the anomaly work |

## Honest limitations

- The two CSV formats are **invented**; real Grant Stanford and Venmo exports will need their own parsers.
- "Semester" is Fall = Aug-Dec, Spring = Jan-Jul. Stanford uses quarters; this is one function (`semester_of`).
- Dedupe is by a hash of the row's fields, so a bank that changes a description between exports would
  create a duplicate.
- Auth is dev-grade: random tokens, no expiry, rotation or SSO. Not safe for the internet as is.
- Presidents and financial officers can currently change labels and budgets directly (recorded as
  `human:<name>`). The three-step approval queue arrives in milestone 3 and will route agent proposals
  through it; whether human edits should also need sign-off is an open decision.
- Single currency (USD). The demo seed uses crude keyword rules to pre-sort most rows; the vague ones
  stay uncategorized for the agent.

# Club Sports Budget

A budget tracker for a club sports team, with an AI agent (coming in milestones 3-5) that categorizes
transactions, flags anomalies, answers questions and proposes next year's budget. The agent proposes;
three humans (president, financial officer, advisor) approve. Every number traces to a ledger row.

**Status: milestone 1 of 6** (ledger, CSV import, budget vs actual). No agent, no web UI yet.

## Setup

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/make_sample_data.py   # regenerates the fake CSVs in sample_data/
.venv/bin/python -m pytest -q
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
| `budget_app/seed.py` | default categories, demo club |
| `scripts/make_sample_data.py` | deterministic fake data, with a planted duplicate and a ~10x outlier for the anomaly work |

## Honest limitations

- The two CSV formats are **invented**; real Grant Stanford and Venmo exports will need their own parsers.
- "Semester" is Fall = Aug-Dec, Spring = Jan-Jul. Stanford uses quarters; this is one function (`semester_of`).
- Dedupe is by a hash of the row's fields, so a bank that changes a description between exports would
  create a duplicate.
- Single currency (USD), no multi-user login yet, no approval workflow yet.

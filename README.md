# Club Sports Budget

**Tracks a club's spending and drafts next year's funding request with a team of AI agents. Code checks their claims, and a
person makes the final decision.**

I'm the financial officer of Stanford's rugby club, so I built this for the job I do. Agents draft each line of the
request, quote the funder's rule behind it, and look for reasons it would be rejected. They can't change the books or submit
anything.

![The Funding request page, with a drafted line, the rule quoted under it, and each agent's status](docs/images/funding-request.png)

*Practice mode, with an invented club and funder.*

## How it works

```mermaid
flowchart LR
    A[Accountant<br/>drafts lines] --> R[Researcher<br/>finds and quotes rules]
    R --> P[Policy<br/>rates each line]
    P --> S[Skeptic<br/>looks for problems]
    S -- objections --> V[Accountant<br/>revises once]
    V --> R
    S -- nothing to fix --> F[Final checks<br/>plain code]
    R -- after a revision --> F
    F --> H{{Person approves<br/>or rejects}}
```

- **Code has the last word.** A line is saved only if it passes the funder's rules, its arithmetic holds, its evidence exists and
  every quote is word for word.
- **The ledger can't be edited.** The database rejects changes to past transactions. A mistake is fixed with a reversing entry.
- **Rule search mixes meaning and exact words** (embeddings plus BM25), and filters by club first, so one club can never see another's history.
- **It survives interruptions.** Each step is saved, so a crash resumes without paying for finished work again.

Built with Python, FastAPI, SQLite, LangChain, LangGraph and ChromaDB. The page itself is plain JavaScript. For the full design,
see [How it works](docs/how-it-works.md).

## Results so far

| What was tested | Result |
|---|---|
| Sorting transactions into categories, real model | 18 of 19 held-out cases right. The keyword baseline got 79%. |
| Drafting a funding request, real model | Broke no funding rules, but did no better than copying last year's paid lines |
| Finding the right rule, 26 questions | Always in the top three. Ranked first 73% of the time. |
| Safety checks | 587 tests, including 410 runs against deliberately hostile fake models |

**What isn't proven yet:** the real-model results came from an earlier version with my own agent loop. The current LangChain
version and the Researcher have only run with scripted stand-ins. Every experiment, including the failures, is in the
[categorization log](evals/LOG.md) and the [budget agent log](evals/BUDGET_LOG.md).

## Run it

You need Python 3.11.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/seed_demo.py            # invented data, and sign-in tokens in .dev/tokens.json
.venv/bin/uvicorn budget_app.api:app --port 8100
```

Open http://localhost:8100, paste the `financial_officer` token, then choose **Funding request** and **Draft next year's request**.
This is free and uses scripted agents. The first draft downloads an 80 MB search model.

Or run the agent team in the terminal:

```bash
.venv/bin/python scripts/rag_demo.py start
.venv/bin/python scripts/rag_demo.py approve 1 --name "Your Name"
```

Run the tests with `.venv/bin/python -m pytest -q`.

<details>
<summary><b>Using a real model or another funder</b></summary>

- **Real model:** start the server with `AGENT_ENABLED=1` and an `ANTHROPIC_API_KEY`. This costs money. Runs are capped by
  `TEAM_RUN_CAP_USD` (default 2) and `AGENT_DAILY_CAP_USD` (default 5).
- **Score the categorizer:** `.venv/bin/python -m evals.run_eval --iterate` is free. `--model live --estimate` shows the cost of a
  real run without spending anything.
- **Another funder:** set `BUDGET_POLICY` to a pack in `policies/`, and `BUDGET_HANDBOOK` to a private Markdown handbook.
- **Keys:** keep them in a git-ignored `.env`.

</details>

## Repository layout

| Path | Contents |
|---|---|
| `budget_app/` | The app: ledger, rules, agents, rule search, API and web page |
| `evals/` | Test cases, baselines, scorers and result logs |
| `policies/` | Funder rules as data, so a new funder needs no new code |
| `scripts/` | Demo, sample data, anonymizer and mutation check |
| `tests/` | 587 tests |
| `docs/` | Design detail and checked sources |

<details>
<summary><b>File by file</b></summary>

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
| `budget_app/agent.py` | the LangChain agent loop every agent shares, `Guard` (caps, checks, trace), and the categorizer's tools |
| `budget_app/budgeter.py` | the Accountant, Policy and Skeptic agents, their tools, and what code checks |
| `budget_app/retrieval.py` | rule search: chunking, embeddings in ChromaDB, BM25, fusion |
| `budget_app/research.py` | the Researcher agent and the checks on every citation |
| `budget_app/drafting.py` | runs the graph in the background for the web page; continues after a crash |
| `budget_app/graph.py` | the LangGraph workflow: order, loops, checkpoints, human approval |
| `scripts/rag_demo.py` | run the whole team on an invented club, then approve the draft yourself |
| `evals/` | labeled eval set (dev/test split), scripted baselines, scorer, `LOG.md`, `runs.jsonl` |
| `docs/web-findings.md` | assumptions checked against public sources, with links |
| `budget_app/seed.py` | default categories, demo club |
| `scripts/make_sample_data.py` | deterministic fake data, with a planted duplicate and a ~10x outlier for the anomaly work |

</details>

## Limitations

- Sign-in is for local use only. Don't host it on the internet as it is.
- The funder in the demo is invented. The Stanford (ASSU) rules were copied by hand and haven't been confirmed with ASSU.
- Approving a draft only marks it approved. Nothing is sent to a funder.

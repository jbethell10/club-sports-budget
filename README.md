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
| Safety checks | 619 tests, including 410 runs against deliberately hostile fake models |

**What isn't proven yet:** the real-model results came from an earlier version with my own agent loop. The current LangChain
version and the Researcher have only run with scripted stand-ins. Every experiment, including the failures, is in the
[categorization log](evals/LOG.md) and the [budget agent log](evals/BUDGET_LOG.md).

## Use it for your club

Each club runs its own copy on an officer's computer, with its own database and its own Anthropic API key. You need Python 3.11, 3.12 or 3.13.

1. [Download the project](https://github.com/jbethell10/club-sports-budget/archive/refs/heads/master.zip) and unzip it, or clone it.
2. Start it. On a Mac, double-click `start.command`. If your Mac blocks it, open Terminal, type `bash ` with a space, drag the file
   in and press Enter. On Windows, double-click `start.bat`.
   The first start installs everything and asks for your API key.
3. In the page that opens, name your club and choose who funds you: undergraduate ASSU funding, the Graduate Student Council, or another
   funder whose guidelines you upload.
4. Under **Club settings**, add the funder's current guidelines. Under **Transactions**, import your spending. Under **Funding request**,
   import last year's application if you have it.
5. Draft the request, fix what needs fixing, approve it, and download it as CSV.

Spending can come from Venmo, a university transfers report, or any other table saved as CSV: the page asks which column is which.

Your data stays in `private/` and your key in `.env`. Git ignores both. When you draft, your spending descriptions and past lines go to Anthropic.
Names of people on Venmo are replaced first, but a name typed into another description may not be. A draft stops at $3 and a day at $10; set
`TEAM_RUN_CAP_USD` and `AGENT_DAILY_CAP_USD` in `.env` to change that.

## Try the demo

An invented club with free scripted agents, so it needs no key:

```bash
./start.command --demo          # Windows: start.bat --demo
```

Choose **Funding request**, then **Draft**. The first draft downloads an 80 MB search model. Run the tests with
`.venv/bin/python -m pytest -q`.

<details>
<summary><b>For developers</b></summary>

- **Terminal demo:** `.venv/bin/python scripts/rag_demo.py start`, then `scripts/rag_demo.py approve 1 --name "Your Name"`.
- **Lost sign-in code:** `./start.command --new-code "Your Name"`.
- **Score the categorizer:** `.venv/bin/python -m evals.run_eval --iterate` is free. `--model live --estimate` shows the cost of a
  real run without spending anything.
- **Another funder with enforced limits:** add a JSON file to `policies/`. It shows up in the page by itself.

</details>

## Repository layout

| Path | Contents |
|---|---|
| `budget_app/` | The app: ledger, rules, agents, rule search, API and web page |
| `evals/` | Test cases, baselines, scorers and result logs |
| `policies/` | Funder rules as data, so a new funder needs no new code |
| `scripts/` | Demo, sample data, anonymizer and mutation check |
| `tests/` | 619 tests |
| `docs/` | Design detail and checked sources |

<details>
<summary><b>File by file</b></summary>

| File | Purpose |
|---|---|
| `budget_app/db.py` | SQLite schema and append-only triggers |
| `budget_app/ledger.py` | add, reverse, label, list transactions; budgets |
| `budget_app/importer.py` | CSV import: known formats, or any table with columns the person picks |
| `budget_app/__main__.py` | starts the app: key prompt, private database, browser |
| `budget_app/clubs.py` | first-time setup, funder choice, people |
| `budget_app/guidelines.py` | the funder's PDF or text, split for searching |
| `budget_app/edits.py` | a person's changes to a draft, through the same rule checks |
| `budget_app/privacy.py` | hides Venmo names from the models |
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
- The funder in the demo is invented. The Stanford rules (ASSU and GSC, 2026-27) were entered by hand from the public documents and haven't been
  confirmed with either. Add the current guidelines and read the rule behind each line before you submit.
- The start scripts were tested on Linux, not yet on a Mac or on Windows.
- Approving a draft only marks it approved. Nothing is sent to a funder.

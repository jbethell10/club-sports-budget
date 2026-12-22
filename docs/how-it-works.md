# How it works

The detail behind the [README](../README.md): design rules, agents, rule search, and limits.

## Design principles

- **Ledger first.** `transactions` is append-only (SQLite triggers reject UPDATE and DELETE). A mistake
  is fixed by a reversing row. Money is integer cents; income positive, expenses negative.
- **Labels are separate and append-only too.** Which category or event a transaction belongs to is a
  history of decisions (`labels`); the newest wins. An agent's suggestion becomes a label only after approval.
- **Summaries are code, not model output.** `budget_app/summary.py` computes everything, and each line
  carries the transaction ids it came from.
- **Account scoping.** Every function takes `account_id`; another club's row raises `NotFound`
  (a 404 at the API layer, never 403).
- **Untrusted input is validated** with pydantic. Bad CSV rows are reported by line number and skipped.
- **Fake data only.** Nothing in this repo is real money or real people.

## Funding rules as data (the club-agnostic part)

Nothing about one club or one university is hard-coded. A *policy pack* in `policies/` lists a funder's accounts,
per-unit caps, forbidden items, required documents and grant-level limits. `budget_app/policy.py` enforces a pack;
`budget_app/application.py` imports a past application and what the funder decided, so history is evidence.
To support another funder, add a pack.

- `policies/assu_undergraduate_2026_27.json` and `policies/gsc_graduate_2026_27.json`: the current Stanford rules, entered by hand from the public
  documents (`"verified": false`). `policies/other_funder.json` has no limits built in, for a funder whose guidelines a club uploads.
- `policies/assu_annual_grants.json`: the older ASSU rules, kept for the tests and the evals.
  Where the 2024-25 guidelines and the 2026 email differ, the email wins (for example the $7,500 minimum).
- Findings have three severities: `error` (breaks a published rule), `warning` (discretion or precedent), `document`
  (allowed, but paperwork is needed). A model can draft lines; only this code decides whether a line complies.
- 12 policy tests; the checker was mutation-tested (10 of 10 deliberate breaks caught).
- Limits: one funding cycle of history is a small sample; the rules were not confirmed with the funders.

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
- Tests: 619 pass, including 200 hostile-model runs against the categorizer, 150 against the budget agents and 60 against the Researcher. `scripts/mutation_check.py` breaks a safety check on purpose, one line at a time, and confirms the tests fail: 92 of 93 caught across the categorizer, agent loop, rule checker, budget agents, rule search, web drafts, Researcher, graph, club setup, imports,
  hand edits, name masking and anonymizer. The one survivor is a provably equivalent mutant (a redundant older check kept as a second guard). The tool refuses to run on uncommitted files and always restores them.
- Evidence of quality: see [`evals/BUDGET_LOG.md`](../evals/BUDGET_LOG.md). The $0 results use scripted stand-ins and a funder I invented, so
  they prove the machinery, not accuracy. One live run on one synthetic club (2026-12-21, $0.48) passed every check except the Skeptic's objection precision, which rested on only 2 objections; see the log.

## Rule search and the agent graph

Try it (free, runs on your machine; the first run downloads an 80 MB embedding model):

```bash
.venv/bin/python scripts/rag_demo.py start
.venv/bin/python scripts/rag_demo.py approve 1 --name "Your Name"
```

```mermaid
flowchart LR
    A[Accountant<br/>drafts lines] --> R[Researcher<br/>finds and quotes rules]
    R -- "rules still uncited (one retry)" --> R
    R --> P[Policy<br/>rates each line]
    P --> S[Skeptic<br/>objects]
    S -- objections --> V[Accountant<br/>revises once]
    V --> R
    S -- nothing to fix --> F[Final checks<br/>plain code]
    R -- after a revision --> F
    F --> H{{Person approves<br/>or rejects}}
```

**What LangChain does here.** `create_agent` runs each agent's loop, `BaseChatModel` lets a scripted stand-in or another provider's model take
Claude's place, and its Chroma store holds the embeddings. Our rules sit around it in one middleware class, `Guard`: spend and turn limits, the
trace, and sending every tool call through the checks. LangChain can send traces to LangSmith; that is off unless you set its environment
variables, and turning it on would send club data to an outside service.

**Rule search** (`retrieval.py`). The funder's coded rules, its handbook (one chunk per section) and the club's own past lines are
indexed. A search first filters by funder account and club, then ranks by meaning (local embeddings, ChromaDB) and by words (BM25), and
fuses the two rankings. Filtering comes first so that another club's history can never be returned, however well it matches.

**Citations** (`research.py`). A citation is stored only if the agent retrieved that source in this stage, the source applies to the
line's account, and the quote is word for word. "No rule covers this" is refused if a coded rule does, or after fewer than two searches.
Code cannot tell whether a real quote is *relevant*; that is what the human review is for.

**The graph** (`graph.py`). Every routing decision is ordinary code. State is saved after each step, so a crash resumes without paying
for finished agents again, and approval can happen days later in a different process. A draft that failed any check cannot be approved.
Approving only marks the draft; nothing is submitted.

**How good is the search?** `python -m evals.run_retrieval_eval`, 26 questions I wrote, about 6 candidate rules each after filtering:

| Method | Right rule first | In top 3 | MRR |
|---|---|---|---|
| Words only (BM25) | 0.46 | 0.58 | 0.52 |
| Meaning only (embeddings) | **0.88** | 1.00 | **0.94** |
| Both, fused (used) | 0.73 | 1.00 | 0.86 |

Meaning alone ranks better here, because I worded the questions to avoid the handbook's own words. Both methods always put the right rule in
the five results an agent sees, so fusion costs nothing in practice, and I kept it for exact terms that embeddings can blur.
That choice is a judgement, not something this small set proves.

**Limits**
- The handbook in `policies/handbooks/` and its funder are invented. A real funder's text is uploaded in Club settings.
- With this few rules, a model could simply be shown all of them. Search starts to pay off with full handbooks and several funders.
- The scripted Researcher cites the top result without judgement. In the demo it backs the uniforms line with the rule about personal
  items instead of the one about kit rotation: a real quote, badly chosen. Whether a real model chooses better is untested.

## A real club's copy

- **Setup** (`clubs.py`) is open only while the database has no users. The server listens on this computer only and refuses other host names.
- **The funder's document** (`guidelines.py`) is stored in the club's database. A document without reliable headings is split into pieces of
  about 700 characters, and every piece stays findable from every account: guessing wrong about where a section ends would hide a rule.
- **A person's edits** (`edits.py`) go through the same checks as an agent's. Going over the yearly ceiling blocks approval until there is a
  written justification. A line whose rule nobody found needs a person to confirm it, by name.
- **Privacy** (`privacy.py`): agents see "Person 12" in place of a Venmo name. Names typed into other descriptions are only caught in common patterns.
- **Scripted agents never write a real club's request.** Without an API key the page says so instead.

## Working with real data (kept out of git)

- Put real files under `private/` (git-ignored). `scripts/anonymize_venmo.py` pseudonymizes a Venmo export and refuses to write
  anywhere git does not ignore. The `university_transfers` importer format reads a university transfers report; names are scrubbed
  by `budget_app/spend.py` before anything is imported.
- `scripts/run_real.py` runs the budget pipeline on a past application (plus an optional transfers report) and writes an HTML report
  and a GrantEd-style CSV. Scripted agents by default ($0, nothing leaves the machine); `--live --confirm-spend` uses the real models.
- Nothing in the report is a submission. A human reviews every line, and the funder's rules here are transcribed by hand and unconfirmed.

## Limitations

- The Grant Stanford format is **invented**, and the Venmo one follows public descriptions of its exports. Other files go through the column picker.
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

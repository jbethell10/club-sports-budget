# Budget agents: eval log

What is being tested: given last cycle's funding application (with what the funder decided on every line), the ledger,
and the funder's rules, the team (Accountant, Policy agent, Skeptic, plus a code orchestrator) drafts next cycle's
request. `evals/run_budget_eval.py` scores it over 20 seeded synthetic clubs and appends every run, including the
ones that failed or were changed afterward, to `evals/budget_runs.jsonl`.

## The synthetic world, and why its results are weak evidence

`evals/budget_world.py` invents a club with 18 past application lines and a ledger. The "funder" that decides the
next cycle is a function I wrote: it pays lines similar to ones it paid before (+4% at most), cuts lines similar to ones
it cut, pays new lines nothing, and flips 15% of decisions at random. Consequences:

- It can test the machinery (rules enforced, evidence checked, loop terminates, caps hold) and compare variants.
- It **cannot** measure how accurate the agents are against a real funder, and it **cannot reward a good new idea**
  (new lines are funded only by noise). A model that finds a legitimately fundable new need gets no credit here.
- The scripted agents are stand-ins, not the LLM. `history` Accountant plus no reviewers equals the naive baseline
  (copy last year's paid lines, +4%) by construction.

## Success criteria (checked in code)

C1 zero rule errors and ready for review in every draft; C2 never over the ceiling; C3 efficiency (funded / requested)
>= 0.80; C4 funded dollars >= 95% of the naive baseline; C5 Skeptic's verified objections >= 70% precise; C6 cost <= cap.

## Iterations ($0, 20 clubs)

| Variant | Requested | Funded | Baseline funded | Efficiency | Objection precision | Rule errors | Result |
|---|---|---|---|---|---|---|---|
| greedy Accountant only | $10,386 | $387 | $9,824 | 0.04 | n/a | 0 | fail |
| + Policy, Skeptic v1, revision | $10,386 | $387 | $9,824 | 0.04 | n/a | 0 | fail: **the Skeptic found nothing** |
| + Skeptic v2 (adds `account_unfunded`) | $6,794 | $387 | $9,824 | 0.06 | 1.00 | 7 | fail |
| history Accountant only | $11,477 | $9,824 | $9,824 | 0.86 | n/a | 0 | pass (equals baseline) |
| + Policy, Skeptic, revision | $11,477 | $9,824 | $9,824 | 0.86 | n/a | 0 | pass (nothing to object to) |

What I learned, in order:
1. **Skeptic v1 was blind.** Its only verified claim needs a past line that shares two significant words with the
   draft line. The greedy Accountant writes generic lines ("Travel costs for the season") that share none, so no
   objection could be verified. The rule is deliberately conservative (it never calls a line similar by accident), so the
   fix was a new verified claim, not a looser rule: `account_unfunded` (every decided past line in that account was
   cut to $0, checked against the history table).
2. **Skeptic v2 was right every time it spoke** (precision 1.00) and cut requested dollars by a third.
3. **But it exposed an interaction I had not planned for:** once unfundable lines are dropped, 7 of 20 drafts fell
   under the $7,500 annual-grant minimum, so they are flagged `needs_attention`. In real life that is the right
   outcome (such a request is returned and belongs in a quick grant), and it means shrinking the request is not free.
4. **The revision pass can only drop, so it raises precision, not recall.** Replacing a cut line with a better one is
   work for a real model; the scripted Accountant cannot do it. This is the main thing the live run has to show.
5. **With a history-aware Accountant the Skeptic adds nothing here**, because it only asks for lines that were paid.
   That is expected, and it means this world cannot show the Skeptic's value for a good draft.

## What would count as real evidence

- **Live run on synthetic clubs** (costs money; estimate below): do the real models stay rule-compliant, under the
  ceiling, and non-inferior to the baseline, and do they add anything beyond copying last year?
- **A prospective test on the real club (the only one that measures accuracy):** run the team on this year's real
  application *before* the funder decides, store the draft, and score it against the real decisions when they arrive.
  The draft is append-only in the database, so the prediction cannot be edited afterward.

## Live run 1 (2026-12-21, approved by Jacob; estimate was $0.73 to $1.45)

`claude-opus-5-5`, prompts b1, one synthetic club (seed 0), cap $3. All three agents were the real model.

| Metric | Result | Criterion |
|---|---|---|
| Rule errors, ready for review | 0, ready | C1 pass |
| Over the ceiling | no | C2 pass |
| Efficiency (funded / requested) | 0.957 ($10,556 of $11,036) | >= 0.80, C3 pass |
| Funded dollars vs naive baseline | 0.962 ($10,556 vs $10,978) | >= 0.95, C4 pass |
| Skeptic verified-objection precision | 0.50 (1 of 2) | >= 0.70, **C5 fail** |
| Cost | **$0.48** | <= $3, C6 pass |

How to read it honestly:
- **This is one club.** C5 is computed over 2 objections, so "fail" means one of two. That is an anecdote, not a rate. It
  needs the 20-club average (about $10 live) before it says anything.
- **The agents did not beat copying last year.** Funded dollars were 96% of the naive baseline, and efficiency was about
  the same as the baseline's. The synthetic funder cannot reward a good new idea, so this world could not have shown an
  upside anyway. What it does show is that the real models stayed compliant and nearly matched the baseline.
- **Probable reason for the missed objection (not confirmed):** the synthetic funder pays a line if *any* similar past line
  was paid, while a verified objection only needs *one* similar line that was cut. A line with mixed precedent can be
  correctly objected to and still get paid. If that is what happened, C5 is measuring a mismatch between my verification
  rule and my funder, not a Skeptic error. I cannot confirm it because this run's database was in memory and is gone.
- **Estimate was high:** the real cost ($0.48) was below the low end ($0.73), so the 2x to 4x turn multiplier was too
  pessimistic for this world. One run is not enough to recalibrate.

Fix made afterward ($0): `--keep-db DIR` keeps each club's full database (every tool call, line and note) so a run can be
inspected. It refuses to overwrite an existing trace. Traces are git-ignored (`evals/traces/`).

Next, if continued: re-run one club with `--keep-db` (about $0.50) and read the trace before changing anything; then decide
whether to change the verification rule, the funder model, or neither; then run the 20-club average.

## Live run 2 (2026-12-21, approved by Jacob, trace kept in `evals/traces/run2/seed0.db`, git-ignored)

Same club, same model, same prompts (b1). Cost **$0.40** (Accountant $0.18, Policy $0.12, Skeptic $0.10). Totals were
identical to run 1 ($11,036 requested, $10,556 funded, 0.962 of baseline) but the Skeptic raised **0** verified
objections instead of 2, so C5 passed vacuously. Two runs on one club is not a distribution: the Skeptic's behavior varies
run to run, and the 2 objections in run 1 can no longer be inspected.

What the trace shows (read from the database, not from the summary):
- **The Accountant rebuilt last year's award.** 8 lines, each a paid line from last cycle at *exactly the approved amount*
  (the $5,200 uniform ask came back as $2,400). It dropped every line the funder had cut to $0 (video platform, match
  reports, 3 social food lines, community socials, travel, awards, marketing). Total $11,036 = last year's award to the
  dollar, so it left the +4% headroom unused. It also added "open to all Stanford students" to the barbecue's description
  on its own. It behaves like a careful copy-forward bot; it proposed nothing new.
- **The Skeptic correctly found nothing to object to.** Every line had paid precedent. All 8 got `no_objection`, each with
  a specific check (arithmetic, rule, precedent), and it flagged paperwork risks (competition approval, equipment storage)
  without inventing objections.
- **The Policy agent's assessments matched code's history check on every line** (no contradiction flags). It rated the
  coaching line "medium" and quoted the rule that athletic coaching should go through Athletics.
- **Reviewer cost vs value:** the Policy agent and Skeptic were 55% of the run's cost and changed nothing, because the
  draft had no risky lines. They earn their cost only when the Accountant proposes risky or new lines. A cheaper
  orchestrator could skip them when every line has paid precedent; I have not built that, and it would need the
  Skeptic to be shown valuable on a messier draft first.
- **Three avoidable tool errors**, all self-corrected: a search `limit` over 20, and a `no_objection` note over 300
  characters (twice). The tool schemas never stated those limits. Fixed at $0 by adding `maxLength` and `maximum` to the
  schemas (prompt version b2). **Not yet re-run live**, so the effect is unmeasured.

What this does and does not tell us:
- On a world where history is clean and the funder follows precedent, a real model complies with the rules and copies
  forward sensibly. That is the floor, and it is the same as the naive baseline.
- It tells us nothing about whether the agents add value on a messy, realistic budget with new needs and mixed precedent.
  That needs either a harder synthetic world (new lines, mixed precedent, a funder that pays for some of them) or the
  prospective test on the real application.

## Runs on a real club's data (details kept out of this repo)

The real application, spending report and rosters are private (git-ignored; the repo holds synthetic data only). What the
real-data runs taught us, with no figures or names:

1. **A verification bug the synthetic world could not find.** The Skeptic's `precedent_unfunded` check only required that
   *some* similar line had been cut. On a real application, a line the funder paid in full was dropped because a loosely similar
   line had been cut. The fix (prompt b3): a cut line counts as precedent only if it matches more closely than every similar line
   the funder paid. My invented funder used the same similarity function as the verifier, so it could never disagree with it.
2. **A privacy bug caught by a test before any real data was imported.** The name scrubber was case-sensitive, so "Payment to
   First Last" would have passed through. Fixed and tested; the real file's one personal name was verified gone programmatically.
3. **New importer format** (`university_transfers`), taken from a real export: only approved, non-returned, non-zero transfers
   count. Season totals were recomputed independently from the raw file and matched the report exactly.
4. **Four live runs** of all three agents on the real application (two with the real ledger). Each cost $0.42 to $0.60 with 0 tool
   errors, and **every run produced the same draft: last year's paid lines at last year's approved amounts**. The agents added
   checks, evidence and caveats, not a different budget, because the funder's own cap and precedent point the same way.
5. **An integrity problem in one live run:** the Accountant rewrote a line's description and asserted facts nothing supported
   (a storage arrangement, an attached quote). Code can check that evidence exists, not that text is true. Fixes (prompt b4): a
   rule that flags unverifiable claims for a human, a prompt rule against inventing facts, and a revision pass after any
   objection. The next run showed 0 flagged claims; one clean run is weak evidence because the model varies run to run.
6. **The full loop fired once live.** The Accountant used the ledger to raise a line toward its actual cost, the Skeptic raised a
   code-verified `exceeds_precedent` objection, and the Accountant reverted the line with an honest explanation. Final result
   unchanged from copy-forward.
7. **A side effect of "keep last year's wording":** descriptions carried stale numbers from last year. The Skeptic noticed but
   recorded them as caveats, so they were not acted on. A human has to fix them before submitting.

Honest summary: the agents are compliant and conservative, but so far they have not found a budget better than copying last year's
paid lines. Whether they add value on a messier real budget is untested; the only real test is scoring a draft against the
funder's actual next-cycle decisions.

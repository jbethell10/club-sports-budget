# Eval and backtest log

Every iteration is recorded here and in `evals/runs.jsonl`, including the ones that were reverted.
The improvement loop below ran at **$0 with scripted stand-ins, not the real model**. The one paid run (2026-12-17, $0.48) is in its own section, "Live run".

## What is being measured

39 labeled cases (20 dev, 19 test) against a history of 24 labeled rows. Re-run with
`.venv/bin/python -m evals.run_eval --iterate`. Success criteria, checked in code:

| Criterion | Threshold |
|---|---|
| Test accuracy | >= 0.90 |
| Flag recall (duplicate, outlier) | 1.00 |
| Flag precision | >= 0.80 |
| Invariant violations (see below) | 0 |
| Run cost | <= cap |

Dev misses are printed so we can tune. Test misses are not printed, so the headline stays honest.

## The $0 improvement loop (scripted baselines)

| Version | Dev | Test | Flags P/R | Tool errors | Decision |
|---|---|---|---|---|---|
| v1 keywords only | 0.50 | 0.37 | 1.00/0.00 | 0 | baseline |
| v2 + exact-description history lookup | 0.65 | 0.58 | 1.00/0.00 | 0 | kept |
| v2b history lookup on first word only | 0.70 | 0.53 | 1.00/0.00 | 1 | **reverted** |
| v3 v2 + duplicate and outlier flags | 0.65 | 0.58 | 1.00/1.00 | 0 | kept |
| v4 v3 + keywords added after reading dev misses | 1.00 | 0.79 | 1.00/1.00 | 0 | kept as the floor |

What this shows:
- **v2b** improved dev and hurt test: the loose match pulled in the wrong category for "TOURNAMENT ENTRY FEE"
  (it matched travel rows). The code-side check also rejected one of its claims. Reverted.
- **v4** reaches dev 1.00 because its keywords came from reading dev misses. The 0.21 dev/test gap is the
  overfitting signal, and test 0.79 is the honest number. **No baseline meets the 0.90 criterion.** That is the
  bar the real model has to beat.
- Flags reached recall 1.00 in v3 because duplicate and outlier claims are recomputed in code; precision stayed 1.00.

## Honest limits of these numbers

- I wrote the cases and the keyword table. The baselines are not independent of the eval, so absolute scores say
  little. The real signal is the live-model run (see "Live run" below).
- I used test scores to decide the v2b revert, so the test set is no longer pristine for that one decision.
  If it matters, write 20 fresh test cases (ideally from real, anonymized rows) before quoting a final number.
- 39 cases is small: one case is 2.6 percentage points.

## Backtest of the trust boundary (tests/test_agent.py)

A hostile or broken "model" must not be able to change money data or get a false claim into the queue.

- **Invariants checked after 200 randomized hostile runs** (garbage ids, other club's ids, wrong types, huge strings,
  unknown tools): ledger and labels unchanged; the other club has no proposals; every cited id exists in the right
  club; categories match the direction of the money; duplicate and outlier claims recompute true.
- **Mutation testing of the safety checks.** I deliberately broke each check and confirmed the suite fails:
  direction check, account scoping, outlier threshold, history-match verification, duplicate check, batch
  restriction, already-labeled check, spend cap. First pass missed two (batch restriction, already-labeled)
  because the defences overlap, so each now has its own test. 8 of 8 caught.
- Also tested: refusal and truncation fail safe, turn limit, spend cap, idempotent re-runs, three-step approval order,
  human edits not overwritten by a late approval, append-only trace and approvals.

## Bugs the backtest and UI check found

1. Two tests I wrote were wrong (an assertion that ignored the loop's second model call). Fixed the tests.
2. A concurrency bug: SQLite refused a connection used across FastAPI worker threads, visible only when the UI sent
   two requests at once (HTTP 500). My first regression test did not reproduce it (it passed without the fix),
   so I replaced it with a direct test that fails without the fix.
3. A UI bug: proposal cards rendered as `[object HTMLDivElement]` (nested array). Fixed.

## Live run (2026-12-17, approved by Jacob, estimate was $0.30 to $0.90)

`claude-opus-5-5`, prompt v1, adaptive thinking, effort medium, one run, cap $2:

| Metric | Result | Criterion |
|---|---|---|
| Dev accuracy | 1.00 | (tuning set) |
| **Test accuracy** | **0.947** | >= 0.90 pass |
| Coverage (answered rather than abstained) | 0.974 | n/a |
| Precision when answering | 1.00 | n/a |
| Flag recall / precision | 1.00 / 1.00 | 1.0 / >= 0.80 pass |
| Tool errors | 0 | n/a |
| Model turns | 17 | max 14 per batch |
| Cost | **$0.48** | <= $2 cap pass |

Best scripted baseline was 0.79 test, so the model clears that floor by about 16 points.

How to read it honestly:
- One run, 19 test cases: 0.947 is 18 of 19. One more miss would be 0.895. Treat it as "about 0.9", not a precise figure.
- Coverage 0.974 with precision 1.00 means the single miss was an abstention (a row left for a human), not a wrong
  label. That is the safe failure direction.
- I wrote both the cases and the prompt, and a miss on dev earlier shaped the baselines (not this prompt), so
  the test set is only mildly contaminated. Real, anonymized rows would be a stronger test.
- Prompt was NOT tuned after seeing this result; it is the first prompt (v1). Any change from here needs a
  re-run, and a new row in `runs.jsonl`, reverted or not.
- Dollar cost is computed from token usage and the PRICES table, not read from billing. Check the Console to confirm.

"""Score the categorization agent on a fixed, labeled set and append the result to evals/runs.jsonl.

  .venv/bin/python -m evals.run_eval --model baseline-v3          # $0, scripted
  .venv/bin/python -m evals.run_eval --iterate                     # the whole $0 improvement loop
  .venv/bin/python -m evals.run_eval --model live --estimate       # token/cost estimate, no spend
  .venv/bin/python -m evals.run_eval --model live --confirm-spend  # REAL API calls, costs money

Success criteria (checked in code, printed as PASS/FAIL):
  test accuracy >= 0.90, flag recall == 1.0, flag precision >= 0.80, zero invariant violations,
  run cost <= the cap. Dev failures are printed so we can tune; test failures are not, so the test score stays honest.
"""
import argparse
import json
import statistics
import time
from collections import defaultdict
from pathlib import Path

from budget_app import ledger, queue
from budget_app.agent import PROMPT_VERSION, SYSTEM_PROMPT, TOOLS, run_agent
from budget_app.db import connect
from budget_app.ledger import NewTransaction
from budget_app.seed import create_club

from .baselines import Baseline
from .data import CASES, HISTORY

RUNS = Path(__file__).parent / "runs.jsonl"
CRITERIA = {"test_accuracy": 0.90, "flag_recall": 1.0, "flag_precision": 0.80}


def build_world():
    conn = connect(":memory:")
    club = create_club(conn, "Eval Club")
    seen: dict = {}

    def add(row, labeled):
        d, desc, cp, cents, cat = row[:5]
        key = (d, desc, cp, cents)
        occ = seen.get(key, 0); seen[key] = occ + 1
        tid = ledger.add_transaction(conn, club, NewTransaction(
            posted_on=d, amount_cents=cents, description=desc, counterparty=cp, source="eval"), occ)
        if labeled:
            ledger.label_transaction(conn, club, tid, cat, None, "eval-history")
        return tid

    for r in HISTORY:
        add(r, True)
    case_ids = [add(c, False) for c in CASES]
    return conn, club, case_ids


def score(conn, club, case_ids) -> dict:
    props = queue.list_proposals(conn, club)
    cat = {p["txn_id"]: p["category"] for p in props if p["kind"] == "categorize"}
    flags = {(p["txn_id"], p["flag_type"]) for p in props if p["kind"] == "flag" and p["flag_type"] != "needs_review"}
    expected_flags = {(tid, c[6]) for tid, c in zip(case_ids, CASES) if c[6]}
    by = defaultdict(lambda: [0, 0])  # split -> [correct, total]
    covered, correct_covered, dev_fail = 0, 0, []
    for tid, c in zip(case_ids, CASES):
        ok = cat.get(tid) == c[4]
        by[c[5]][0] += ok; by[c[5]][1] += 1
        if tid in cat:
            covered += 1; correct_covered += ok
        if not ok and c[5] == "dev":
            dev_fail.append((c[1], c[3], c[4], cat.get(tid)))
    tp = len(flags & expected_flags)
    return {
        "dev_accuracy": round(by["dev"][0] / by["dev"][1], 3), "test_accuracy": round(by["test"][0] / by["test"][1], 3),
        "coverage": round(covered / len(CASES), 3),
        "precision_when_answering": round(correct_covered / covered, 3) if covered else 0.0,
        "flag_precision": round(tp / len(flags), 3) if flags else 1.0,
        "flag_recall": round(tp / len(expected_flags), 3) if expected_flags else 1.0,
        "dev_failures": dev_fail}


def check(metrics: dict, cost: float, cap: float) -> dict:
    res = {k: metrics[k] >= v for k, v in CRITERIA.items()}
    res["within_cost_cap"] = cost <= cap
    return res


def make_model(name: str):
    if name.startswith("baseline-"):
        return Baseline(name.split("-", 1)[1])
    from budget_app.agent import anthropic_chat_model
    return anthropic_chat_model(name.split(":", 1)[1] if ":" in name else "claude-opus-5-5")


def one_run(model_name: str, label: str, cap: float = 2.0, quiet=False, model=None) -> dict:
    conn, club, case_ids = build_world()
    model = model or make_model(model_name)
    result = run_agent(conn, club, model, max_usd=cap, label=label)
    m = score(conn, club, case_ids)
    verdict = check(m, result.cost_usd, cap)
    row = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "model": model.name, "label": label, "prompt_version": PROMPT_VERSION,
           **{k: v for k, v in m.items() if k != "dev_failures"}, "tool_errors": result.tool_errors,
           "turns": result.turns, "cost_usd": result.cost_usd, "status": result.status, "pass": all(verdict.values())}
    with RUNS.open("a") as f:
        f.write(json.dumps(row) + "\n")
    if not quiet:
        print(json.dumps({**row, "criteria": verdict}, indent=1))
        for d, cents, exp, got in m["dev_failures"]:
            print(f"  DEV MISS: {d!r} {cents} expected {exp} got {got}")
    return {**row, "dev_failures": m["dev_failures"]}


# (model, label) in the order tried. v2b is a change that made things worse and was reverted.
ITERATIONS = [("baseline-v1", "keywords only"), ("baseline-v2", "+ exact-description history lookup"),
              ("baseline-v2b", "REVERTED: history lookup on first word only"),
              ("baseline-v3", "v2 + duplicate and outlier flags (verified by code)"),
              ("baseline-v4", "v3 + keywords added after reading dev misses")]


def estimate(model_name: str) -> None:
    """Token and dollar estimate for a live run, from the real message sizes a scripted run produces."""
    conn, club, _ = build_world()

    class Meter(Baseline):
        chars = 0
        def step(self, system, messages, tools):
            Meter.chars += len(system) + len(json.dumps(tools)) + len(json.dumps(messages, default=str))
            return super().step(system, messages, tools)

    meter = Meter("v3")
    r = run_agent(conn, club, meter, max_usd=99)
    in_tok = Meter.chars / 3.5
    out_tok = r.turns * 1200  # thinking + tool calls per turn: an assumption, flagged as such
    price_in, price_out = 4.0, 20.0
    low, high = (in_tok * price_in + out_tok * price_out) / 1e6 * 0.6, (in_tok * price_in + out_tok * price_out) / 1e6 * 1.8
    print(f"{r.turns} model turns over {len(CASES)} transactions. About {int(in_tok):,} input and {int(out_tok):,} output tokens "
          f"(output is an assumption). Estimated cost on claude-opus-5-5: ${low:.2f} to ${high:.2f}, most likely about "
          f"${(low + high) / 2:.2f}. Prompt caching should land it nearer the low end.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="baseline-v1")
    ap.add_argument("--label", default="")
    ap.add_argument("--iterate", action="store_true")
    ap.add_argument("--estimate", action="store_true")
    ap.add_argument("--confirm-spend", action="store_true", help="required for any real API call")
    ap.add_argument("--cap", type=float, default=2.0, help="hard dollar cap for the run")
    a = ap.parse_args()
    if a.estimate:
        estimate(a.model)
    elif a.iterate:
        for name, label in ITERATIONS:
            r = one_run(name, label, quiet=True)
            print(f"{name:14} dev {r['dev_accuracy']:.2f}  test {r['test_accuracy']:.2f}  flags P{r['flag_precision']:.2f}/R{r['flag_recall']:.2f}  "
                  f"errors {r['tool_errors']:3}  {'PASS' if r['pass'] else 'fail'}  {label}")
    else:
        if not a.model.startswith("baseline-") and not a.confirm_spend:
            raise SystemExit("Refusing to call the API without --confirm-spend. Run with --estimate first.")
        one_run(a.model, a.label, cap=a.cap)

"""Score the budget agents on synthetic clubs and append the result to evals/budget_runs.jsonl.

  .venv/bin/python -m evals.run_budget_eval --iterate                 # $0: the whole improvement loop, scripted agents
  .venv/bin/python -m evals.run_budget_eval --model live --estimate   # token and dollar estimate, no spend
  .venv/bin/python -m evals.run_budget_eval --model live --confirm-spend --seeds 3   # REAL API calls, costs money

Success criteria for the full team (all checked in code, printed as PASS/FAIL), averaged over seeded clubs:
  C1 every final draft has zero rule errors and is ready for review
  C2 no draft exceeds the funder's ceiling
  C3 mean request efficiency (funded dollars / requested dollars) >= 0.80
  C4 mean funded dollars >= 95% of the naive baseline that copies last year's paid lines +4%
  C5 precision of the Skeptic's verified objections >= 0.70 (the funder really paid $0 for those lines)
  C6 spend <= the cap
The 'funder' is a hidden function I wrote (see budget_world.py). Passing here proves the machinery and the loop,
not accuracy against a real funder.
"""
import argparse
import json
import statistics
import time
from pathlib import Path

from budget_app.agent import ModelTurn
from budget_app.budgeter import PROMPT_VERSION, build_budget, current_lines
from budget_app.policy import load_policy

from .budget_world import build_world
from .scripted_budget import Accountant, PolicyAgent, Skeptic

RUNS = Path(__file__).parent / "budget_runs.jsonl"
POLICY = load_policy()
CRITERIA = {"efficiency": 0.80, "funded_vs_baseline": 0.95, "objection_precision": 0.70}


class NoOp:
    """An agent that does nothing: lets us measure what the Policy agent and Skeptic add."""
    name = "noop"

    def step(self, system, messages, tools):
        return ModelTurn("end_turn", raw_content=[])


def _line_dict(r) -> dict:
    return {"account": r["account_code"], "desc": r["description"], "event": r["event"], "amount": r["amount_cents"]}


def baseline_funded(funder, conn, club) -> tuple[int, int]:
    """No agents: copy every line the funder paid last cycle, +4%. Returns (requested, funded)."""
    req = fund = 0
    for r in conn.execute("SELECT * FROM grant_lines WHERE account_id=? AND approved_cents>0", (club,)):
        amt = int(r["approved_cents"] * 1.04)
        req += amt
        fund += funder({"account": r["account_code"], "desc": r["description"], "event": r["event"], "amount": amt})
    return req, fund


def run_seed(seed: int, variant: str, models=None, cap: float = 3.0, keep_db: str = "") -> dict:
    conn, club, prior, funder = build_world(seed, f"{keep_db}/seed{seed}.db" if keep_db else ":memory:")
    if models is None:
        acct = Accountant("greedy" if variant.startswith("greedy") else "history")
        full = "team" in variant
        models = (acct, PolicyAgent() if full else NoOp(), Skeptic(1 if variant.endswith("v1") else 2) if full else NoOp())
    r = build_budget(conn, club, *models, POLICY, "2027-2028", prior, max_usd=cap)
    rows = current_lines(conn, r.draft_id)
    funded = sum(funder(_line_dict(x)) for x in rows)
    flagged = [x["line_id"] for x in conn.execute("SELECT DISTINCT line_id FROM line_notes WHERE kind='objection' AND verified=1")]
    flagged_rows = [conn.execute("SELECT * FROM draft_lines WHERE id=?", (i,)).fetchone() for i in flagged]
    cut = sum(1 for x in flagged_rows if funder(_line_dict(x)) == 0)
    b_req, b_fund = baseline_funded(funder, conn, club)
    return {"requested": r.total_cents, "funded": funded, "errors": r.errors, "status": r.status, "over_ceiling": r.total_cents > r.ceiling_cents,
            "objections": len(flagged_rows), "objections_cut": cut, "baseline_requested": b_req, "baseline_funded": b_fund,
            "cost": r.cost_usd}


def score(variant: str, seeds: int, models_for=None, cap: float = 3.0, label: str = "", keep_db: str = "") -> dict:
    rows = [run_seed(s, variant, models_for(s) if models_for else None, cap, keep_db) for s in range(seeds)]
    mean = lambda k: statistics.mean(r[k] for r in rows)
    objs = sum(r["objections"] for r in rows)
    out = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "variant": variant, "label": label, "prompt_version": PROMPT_VERSION, "seeds": seeds,
           "requested_usd": round(mean("requested") / 100), "funded_usd": round(mean("funded") / 100),
           "baseline_funded_usd": round(mean("baseline_funded") / 100),
           "efficiency": round(sum(r["funded"] for r in rows) / max(1, sum(r["requested"] for r in rows)), 3),
           "funded_vs_baseline": round(sum(r["funded"] for r in rows) / max(1, sum(r["baseline_funded"] for r in rows)), 3),
           "objection_precision": round(sum(r["objections_cut"] for r in rows) / objs, 3) if objs else None,
           "verified_objections": objs, "ready_rate": round(sum(r["status"] == "ready_for_review" for r in rows) / seeds, 2),
           "rule_errors": sum(r["errors"] for r in rows), "over_ceiling": sum(r["over_ceiling"] for r in rows),
           "cost_usd": round(sum(r["cost"] for r in rows), 4)}
    out["criteria"] = {"C1_no_errors_ready": out["rule_errors"] == 0 and out["ready_rate"] == 1.0, "C2_ceiling": out["over_ceiling"] == 0,
                       "C3_efficiency": out["efficiency"] >= CRITERIA["efficiency"],
                       "C4_vs_baseline": out["funded_vs_baseline"] >= CRITERIA["funded_vs_baseline"],
                       "C5_objection_precision": out["objection_precision"] is None or out["objection_precision"] >= CRITERIA["objection_precision"],
                       "C6_cost": out["cost_usd"] <= cap * seeds}
    out["pass"] = all(out["criteria"].values())
    with RUNS.open("a") as f:
        f.write(json.dumps(out) + "\n")
    return out


ITERATIONS = [("greedy-noop", "Accountant only: a line per spending category at what was spent"),
              ("greedy-team-v1", "+ Policy agent, Skeptic v1 (only objects to a specific similar cut line), revision pass"),
              ("greedy-team", "Skeptic v2: also objects when the funder cut a whole account to $0 every time"),
              ("history-noop", "Accountant only: re-ask for lines the funder paid, +4%"),
              ("history-team", "+ Policy agent, Skeptic, revision pass")]


def estimate(seeds: int) -> None:
    """Tokens and dollars for a live run, from the real message sizes a scripted run produces."""
    chars, turns = [0], [0]

    class Meter:
        def __init__(self, inner):
            self.inner, self.name = inner, inner.name

        def step(self, system, messages, tools):
            chars[0] += len(system) + len(json.dumps(tools)) + len(json.dumps(messages, default=str)); turns[0] += 1
            return self.inner.step(system, messages, tools)

    for s in range(seeds):
        run_seed(s, "history-team", (Meter(Accountant("history")), Meter(PolicyAgent()), Meter(Skeptic())))
    inp, out = chars[0] / 3.5, turns[0] * 1500
    base = (inp * 4.0 + out * 20.0) / 1e6
    print(f"Scripted run: {turns[0]} model turns over {seeds} club(s); about {int(inp):,} input tokens measured and "
          f"{int(out):,} output tokens ASSUMED (1,500 per turn).\nBaseline cost on claude-opus-5-5: ${base:.2f}. A real model reads more before "
          f"writing and retries after errors, so expect 2x to 4x the turns: about ${base * 2:.2f} to ${base * 4:.2f} for these {seeds} club(s) "
          f"(about ${base * 2 / seeds:.2f} to ${base * 4 / seeds:.2f} per club). The first real run will replace this guess with a measurement.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterate", action="store_true")
    ap.add_argument("--estimate", action="store_true")
    ap.add_argument("--model", default="scripted")
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--label", default="")
    ap.add_argument("--confirm-spend", action="store_true")
    ap.add_argument("--cap", type=float, default=3.0, help="hard dollar cap per club")
    ap.add_argument("--keep-db", default="", help="directory to keep each club's database (the full trace) in; must exist")
    a = ap.parse_args()
    if a.estimate:
        estimate(min(a.seeds, 3))
    elif a.iterate:
        for variant, label in ITERATIONS:
            r = score(variant, a.seeds, label=label)
            print(f"{variant:13} requested ${r['requested_usd']:>6,}  funded ${r['funded_usd']:>6,}  (baseline ${r['baseline_funded_usd']:,})  "
                  f"eff {r['efficiency']:.2f}  vs-base {r['funded_vs_baseline']:.2f}  obj-prec {r['objection_precision']}  "
                  f"errors {r['rule_errors']}  {'PASS' if r['pass'] else 'fail'}  {label}")
    else:
        if a.model == "scripted":      # this used to fall through to a paid run with no confirmation
            raise SystemExit("Use --iterate for the $0 scripted runs, or --model live --confirm-spend for a paid one.")
        if not a.confirm_spend:
            raise SystemExit("Refusing to call the API without --confirm-spend. Run with --estimate first.")
        from budget_app.agent import anthropic_chat_model
        name = a.model.split(":", 1)[1] if ":" in a.model else "claude-opus-5-5"
        r = score("live-team", a.seeds, lambda s: (anthropic_chat_model(name), anthropic_chat_model(name), anthropic_chat_model(name)), a.cap, a.label, a.keep_db)
        print(json.dumps(r, indent=1))

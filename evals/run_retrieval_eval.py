"""Score rule search by itself: given a budget line, does the right rule come back?  $0, runs on this machine.

  .venv/bin/python -m evals.run_retrieval_eval            # compare words only, meaning only, and both fused
  .venv/bin/python -m evals.run_retrieval_eval --misses   # also show what each question missed

If the right rule isn't in the search results, no agent can cite it, so this is measured before anything built on top.
hit@k = share of questions whose expected rule is in the top k. MRR = average of 1/rank of the expected rule.
The questions and the handbook were both written for this project and the set is small, so use it to compare methods,
not as a claim about real funder documents.
"""
import argparse

from budget_app.db import connect
from budget_app.policy import load_policy
from budget_app.retrieval import build_index, minilm
from budget_app.seed import create_club

# (budget line as someone might write it, account, the source that should come back)
GOLD = [
    ("Minibus hire to reach league fixtures across the state", "2990", "hb:7.1"),
    ("Motel for the squad the night before an early start", "2990", "hb:7.2"),
    ("Charter coach, one supplier's price", "2990", "rule:travel_quotes"),
    ("Student behind the wheel of the hired minivan", "2990", "hb:7.3"),
    ("Pizza for both teams after Saturday's fixture", "2920", "hb:3.1"),
    ("Barbecue to greet first-years in September", "2920", "hb:3.1"),
    ("Dinner at $22 a head", "2920", "rule:meal_cap"),
    ("Team-only pasta night", "2920", "rule:open_events"),
    ("Nut and gluten information from the restaurant", "2920", "hb:3.2"),
    ("New jerseys, last bought two seasons ago", "2940", "hb:4.1"),
    ("Gum shields for forwards", "2955", "hb:4.2"),
    ("Replacement tackle bags and footballs", "2955", "hb:5.1"),
    ("Scrum caps now mandatory under national rules", "2955", "hb:5.2"),
    ("List of what is broken and being swapped out", "2955", "rule:equipment_inventory"),
    ("Summer locker unit downtown", "2945", "hb:5.3"),
    ("Annual subscription to a match filming app", "2900", "hb:2.3"),
    ("Paying our own captain to run the line", "2900", "hb:2.2"),
    ("Refs for six home fixtures", "2900", "hb:2.1"),
    ("Physio on the sideline", "2900", "hb:2.1"),
    ("Kicking coach, ten sessions", "2900", "rule:coaching_review"),
    ("National union affiliation", "2980", "hb:6.1"),
    ("Entry to the spring sevens tournament", "2980", "rule:competition_approval"),
    ("Money back from a rained-off competition", "2980", "hb:6.2"),
    ("Instagram ads for recruitment week", "2930", "hb:8.1"),
    ("Player of the season trophies", "2950", "hb:8.2"),
    ("Free water bottles for everyone who signs up", "2950", "rule:no_gifts"),
]


def evaluate(index, mode: str) -> dict:
    ranks = []
    for query, account, want in GOLD:
        ids = [c.id for c in index.search(query, account, k=50, mode=mode)]
        ranks.append(ids.index(want) + 1 if want in ids else None)
    n = len(ranks)
    hit = lambda k: sum(1 for r in ranks if r and r <= k) / n
    return {"hit@1": hit(1), "hit@3": hit(3), "hit@5": hit(5), "mrr": sum(1 / r for r in ranks if r) / n, "ranks": ranks}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--misses", action="store_true")
    a = ap.parse_args()
    conn = connect(":memory:")
    index = build_index(conn, create_club(conn, "Eval"), load_policy("example_funder"), minilm())
    pool = sum(len(index._allowed(acct, ("rule", "handbook"), None)) for _, acct, _ in GOLD) / len(GOLD)
    print(f"{len(GOLD)} questions; {pool:.1f} candidate rules per question on average after filtering by account")
    for mode in ("words", "meaning", "hybrid"):
        r = evaluate(index, mode)
        print(f"{mode:8} hit@1 {r['hit@1']:.2f}  hit@3 {r['hit@3']:.2f}  hit@5 {r['hit@5']:.2f}  MRR {r['mrr']:.2f}")
        if a.misses:
            for (q, _, want), rank in zip(GOLD, r["ranks"]):
                if rank != 1:
                    print(f"           rank {rank}: {want} for {q!r}")

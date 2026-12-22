"""Watch the whole team run on an invented club, then approve the draft yourself.

  .venv/bin/python scripts/rag_demo.py start                         # $0: scripted agents, real search
  .venv/bin/python scripts/rag_demo.py show 1                        # every line and the rule behind it
  .venv/bin/python scripts/rag_demo.py approve 1 --name "Your Name"  # a separate run of the program: the graph resumes from disk
  .venv/bin/python scripts/rag_demo.py start --live --confirm-spend  # real models: costs money (hard cap: --cap)

State is kept in .dev/ (git-ignored): demo.db is the budget, demo_checkpoints.db is where LangGraph saves its place.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from budget_app.db import connect  # noqa: E402
from budget_app.graph import Team, build_graph, checkpointer, resume, review_packet, start  # noqa: E402
from budget_app.policy import load_policy  # noqa: E402
from budget_app.retrieval import build_index  # noqa: E402
from evals.budget_world import PAST, build_world  # noqa: E402
from evals.scripted_budget import Accountant, PolicyAgent, Researcher, Skeptic  # noqa: E402

DB, CHECKPOINTS = ROOT / ".dev" / "demo.db", ROOT / ".dev" / "demo_checkpoints.db"


def make_team(conn, club, live: bool, cap: float) -> Team:
    policy = load_policy("example_funder")
    if live:
        from budget_app.agent import anthropic_chat_model
        agents = [anthropic_chat_model() for _ in range(4)]
    else:
        agents = [Accountant("history"), Researcher(), PolicyAgent(), Skeptic()]
    return Team(conn, policy, build_index(conn, club, policy), *agents, max_usd=cap)


def show(conn, draft: int) -> None:
    p = review_packet(conn, draft)
    print(f"\nDraft {draft}: {p['status']}, ${p['total_cents'] / 100:,.2f} of a ${p['ceiling_cents'] / 100:,.2f} ceiling")
    for ln in p["lines"]:
        print(f"\n  {ln['description']}")
        for c in ln["citations"]:
            print(f"    [{c['source_id']}] \"{c['quote']}\"")
        if ln["no_rule_found"]:
            print("    no rule found: ask the funder")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["start", "show", "approve", "reject"])
    ap.add_argument("draft", type=int, nargs="?")
    ap.add_argument("--name", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--confirm-spend", action="store_true")
    ap.add_argument("--cap", type=float, default=2.0)
    a = ap.parse_args()
    if a.live and not a.confirm_spend:
        raise SystemExit("Refusing to call the API without --confirm-spend.")
    if a.command != "start" and a.draft is None:
        raise SystemExit(f"which draft? e.g. scripts/rag_demo.py {a.command} 1")
    DB.parent.mkdir(exist_ok=True)
    if DB.exists():
        conn = connect(str(DB))
        club = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
    elif a.command == "start":
        conn, club, _, _ = build_world(0, str(DB))
    else:
        raise SystemExit("no demo yet: run `start` first")
    if a.command == "show":
        show(conn, a.draft)
        raise SystemExit
    team = make_team(conn, club, a.live, a.cap)
    graph = build_graph(team, checkpointer(str(CHECKPOINTS)))
    if a.command == "start":
        draft = start(graph, team, club, "2027-2028", sum(p[4] for p in PAST) * 100)
        for r in conn.execute("SELECT * FROM agent_runs WHERE label LIKE ? ORDER BY id", (f"%:draft{draft}",)):
            print(f"  {r['label'].split(':')[0]:11} {r['turns']} turns  ${r['cost_usd']:.2f}  {r['status']}")
        show(conn, draft)
        print(f"\nPaused for a human. To continue: scripts/rag_demo.py approve {draft} --name \"Your Name\"")
    else:
        try:
            print(f"draft {a.draft} is now {resume(graph, team, club, a.draft, a.command, a.name, a.note)}")
        except ValueError as err:
            raise SystemExit(str(err))

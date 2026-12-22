"""The agent team as a LangGraph graph: five agents-or-steps, two loops, and a pause for a human.

      accountant ──► researcher ──► policy ──► skeptic ──► revise ──► researcher ──► finalize ──► human_review
                      ▲      │                    │                                   ▲
                      └──────┘ rules still        └──── nothing to fix ───────────────┘
                               uncited (max 2)

LangGraph words, in this file:
  State             `TeamState`, a small dict every node can read. A node returns only the keys it wants to change.
  Node              a function: state in, changes out. Agent nodes run a LangChain agent (agent.py).
  Edge              what runs next. A *conditional* edge is a plain function that looks at the state and picks.
  Checkpoint        LangGraph saves the state after every node. If the program dies, it continues from the last one.
  Interrupt         human_review stops the graph and returns. Hours later, `resume` continues the same run.

State holds ids and counters, never the budget itself. The lines, notes and citations live in the database, where they are
append-only and checked, so there is one source of truth. No model decides where the graph goes next: every edge is code.
"""
import sqlite3
from dataclasses import dataclass
from typing import Annotated, Optional, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .agent import Model
from .budgeter import ACCOUNTANT_PROMPT, _actionable, _context, _finish, _run, create_draft, current_lines
from .ledger import NotFound
from .policy import Policy
from .research import RAG_PROMPTS, RagToolbox, citations_for, coverage_gaps
from .retrieval import RuleIndex

MAX_RESEARCH_ROUNDS = 2         # per draft version: one pass, then one more if rules are still uncited


def _merge(old: dict, new: dict) -> dict:
    return {**old, **new}


class TeamState(TypedDict):
    account_id: int
    draft_id: int
    spent: float                                   # dollars so far, shared by every agent
    statuses: Annotated[dict[str, str], _merge]    # stage -> how it ended; _merge adds keys instead of replacing the dict
    research_rounds: int                           # since the draft last changed
    revised: bool
    decision: str


@dataclass
class Team:
    """What the nodes need but the checkpoint must not store: connections, models, the search index."""
    conn: sqlite3.Connection
    policy: Policy
    index: RuleIndex
    accountant: Model
    researcher: Model
    policy_agent: Model
    skeptic: Model
    max_usd: float = 3.0
    max_turns: int = 20


def checkpointer(path: str = ""):
    """A file survives a restart; memory is for tests."""
    return SqliteSaver(sqlite3.connect(path, check_same_thread=False)) if path else InMemorySaver()


def build_graph(team: Team, saver=None):
    conn, policy = team.conn, team.policy

    def stage(state: TeamState, name: str, role: str, model: Model, prompt: str, phase: str, extra: Optional[dict] = None) -> dict:
        """Run one agent and report how it went. Out of money means the stage is recorded, not silently skipped."""
        if state["spent"] >= team.max_usd:
            return {"statuses": {name: "budget_exceeded"}}
        acct, draft = state["account_id"], state["draft_id"]
        status, spent = _run(conn, acct, draft, policy, model, role, prompt, _context(phase, conn, draft, policy, extra or {}),
                             state["spent"], team.max_turns, team.max_usd,
                             lambda run_id: RagToolbox(conn, acct, draft, policy, run_id, role, team.index))
        return {"statuses": {name: status}, "spent": spent}

    # -- nodes ---------------------------------------------------------------------------------------
    def accountant(state):
        return stage(state, "accountant", "accountant", team.accountant, ACCOUNTANT_PROMPT, "draft")

    def researcher(state):
        gaps = coverage_gaps(conn, state["draft_id"], policy)
        n = state["research_rounds"] + 1
        out = {"research_rounds": n}
        if gaps:
            name = f"research{'_after_revision' if state['revised'] else ''}_{n}"
            extra = {"lines_to_research": [g["line_id"] for g in gaps]}
            if n > 1:
                extra["gaps"] = gaps                  # second try: say exactly which rules are missing
            out.update(stage(state, name, "researcher", team.researcher, RAG_PROMPTS["researcher"], "research", extra))
        return out

    def policy_agent(state):
        return stage(state, "policy", "policy", team.policy_agent, RAG_PROMPTS["policy"], "assess")

    def skeptic(state):
        return stage(state, "skeptic", "skeptic", team.skeptic, RAG_PROMPTS["skeptic"], "challenge")

    def revise(state):
        out = stage(state, "revision", "accountant", team.accountant, ACCOUNTANT_PROMPT, "revise",
                    {"note": "revision pass: see objections on your lines"})
        return {**out, "revised": True, "research_rounds": 0}   # changed lines are new rows, so they need citations too

    def finalize(state):
        draft = state["draft_id"]
        res = _finish(conn, state["account_id"], draft, policy, state["spent"], state["statuses"])
        gaps = coverage_gaps(conn, draft, policy)
        for g in gaps:
            missing = ", ".join(g["uncited_rules"]) or "no rule cited and no search recorded"
            conn.execute("INSERT INTO line_notes (draft_id, line_id, author, kind, severity, rule_id, verified, text) VALUES (?,?,?,?,?,?,1,?)",
                         (draft, g["line_id"], "code", "finding", "warning", "uncited_rule", f"Rule research is incomplete for this line: {missing}."))
        if gaps and res.status == "ready_for_review":
            conn.execute("UPDATE budget_drafts SET status='needs_attention' WHERE id=?", (draft,))
        conn.commit()

    def human_review(state):
        # On resume LangGraph runs this node again from its first line, so nothing before interrupt() may change data.
        answer = interrupt(review_packet(conn, state["draft_id"]))
        record_review(conn, state["draft_id"], answer["decision"], answer["reviewer"], answer.get("note", ""))
        return {"decision": answer["decision"]}

    # -- edges: every routing choice is ordinary code --------------------------------------------------
    def after_accountant(state) -> str:
        return "researcher" if current_lines(conn, state["draft_id"]) else "finalize"

    def after_research(state) -> str:
        if state["research_rounds"] < MAX_RESEARCH_ROUNDS and coverage_gaps(conn, state["draft_id"], policy):
            return "researcher"
        return "finalize" if state["revised"] else "policy"

    def after_skeptic(state) -> str:
        return "revise" if _actionable(conn, state["draft_id"]) else "finalize"

    g = StateGraph(TeamState)
    for name, fn in [("accountant", accountant), ("researcher", researcher), ("policy", policy_agent), ("skeptic", skeptic),
                     ("revise", revise), ("finalize", finalize), ("human_review", human_review)]:
        g.add_node(name, fn)
    g.add_edge(START, "accountant")
    g.add_conditional_edges("accountant", after_accountant, ["researcher", "finalize"])
    g.add_conditional_edges("researcher", after_research, ["researcher", "policy", "finalize"])
    g.add_edge("policy", "skeptic")
    g.add_conditional_edges("skeptic", after_skeptic, ["revise", "finalize"])
    g.add_edge("revise", "researcher")
    g.add_edge("finalize", "human_review")
    g.add_edge("human_review", END)
    return g.compile(checkpointer=saver or InMemorySaver())


# ---- running it --------------------------------------------------------------------------------------

def _config(draft_id: int) -> dict:
    return {"configurable": {"thread_id": f"draft-{draft_id}"}}      # one saved conversation per draft


def start(graph, team: Team, account_id: int, cycle: str, prior_award_cents: Optional[int], justification: str = "") -> int:
    """Run the agents until the draft is waiting for a person. Returns the draft id."""
    draft = create_draft(team.conn, account_id, cycle, team.policy, prior_award_cents, justification)
    run_draft(graph, account_id, draft)
    return draft


def run_draft(graph, account_id: int, draft: int) -> None:
    graph.invoke({"account_id": account_id, "draft_id": draft, "spent": 0.0, "statuses": {}, "research_rounds": 0, "revised": False,
                  "decision": ""}, _config(draft))


def continue_after_crash(graph, draft_id: int, account_id: Optional[int] = None) -> None:
    """Pick up from the last saved node. The node that was interrupted runs again; earlier agents do not, and are not paid for twice.
    With account_id, a draft that stopped before its first checkpoint (say, the search index failed to load) starts from the top."""
    state = graph.get_state(_config(draft_id))
    if not state.created_at and account_id is not None:
        return run_draft(graph, account_id, draft_id)
    if state.next in ((), ("human_review",)):
        raise ValueError(f"draft {draft_id} has nothing left for the agents to do")
    graph.invoke(None, _config(draft_id))


def resume(graph, team: Team, account_id: int, draft_id: int, decision: str, reviewer: str, note: str = "") -> str:
    """Give the human's answer to a waiting draft. Checks first, so a refused answer leaves the draft still waiting."""
    if not team.conn.execute("SELECT 1 FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)).fetchone():
        raise NotFound(f"draft {draft_id}")
    if graph.get_state(_config(draft_id)).next != ("human_review",):
        raise ValueError(f"draft {draft_id} is not waiting for review")
    check_review(team.conn, draft_id, decision, reviewer)
    graph.invoke(Command(resume={"decision": decision, "reviewer": reviewer, "note": note}), _config(draft_id))
    return team.conn.execute("SELECT status FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()[0]


def review_packet(conn, draft_id: int) -> dict:
    d = conn.execute("SELECT * FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()
    rows = current_lines(conn, draft_id)
    return {"draft_id": draft_id, "status": d["status"], "total_cents": sum(r["amount_cents"] for r in rows), "ceiling_cents": d["ceiling_cents"],
            "lines": citations_for(conn, draft_id)}


def check_review(conn, draft_id: int, decision: str, reviewer: str) -> None:
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")
    if not reviewer.strip():
        raise ValueError("a review needs the reviewer's name")
    status = conn.execute("SELECT status FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()[0]
    if decision == "approve" and status != "ready_for_review":
        raise ValueError(f"draft {draft_id} is {status!r}; only a draft that passed every check can be approved")


def record_review(conn, draft_id: int, decision: str, reviewer: str, note: str = "") -> None:
    check_review(conn, draft_id, decision, reviewer)
    conn.execute("INSERT INTO draft_reviews (draft_id, decision, reviewer, note) VALUES (?,?,?,?)", (draft_id, decision, reviewer.strip()[:120], note[:500]))
    conn.execute("UPDATE budget_drafts SET status=? WHERE id=?", ("approved" if decision == "approve" else "rejected", draft_id))
    conn.commit()

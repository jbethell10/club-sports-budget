"""Runs the agent team for the web page. A live run takes minutes, far too long for one web request, so:

  POST /api/drafts   creates the draft, starts the graph on a background thread, and answers at once with the draft's id
  GET  /api/drafts/1 is polled by the page; it reads progress straight from the database the agents write to

If the server stops halfway, the draft is left 'building' with nobody working on it. `continue_draft` picks it up from the
last LangGraph checkpoint, so agents that already finished are not run, or paid for, again.
"""
import json
import logging
import os
import re
import threading
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from . import clubs, edits
from .budgeter import create_draft, current_lines, export_application_csv
from .agent import ToolError
from .db import connect
from .graph import Team, build_graph, checkpointer, continue_after_crash, resume, run_draft
from .ledger import NotFound
from .guidelines import split
from .policy import Policy, load_policy_id
from .research import citations_for
from .retrieval import build_index, minilm
from .spend import season_of

log = logging.getLogger(__name__)
_active: set[tuple[str, int]] = set()          # (database, draft) being worked on by a thread in this process
_lock = threading.Lock()
_embedder = None
_why: dict[tuple[str, int], str] = {}          # why a run stopped, in words for the officer


class NotNow(Exception):
    """The request makes sense but not in the draft's current state (HTTP 409)."""


def policy_of(draft_row) -> Policy:
    """The rules a draft was written under, even if the club has switched funder since."""
    return load_policy_id(draft_row["policy_id"])


def embedder():
    global _embedder
    with _lock:
        if _embedder is None:
            _embedder = minilm()
        return _embedder


def practice_models() -> dict:
    """Scripted stand-ins: free, instant, and not intelligent. They show how the team works, not how well."""
    from evals.scripted_budget import Accountant, PolicyAgent, Researcher, Skeptic
    return dict(accountant=Accountant("history"), researcher=Researcher(), policy_agent=PolicyAgent(), skeptic=Skeptic())


def live_models(name: str) -> dict:
    from .agent import anthropic_chat_model
    m = anthropic_chat_model(name)
    return dict(accountant=m, researcher=m, policy_agent=m, skeptic=m)


def _in_background(db_path: str, account_id: int, draft_id: int, make_models: Callable[[], dict], cap: float, job: Callable) -> None:
    def work():
        # Its own connections: the web request's one is closed by now.
        conn, saver = connect(db_path), checkpointer(db_path + ".checkpoints")
        try:
            pol, handbook = policy_of(_draft(conn, account_id, draft_id)), os.environ.get("BUDGET_HANDBOOK")
            own = clubs.settings(conn, account_id)
            document = split(own.guidelines_text, own.guidelines_name, pol.accounts) if own.guidelines_text and own.policy_id == pol.id else None
            index = build_index(conn, account_id, pol, embedder(), Path(handbook) if handbook else None, document)
            job(build_graph(Team(conn, pol, index, **make_models(), max_usd=cap), saver))
        except Exception as e:                  # keep the draft: it can be continued. Details go to the server log, not to the page
            _why[db_path, draft_id] = _in_plain_words(e)
            log.exception("draft %s stopped", draft_id)
            conn.rollback()
            _mark_cut_off(conn, account_id, draft_id)
        finally:
            _active.discard((db_path, draft_id))
            conn.close()
            saver.conn.close()
    threading.Thread(target=work, name=f"draft-{draft_id}", daemon=True).start()


def _in_plain_words(e: Exception) -> str:
    """The usual reasons a paid run stops. The raw error stays in the log, because it can hold request details."""
    kind, text = type(e).__name__, str(e).lower()
    if "credit balance" in text:
        return "Your Anthropic account is out of credit. Add some at console.anthropic.com, then continue."
    if kind in ("AuthenticationError", "PermissionDeniedError"):
        return "Anthropic didn't accept the API key. Fix it in the .env file and restart the app, then continue."
    if kind == "RateLimitError":
        return "Anthropic is limiting how fast this key can be used. Wait a minute, then continue."
    if "Connection" in kind or "Timeout" in kind or "Connect" in kind:
        return "The connection dropped. Check your internet, then continue."
    return "Something unexpected went wrong. The window the app runs in has the details."


def _mark_cut_off(conn, account_id: int, draft_id: int) -> None:
    conn.execute("UPDATE agent_runs SET status='cut_off' WHERE account_id=? AND label LIKE ? AND status='running'", (account_id, f"%:draft{draft_id}"))
    conn.commit()


def last_cycle(conn, account_id: int) -> Optional[tuple[str, int]]:
    """The newest past application and what it was awarded."""
    r = conn.execute("SELECT cycle, SUM(approved_cents) AS award FROM grant_lines WHERE account_id=? AND approved_cents IS NOT NULL "
                     "GROUP BY cycle ORDER BY cycle DESC LIMIT 1", (account_id,)).fetchone()
    return (r["cycle"], r["award"]) if r else None


def next_cycle(cycle: str) -> str:
    """'2026-2027' -> '2027-2028'."""
    try:
        a, b = (int(x) for x in cycle.split("-"))
    except ValueError:
        raise NotNow(f"can't work out the year after {cycle!r}; past applications need a cycle like 2026-2027")
    return f"{a + 1}-{b + 1}"


def cycle_for(conn, account_id: int) -> str:
    """The year a new request is for: the one after the last application, or after the current academic year."""
    past = last_cycle(conn, account_id)
    return next_cycle(past[0] if past else season_of(date.today()))


def start_draft(conn, db_path: str, account_id: int, make_models: Callable[[], dict], cap: float, prior_award_cents: Optional[int] = None) -> int:
    """`prior_award_cents` is only for a club that knows last year's award but has no line-by-line application to import."""
    past = last_cycle(conn, account_id)
    if not past and not conn.execute("SELECT 1 FROM transactions WHERE account_id=? AND amount_cents<0 LIMIT 1", (account_id,)).fetchone():
        raise NotNow("import a past application or this year's spending first: the agents only ask for what your records support")
    cycle, award = cycle_for(conn, account_id), past[1] if past else prior_award_cents
    with _lock:                                 # two quick clicks must not start (and pay for) two runs
        busy = [d for d in conn.execute("SELECT id FROM budget_drafts WHERE account_id=?", (account_id,)) if (db_path, d["id"]) in _active]
        if busy:
            raise NotNow(f"draft {busy[0]['id']} is still being written")
        draft = create_draft(conn, account_id, cycle, clubs.policy_for(conn, account_id), award)
        _active.add((db_path, draft))
    _in_background(db_path, account_id, draft, make_models, cap, lambda g: run_draft(g, account_id, draft))
    return draft


def continue_draft(conn, db_path: str, account_id: int, draft_id: int, make_models: Callable[[], dict], cap: float) -> None:
    row = _draft(conn, account_id, draft_id)
    with _lock:
        if (db_path, draft_id) in _active or row["status"] != "building":
            raise NotNow(f"draft {draft_id} has nothing to continue")
        _active.add((db_path, draft_id))
    _mark_cut_off(conn, account_id, draft_id)   # if the whole server died, nobody was left to record it
    _in_background(db_path, account_id, draft_id, make_models, cap, lambda g: continue_after_crash(g, draft_id, account_id))


def review_draft(conn, db_path: str, account_id: int, draft_id: int, decision: str, reviewer: str, note: str) -> str:
    row = _draft(conn, account_id, draft_id)
    if (db_path, draft_id) in _active:
        raise NotNow(f"draft {draft_id} is still being written")
    # Only the human_review step runs from here, and it uses no model and no search, so the team is left empty.
    team = Team(conn, policy_of(row), None, None, None, None, None)
    saver = checkpointer(db_path + ".checkpoints")
    try:
        return resume(build_graph(team, saver), team, account_id, row["id"], decision, reviewer, note)
    except ValueError as e:
        raise NotNow(str(e))
    finally:
        saver.conn.close()


def edit_draft(conn, db_path: str, account_id: int, draft_id: int, change: Callable, *args) -> None:
    """Run one of the functions in edits.py. The lock keeps two people's changes from being checked against the same total."""
    row = _draft(conn, account_id, draft_id)
    with _lock:
        if (db_path, draft_id) in _active:
            raise NotNow(f"draft {draft_id} is still being written")
        try:
            change(conn, account_id, draft_id, policy_of(row), *args)
        except ToolError as e:
            raise NotNow(re.sub(r"\[\w+\] ", "", str(e)))         # rule ids are for the agents


def export_csv(conn, account_id: int, draft_id: int) -> str:
    return export_application_csv(conn, account_id, draft_id, policy_of(_draft(conn, account_id, draft_id)))


def _draft(conn, account_id: int, draft_id: int):
    r = conn.execute("SELECT * FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)).fetchone()
    if not r:
        raise NotFound(f"draft {draft_id}")
    return r


# ---- what the page shows -----------------------------------------------------------------------------

def _state(active: set, db_path: str, row) -> str:
    """'building' in the database means either working or cut off; only this process knows which. Callers copy _active *before*
    reading the database: the other way round, a run finishing in between would look interrupted."""
    if row["status"] != "building":
        return row["status"]
    return "working" if (db_path, row["id"]) in active else "interrupted"


def list_drafts(conn, db_path: str, account_id: int) -> list[dict]:
    active = set(_active)
    return [{"id": r["id"], "cycle": r["cycle"], "created_at": r["created_at"], "state": _state(active, db_path, r)}
            for r in conn.execute("SELECT * FROM budget_drafts WHERE account_id=? ORDER BY id DESC LIMIT 50", (account_id,))]


def draft_view(conn, db_path: str, account_id: int, draft_id: int) -> dict:
    """Read inside one transaction, so the page never sees a line without the citations that were being added as it looked."""
    active = set(_active)
    conn.execute("BEGIN")
    try:
        return _draft_view(conn, active, db_path, account_id, draft_id)
    finally:
        conn.rollback()


def _draft_view(conn, active: set, db_path: str, account_id: int, draft_id: int) -> dict:
    d = _draft(conn, account_id, draft_id)
    pol = policy_of(d)
    practice = {m.name for m in practice_models().values()}
    cites = {c["line_id"]: c for c in citations_for(conn, draft_id)}
    who = {r["line_id"]: r for r in conn.execute("SELECT e.* FROM line_edits e JOIN draft_lines l ON l.id=e.line_id WHERE l.draft_id=?", (draft_id,))}
    vouched, open_lines = edits.confirmed(conn, draft_id), edits.unsettled(conn, draft_id, pol)
    lines = []
    for r in current_lines(conn, draft_id):
        notes = [{"author": n["author"], "kind": n["kind"], "severity": n["severity"], "rule": n["rule_id"], "verified": bool(n["verified"]),
                  "text": n["text"], "data": json.loads(n["data_json"])}
                 for n in conn.execute("SELECT * FROM line_notes WHERE line_id=? ORDER BY id", (r["id"],)) if n["rule_id"] not in edits.LIVE_FINDINGS]
        lines.append({"id": r["id"], "account": r["account_code"], "account_name": pol.accounts.get(r["account_code"], ""),
                      "description": r["description"], "event": r["event"], "amount_cents": r["amount_cents"], "reason_unverified": r["rationale"],
                      "citations": cites[r["id"]]["citations"], "no_rule_found": cites[r["id"]]["no_rule_found"], "notes": notes,
                      "basis": json.loads(r["basis_json"]) if r["basis_json"] else None, "open_to_all": None if r["open_to_all"] is None else bool(r["open_to_all"]),
                      "edited_by": who[r["id"]]["person"] if r["id"] in who else None, "confirmed_by": vouched.get(r["id"]),
                      "needs_confirmation": r["id"] in open_lines or (d["status"] == "incomplete" and r["id"] not in vouched)})
    dropped = [{"description": r["description"], "amount_cents": r["amount_cents"], "reason_unverified": r["rationale"],
                "dropped_by": who[r["id"]]["person"] if r["id"] in who else None} for r in conn.execute(
        "SELECT * FROM draft_lines WHERE draft_id=? AND status='dropped' ORDER BY id", (draft_id,))]
    runs = [{"id": r["id"], "agent": r["label"].split(":")[0], "model": r["model"], "status": r["status"], "turns": r["turns"], "cost_usd": r["cost_usd"]}
            for r in conn.execute("SELECT * FROM agent_runs WHERE account_id=? AND label LIKE ? ORDER BY id", (account_id, f"%:draft{draft_id}"))]
    review = conn.execute("SELECT decision, reviewer, note, created_at FROM draft_reviews WHERE draft_id=?", (draft_id,)).fetchone()
    return {"id": d["id"], "cycle": d["cycle"], "funder": pol.name, "state": _state(active, db_path, d), "stopped_because": _why.get((db_path, draft_id), "The app was closed while the agents were working."), "ceiling_cents": d["ceiling_cents"], "justification": d["justification"],
            "accounts": pol.accounts, "units": sorted({r.unit for r in pol.rules if r.unit}),
            "problems": [f.model_dump(include={"severity", "message", "source"}) for f in edits.whole_check(conn, draft_id, pol).findings if f.line_index is None],
            "total_cents": sum(x["amount_cents"] for x in lines), "lines": lines, "dropped": dropped, "runs": runs,
            "practice": bool(runs) and all(r["model"] in practice for r in runs),
            "review": dict(review) if review else None}

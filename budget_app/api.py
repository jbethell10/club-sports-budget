"""HTTP layer. Thin on purpose: it checks who you are, validates input, and calls ledger/summary.

Rules enforced here:
- The account comes from the signed-in user, never from the URL or body.
- Another account's ids give 404, not 403.
- Only president / financial_officer may change money data; every change records who did it.
"""
import os
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import json

from . import agent as agent_mod
from . import drafting, ledger, queue, summary
from .application import import_application_csv
from .auth import User, user_for_token
from .db import connect
from .importer import ImportResult, import_csv
from .ledger import NewTransaction, NotFound

app = FastAPI(title="Club Sports Budget")
WEB = Path(__file__).resolve().parent / "web"


def db_path() -> str:
    return os.environ.get("BUDGET_DB", "budget.db")


def get_conn():
    conn = connect(db_path())
    try:
        yield conn
    finally:
        conn.close()


def current_user(authorization: Optional[str] = Header(None), conn=Depends(get_conn)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing token")
    user = user_for_token(conn, authorization[7:])
    if not user:
        raise HTTPException(401, "invalid token")
    return user


def writer(user: User = Depends(current_user)) -> User:
    if not user.can_write:
        raise HTTPException(403, "your role can view but not change money data")
    return user


@app.exception_handler(NotFound)
def not_found(_, exc: NotFound):
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": f"{exc} not found"}, status_code=404)


# ---- read ----------------------------------------------------------------------------------

@app.get("/api/me")
def me(user: User = Depends(current_user), conn=Depends(get_conn)):
    acct = conn.execute("SELECT name FROM accounts WHERE id=?", (user.account_id,)).fetchone()
    return {**user.model_dump(), "account_name": acct["name"], "can_write": user.can_write}


@app.get("/api/meta")
def meta(user: User = Depends(current_user), conn=Depends(get_conn)):
    cats = conn.execute("SELECT name, kind FROM categories WHERE account_id=? ORDER BY kind DESC, name",
                        (user.account_id,)).fetchall()
    events = conn.execute("SELECT name FROM events WHERE account_id=? ORDER BY name",
                          (user.account_id,)).fetchall()
    dates = conn.execute("SELECT posted_on FROM transactions WHERE account_id=?",
                         (user.account_id,)).fetchall()
    semesters = sorted({ledger.semester_of(date.fromisoformat(r["posted_on"])) for r in dates})
    return {"categories": [dict(c) for c in cats], "events": [e["name"] for e in events],
            "semesters": semesters}


@app.get("/api/transactions")
def transactions(semester: Optional[str] = None, category: Optional[str] = None,
                 event: Optional[str] = None, uncategorized: bool = False,
                 user: User = Depends(current_user), conn=Depends(get_conn)):
    return ledger.list_transactions(conn, user.account_id, semester, category, event, uncategorized)


@app.get("/api/transactions/{txn_id}")
def one_transaction(txn_id: int, user: User = Depends(current_user), conn=Depends(get_conn)):
    return dict(ledger.get_transaction(conn, user.account_id, txn_id))


@app.get("/api/summary")
def get_summary(semester: str = Query(pattern=r"^\d{4}-(Fall|Spring)$"),
                user: User = Depends(current_user), conn=Depends(get_conn)):
    return summary.budget_vs_actual(conn, user.account_id, semester)


@app.get("/api/events-summary")
def events_summary(user: User = Depends(current_user), conn=Depends(get_conn)):
    return summary.spend_by_event(conn, user.account_id)


# ---- write (president / financial officer) -------------------------------------------------

class LabelBody(BaseModel):
    category: Optional[str] = None
    event: Optional[str] = None


@app.post("/api/transactions", status_code=201)
def add_transaction(body: NewTransaction, user: User = Depends(writer), conn=Depends(get_conn)):
    body.source = "manual"
    tid = ledger.add_transaction(conn, user.account_id, body)
    if tid is None:
        raise HTTPException(409, "an identical transaction already exists")
    return {"id": tid}


@app.post("/api/transactions/{txn_id}/label")
def label(txn_id: int, body: LabelBody, user: User = Depends(writer), conn=Depends(get_conn)):
    ledger.label_transaction(conn, user.account_id, txn_id, body.category, body.event,
                             f"human:{user.name}")
    return {"ok": True}


class ReverseBody(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@app.post("/api/transactions/{txn_id}/reverse", status_code=201)
def reverse(txn_id: int, body: ReverseBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        rid = ledger.reverse_transaction(conn, user.account_id, txn_id, body.reason)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"id": rid}


class BudgetBody(BaseModel):
    semester: str = Field(pattern=r"^\d{4}-(Fall|Spring)$")
    category: str
    amount_cents: int = Field(ge=0, le=100_000_000)


@app.put("/api/budgets")
def put_budget(body: BudgetBody, user: User = Depends(writer), conn=Depends(get_conn)):
    ledger.set_budget(conn, user.account_id, body.semester, body.category, body.amount_cents)
    return {"ok": True}


class ImportBody(BaseModel):
    format: str
    csv_text: str = Field(max_length=1_000_000)


@app.post("/api/import", response_model=ImportResult)
def import_endpoint(body: ImportBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        return import_csv(conn, user.account_id, body.csv_text, body.format)
    except ValueError as e:
        raise HTTPException(422, str(e))


# ---- approval queue and agent --------------------------------------------------------------

@app.get("/api/proposals")
def proposals(status: Optional[str] = Query(None, pattern="^(pending|applied|rejected)$"),
              user: User = Depends(current_user), conn=Depends(get_conn)):
    return queue.list_proposals(conn, user.account_id, status)


class DecisionBody(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=300)


@app.post("/api/proposals/{proposal_id}/decision")
def decide(proposal_id: int, body: DecisionBody, user: User = Depends(current_user), conn=Depends(get_conn)):
    """Only the role whose turn it is (president, then financial officer, then advisor) may act."""
    try:
        return queue.decide(conn, user, proposal_id, body.decision, body.note)
    except queue.NotYourTurn as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/api/agent/runs")
def agent_runs(user: User = Depends(current_user), conn=Depends(get_conn)):
    rows = conn.execute("SELECT * FROM agent_runs WHERE account_id=? ORDER BY id DESC LIMIT 20", (user.account_id,))
    return [dict(r) for r in rows]


@app.get("/api/agent/runs/{run_id}/steps")
def agent_steps(run_id: int, user: User = Depends(current_user), conn=Depends(get_conn)):
    if not conn.execute("SELECT 1 FROM agent_runs WHERE id=? AND account_id=?", (run_id, user.account_id)).fetchone():
        raise NotFound(f"run {run_id}")
    rows = conn.execute("SELECT seq, tool, input_json, result_json, is_error FROM agent_steps WHERE run_id=? ORDER BY seq", (run_id,))
    return [{**dict(r), "input": json.loads(r["input_json"]), "result": json.loads(r["result_json"])} for r in rows]


def get_model():
    """Real model. Off unless AGENT_ENABLED=1, because every run costs money."""
    if os.environ.get("AGENT_ENABLED") != "1":
        raise HTTPException(503, "agent is disabled (set AGENT_ENABLED=1 to allow paid model calls)")
    return agent_mod.anthropic_chat_model(os.environ.get("AGENT_MODEL", "claude-opus-5-5"))


@app.post("/api/agent/run")
def run_agent_endpoint(user: User = Depends(writer), conn=Depends(get_conn), model=Depends(get_model)):
    return agent_mod.run_agent(conn, user.account_id, model, max_usd=spend_cap(conn, user, "AGENT_RUN_CAP_USD", "1"), label=f"api:{user.name}")


def spend_cap(conn, user: User, env: str, default: str) -> float:
    """What one run may spend: its own cap, or whatever is left of the club's daily budget if that is less."""
    daily_cap = float(os.environ.get("AGENT_DAILY_CAP_USD", "5"))
    spent = conn.execute("SELECT IFNULL(SUM(cost_usd),0) FROM agent_runs WHERE account_id=? AND date(started_at)=date('now')",
                         (user.account_id,)).fetchone()[0]
    if spent >= daily_cap:
        raise HTTPException(429, f"daily agent budget of ${daily_cap:.2f} reached")
    return min(float(os.environ.get(env, default)), daily_cap - spent)


# ---- funding request drafts (the agent team) --------------------------------------------------

def team_mode() -> dict:
    """Live models only when the server says so; otherwise the free scripted stand-ins, clearly labelled on the page."""
    if os.environ.get("AGENT_ENABLED") == "1":
        name = os.environ.get("AGENT_MODEL", "claude-opus-5-5")
        return {"live": True, "model": name, "make": lambda: drafting.live_models(name)}
    return {"live": False, "model": "practice", "make": drafting.practice_models}


@app.exception_handler(drafting.NotNow)
def not_now(_, exc: drafting.NotNow):
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.get("/api/drafts")
def drafts(user: User = Depends(current_user), conn=Depends(get_conn), mode=Depends(team_mode)):
    past = drafting.last_cycle(conn, user.account_id)
    return {"live": mode["live"], "model": mode["model"], "funder": drafting.policy().name,
            "last_application": {"cycle": past[0], "award_cents": past[1]} if past else None,
            "drafts": drafting.list_drafts(conn, db_path(), user.account_id)}


@app.post("/api/drafts", status_code=202)
def new_draft(user: User = Depends(writer), conn=Depends(get_conn), mode=Depends(team_mode)):
    cap = spend_cap(conn, user, "TEAM_RUN_CAP_USD", "2") if mode["live"] else 1.0
    return {"id": drafting.start_draft(conn, db_path(), user.account_id, mode["make"], cap)}


@app.get("/api/drafts/{draft_id}")
def one_draft(draft_id: int, user: User = Depends(current_user), conn=Depends(get_conn)):
    return drafting.draft_view(conn, db_path(), user.account_id, draft_id)


@app.post("/api/drafts/{draft_id}/continue", status_code=202)
def continue_draft(draft_id: int, user: User = Depends(writer), conn=Depends(get_conn), mode=Depends(team_mode)):
    cap = spend_cap(conn, user, "TEAM_RUN_CAP_USD", "2") if mode["live"] else 1.0
    drafting.continue_draft(conn, db_path(), user.account_id, draft_id, mode["make"], cap)
    return {"ok": True}


@app.post("/api/drafts/{draft_id}/review")
def review_draft(draft_id: int, body: DecisionBody, user: User = Depends(writer), conn=Depends(get_conn)):
    """The reviewer's name comes from the sign-in, never from the request."""
    return {"status": drafting.review_draft(conn, db_path(), user.account_id, draft_id, body.decision,
                                            f"{user.name} ({user.role.replace('_', ' ')})", body.note)}


@app.get("/api/drafts/{draft_id}/export")
def export_draft(draft_id: int, user: User = Depends(current_user), conn=Depends(get_conn)):
    return {"filename": f"funding-request-draft-{draft_id}.csv", "csv": drafting.export_csv(conn, user.account_id, draft_id)}


class ApplicationBody(BaseModel):
    cycle: str = Field(pattern=r"^\d{4}-\d{4}$")
    csv_text: str = Field(max_length=1_000_000)


@app.post("/api/applications/import")
def import_application(body: ApplicationBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        return import_application_csv(conn, user.account_id, body.cycle, body.csv_text)
    except ValueError as e:
        raise HTTPException(422, str(e))


# ---- the page ------------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(WEB / "index.html")

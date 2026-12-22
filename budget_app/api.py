"""HTTP layer. Thin on purpose: it checks who you are, validates input, and calls ledger/summary.

Rules enforced here:
- The account comes from the signed-in user, never from the URL or body.
- Another account's ids give 404, not 403.
- Only president / financial_officer may change money data; every change records who did it.
"""
import base64
import binascii
import json
import os
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent as agent_mod
from . import clubs, drafting, edits, guidelines, ledger, queue, summary
from .application import import_application_csv
from .auth import User, create_user, user_for_token
from .db import connect
from .importer import Columns, ImportResult, import_csv, inspect
from .ledger import NewTransaction, NotFound
from .policy import available_packs
from .spend import label_by_keywords

app = FastAPI(title="Club Sports Budget")
# This app runs on an officer's own computer. Refusing other host names stops a web page elsewhere from reaching it through the browser.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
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
    return JSONResponse({"detail": f"{exc} not found"}, status_code=404)


# ---- setting up a club ---------------------------------------------------------------------

ROLES = "^(president|financial_officer|advisor|member)$"


def pack_info(p) -> dict:
    return {**p.model_dump(include={"id", "name", "note", "verified", "guidelines_url"}), "rules": len(p.rules)}


class SetupBody(BaseModel):
    club: str = Field(min_length=2, max_length=100, pattern=r"\S")
    person: str = Field(min_length=2, max_length=80, pattern=r"\S")
    role: str = Field(pattern="^(president|financial_officer)$")
    policy_id: str


@app.get("/api/setup")
def setup_state(conn=Depends(get_conn)):
    """The only page data served without signing in: whether this copy is new, and which funders it knows."""
    return {"needed": clubs.needs_setup(conn), "packs": [pack_info(p) for p in available_packs()]}


@app.post("/api/setup", status_code=201)
def setup(body: SetupBody, conn=Depends(get_conn)):
    try:
        return {"code": clubs.first_setup(conn, body.club, body.person, body.role, body.policy_id)}
    except clubs.SetupClosed as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/club")
def club(user: User = Depends(current_user), conn=Depends(get_conn)):
    s = clubs.settings(conn, user.account_id)
    return {"funder": pack_info(clubs.policy_for(conn, user.account_id)), "packs": [pack_info(p) for p in available_packs()],
            "guidelines": {"name": s.guidelines_name, "words": len(s.guidelines_text.split())} if s.guidelines_text else None,
            "people": clubs.people(conn, user.account_id)}


class FunderBody(BaseModel):
    policy_id: str


@app.put("/api/club/funder")
def put_funder(body: FunderBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        clubs.save_policy(conn, user.account_id, body.policy_id)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"ok": True}


class FileBody(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    data_base64: str = Field(max_length=21_000_000)


@app.post("/api/club/guidelines")
def upload_guidelines(body: FileBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        text = guidelines.extract_text(body.filename, base64.b64decode(body.data_base64, validate=True))
    except binascii.Error:
        raise HTTPException(422, "the file didn't arrive whole; try again")
    except ValueError as e:
        raise HTTPException(422, str(e))
    clubs.save_guidelines(conn, user.account_id, body.filename, text)
    return {"words": len(text.split())}


@app.post("/api/club/guidelines/download")
def download_guidelines(user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        name, text = guidelines.download(clubs.policy_for(conn, user.account_id))
    except ValueError as e:
        raise HTTPException(422, str(e))
    clubs.save_guidelines(conn, user.account_id, name, text)
    return {"words": len(text.split())}


@app.delete("/api/club/guidelines")
def remove_guidelines(user: User = Depends(writer), conn=Depends(get_conn)):
    clubs.save_guidelines(conn, user.account_id, "", "")
    return {"ok": True}


class PersonBody(BaseModel):
    name: str = Field(min_length=2, max_length=80, pattern=r"\S")
    role: str = Field(pattern=ROLES)


@app.post("/api/club/people", status_code=201)
def add_person(body: PersonBody, user: User = Depends(writer), conn=Depends(get_conn)):
    return {"code": create_user(conn, user.account_id, body.name.strip(), body.role)}


@app.delete("/api/club/people/{user_id}")
def remove_person(user_id: int, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        clubs.remove_person(conn, user.account_id, user_id, user.id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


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
    semesters = sorted({ledger.semester_of(date.fromisoformat(r["posted_on"])) for r in dates} | {ledger.semester_of(date.today())})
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
    csv_text: str = Field(max_length=5_000_000)
    columns: Optional[Columns] = None        # only for format "custom"


class InspectBody(BaseModel):
    csv_text: str = Field(max_length=5_000_000)


@app.post("/api/import/inspect")
def inspect_file(body: InspectBody, user: User = Depends(writer)):
    try:
        return inspect(body.csv_text)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.post("/api/import", response_model=ImportResult)
def import_endpoint(body: ImportBody, user: User = Depends(writer), conn=Depends(get_conn)):
    try:
        result = import_csv(conn, user.account_id, body.csv_text, body.format, body.columns)
        # A first pass at sorting, by obvious words only. Whatever it can't place stays uncategorized for a person.
        result.labeled = sum(label_by_keywords(conn, user.account_id, unmatched=None).values())
        return result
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
    """Live models only when the server says so; otherwise the free scripted stand-ins, clearly labelled on the page.
    The stand-ins are for the demo club: a real club without a key gets told to add one (see `ready`)."""
    if os.environ.get("AGENT_ENABLED") == "1":
        name = os.environ.get("AGENT_MODEL", "claude-opus-5-5")
        return {"live": True, "model": name, "make": lambda: drafting.live_models(name)}
    return {"live": False, "model": "practice", "make": drafting.practice_models}


@app.exception_handler(drafting.NotNow)
def not_now(_, exc: drafting.NotNow):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.get("/api/drafts")
def drafts(user: User = Depends(current_user), conn=Depends(get_conn), mode=Depends(team_mode)):
    past, pack = drafting.last_cycle(conn, user.account_id), clubs.policy_for(conn, user.account_id)
    spending = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=? AND amount_cents<0", (user.account_id,)).fetchone()[0]
    return {"live": mode["live"], "model": mode["model"], "funder": pack.name, "needs_key": not mode["live"] and not pack.demo_only,
            "cap_usd": float(os.environ.get("TEAM_RUN_CAP_USD", "2")), "cycle": drafting.cycle_for(conn, user.account_id), "spending_rows": spending,
            "guidelines": clubs.settings(conn, user.account_id).guidelines_name,
            "last_application": {"cycle": past[0], "award_cents": past[1]} if past else None,
            "drafts": drafting.list_drafts(conn, db_path(), user.account_id)}


class NewDraftBody(BaseModel):
    prior_award_cents: Optional[int] = Field(default=None, gt=0, le=1_000_000_000)


def check_ready(conn, user: User, mode: dict) -> None:
    """Scripted stand-ins must never write a real club's request."""
    if not mode["live"] and not clubs.policy_for(conn, user.account_id).demo_only:
        raise HTTPException(409, "add your Anthropic API key first: stop the app, start it again and paste the key when it asks")


@app.post("/api/drafts", status_code=202)
def new_draft(body: Optional[NewDraftBody] = None, user: User = Depends(writer), conn=Depends(get_conn), mode=Depends(team_mode)):
    check_ready(conn, user, mode)
    cap = spend_cap(conn, user, "TEAM_RUN_CAP_USD", "2") if mode["live"] else 1.0
    return {"id": drafting.start_draft(conn, db_path(), user.account_id, mode["make"], cap,
                                       body.prior_award_cents if body else None)}


@app.get("/api/drafts/{draft_id}")
def one_draft(draft_id: int, user: User = Depends(current_user), conn=Depends(get_conn)):
    return drafting.draft_view(conn, db_path(), user.account_id, draft_id)


@app.post("/api/drafts/{draft_id}/continue", status_code=202)
def continue_draft(draft_id: int, user: User = Depends(writer), conn=Depends(get_conn), mode=Depends(team_mode)):
    check_ready(conn, user, mode)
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


# A person's own changes. Each answers with the whole draft, because one change can alter the totals and the status.

def _edited(conn, user: User, draft_id: int, change, *args) -> dict:
    drafting.edit_draft(conn, db_path(), user.account_id, draft_id, change, *args)
    return drafting.draft_view(conn, db_path(), user.account_id, draft_id)


@app.post("/api/drafts/{draft_id}/lines")
def add_line(draft_id: int, body: edits.LineIn, user: User = Depends(writer), conn=Depends(get_conn)):
    return _edited(conn, user, draft_id, edits.add_line, body, user.name)


@app.put("/api/drafts/{draft_id}/lines/{line_id}")
def change_line(draft_id: int, line_id: int, body: edits.LineIn, user: User = Depends(writer), conn=Depends(get_conn)):
    return _edited(conn, user, draft_id, edits.change_line, line_id, body, user.name)


@app.delete("/api/drafts/{draft_id}/lines/{line_id}")
def drop_line(draft_id: int, line_id: int, user: User = Depends(writer), conn=Depends(get_conn)):
    return _edited(conn, user, draft_id, edits.drop_line, line_id, user.name)


@app.post("/api/drafts/{draft_id}/lines/{line_id}/confirm")
def confirm_line(draft_id: int, line_id: int, user: User = Depends(writer), conn=Depends(get_conn)):
    return _edited(conn, user, draft_id, edits.confirm_line, line_id, user.name)


class JustificationBody(BaseModel):
    text: str = Field(max_length=2000)


@app.put("/api/drafts/{draft_id}/justification")
def justify(draft_id: int, body: JustificationBody, user: User = Depends(writer), conn=Depends(get_conn)):
    return _edited(conn, user, draft_id, edits.set_justification, body.text)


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

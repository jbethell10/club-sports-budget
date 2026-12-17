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

from . import ledger, summary
from .auth import User, user_for_token
from .db import connect
from .importer import ImportResult, import_csv
from .ledger import NewTransaction, NotFound

app = FastAPI(title="Club Sports Budget")
WEB = Path(__file__).resolve().parent / "web"


def get_conn():
    conn = connect(os.environ.get("BUDGET_DB", "budget.db"))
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


# ---- the page ------------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(WEB / "index.html")

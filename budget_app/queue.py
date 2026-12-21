"""The approval queue. The agent can only add rows here. Money data (labels) changes only when
three people sign off in order: president, then financial officer, then advisor.
Applying an approved proposal is plain code; the model is not involved.
"""
import json
from typing import Optional

from . import ledger
from .auth import User
from .ledger import NotFound

STEPS = ["president", "financial_officer", "advisor"]


class NotYourTurn(Exception):
    pass


def create_proposal(conn, account_id: int, kind: str, txn_id: int, rationale: str,
                    category_id: Optional[int] = None, flag_type: Optional[str] = None,
                    evidence: Optional[list[int]] = None, run_id: Optional[int] = None) -> Optional[int]:
    """Returns the new id, or None if an identical pending proposal already exists (re-runs are safe)."""
    dup = conn.execute(
        "SELECT 1 FROM proposals WHERE account_id=? AND txn_id=? AND kind=? AND status='pending' "
        "AND IFNULL(category_id,0)=IFNULL(?,0) AND IFNULL(flag_type,'')=IFNULL(?,'')",
        (account_id, txn_id, kind, category_id, flag_type)).fetchone()
    if dup:
        return None
    cur = conn.execute(
        "INSERT INTO proposals (account_id, kind, txn_id, category_id, flag_type, rationale, evidence_json, run_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (account_id, kind, txn_id, category_id, flag_type, rationale[:500],
         json.dumps(sorted(set(evidence or []))), run_id))
    conn.commit()
    return cur.lastrowid


def _row(conn, account_id: int, proposal_id: int):
    row = conn.execute("SELECT * FROM proposals WHERE id=? AND account_id=?", (proposal_id, account_id)).fetchone()
    if not row:
        raise NotFound(f"proposal {proposal_id}")
    return row


def _describe(conn, p) -> dict:
    t = conn.execute("SELECT posted_on, amount_cents, description, counterparty FROM transactions WHERE id=?",
                     (p["txn_id"],)).fetchone()
    cat = conn.execute("SELECT name FROM categories WHERE id=?", (p["category_id"],)).fetchone() if p["category_id"] else None
    approvals = [dict(a) for a in conn.execute(
        "SELECT step, role, user_name, decision, note, created_at FROM approvals WHERE proposal_id=? ORDER BY step",
        (p["id"],))]
    nxt = STEPS[len(approvals)] if p["status"] == "pending" and len(approvals) < 3 else None
    return {"id": p["id"], "kind": p["kind"], "status": p["status"], "txn_id": p["txn_id"],
            "txn": dict(t), "category": cat["name"] if cat else None, "flag_type": p["flag_type"],
            "agent_note": p["rationale"],  # the model's words: display as unverified
            "evidence_txn_ids": json.loads(p["evidence_json"]), "approvals": approvals,
            "next_role": nxt, "run_id": p["run_id"]}


def list_proposals(conn, account_id: int, status: Optional[str] = None) -> list[dict]:
    q, args = "SELECT * FROM proposals WHERE account_id=?", [account_id]
    if status:
        q += " AND status=?"; args.append(status)
    return [_describe(conn, p) for p in conn.execute(q + " ORDER BY id", args)]


def get_proposal(conn, account_id: int, proposal_id: int) -> dict:
    return _describe(conn, _row(conn, account_id, proposal_id))


def decide(conn, user: User, proposal_id: int, decision: str, note: str = "") -> dict:
    """Record one person's decision. Only the role whose turn it is may act; a reject ends it."""
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    p = _row(conn, user.account_id, proposal_id)
    if p["status"] != "pending":
        raise ValueError(f"proposal is already {p['status']}")
    done = conn.execute("SELECT COUNT(*) FROM approvals WHERE proposal_id=?", (proposal_id,)).fetchone()[0]
    required = STEPS[done]
    if user.role != required:
        raise NotYourTurn(f"waiting for the {required.replace('_', ' ')}")
    conn.execute("INSERT INTO approvals (proposal_id, step, role, user_name, decision, note) VALUES (?,?,?,?,?,?)",
                 (proposal_id, done + 1, user.role, user.name, decision, note[:300]))
    if decision == "reject":
        conn.execute("UPDATE proposals SET status='rejected' WHERE id=?", (proposal_id,))
    elif done + 1 == len(STEPS):
        _apply(conn, user.account_id, p)
    conn.commit()
    return get_proposal(conn, user.account_id, proposal_id)


def _apply(conn, account_id: int, p) -> None:
    """All three approved. A categorization becomes a label; a flag is just acknowledged."""
    if p["kind"] == "categorize":
        already = conn.execute("SELECT 1 FROM labels WHERE txn_id=?", (p["txn_id"],)).fetchone()
        if already:  # a human labeled it while this waited: don't overwrite their decision
            conn.execute("UPDATE proposals SET status='rejected' WHERE id=?", (p["id"],))
            return
        names = ", ".join(r["user_name"] for r in conn.execute(
            "SELECT user_name FROM approvals WHERE proposal_id=? ORDER BY step", (p["id"],)))
        cat = conn.execute("SELECT name FROM categories WHERE id=?", (p["category_id"],)).fetchone()["name"]
        ledger.label_transaction(conn, account_id, p["txn_id"], cat, None, f"agent+approved:{names}")
    conn.execute("UPDATE proposals SET status='applied' WHERE id=?", (p["id"],))

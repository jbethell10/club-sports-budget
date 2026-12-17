"""Ledger operations. Every function takes account_id and only touches that account's rows.

Asking for another account's row raises NotFound, which the API layer turns into a 404
(never 403, so a different club can't even learn that the row exists).
"""
import hashlib
import sqlite3
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class NotFound(Exception):
    pass


class NewTransaction(BaseModel):
    posted_on: date
    amount_cents: int
    description: str = Field(min_length=1)
    counterparty: str = ""
    source: str

    @field_validator("amount_cents")
    @classmethod
    def nonzero(cls, v: int) -> int:
        if v == 0:
            raise ValueError("amount must not be zero")
        return v


def semester_of(d: date) -> str:
    """Fall = Aug-Dec, Spring = Jan-Jul. Stanford runs quarters; change this one function to match."""
    if d.month >= 8:
        return f"{d.year}-Fall"
    return f"{d.year}-Spring"


def make_hash(account_id: int, t: NewTransaction, occurrence: int = 0) -> str:
    """Stable fingerprint so re-importing a file adds nothing. `occurrence` separates
    genuinely identical rows (two $20 payments, same day, same person) within one file."""
    key = "|".join([str(account_id), t.posted_on.isoformat(), str(t.amount_cents),
                    t.description, t.counterparty, t.source, str(occurrence)])
    return hashlib.sha256(key.encode()).hexdigest()


# ---- accounts, categories, events, budgets -------------------------------------------------

def create_account(conn: sqlite3.Connection, name: str) -> int:
    cur = conn.execute("INSERT INTO accounts (name) VALUES (?)", (name,))
    conn.commit()
    return cur.lastrowid


def add_category(conn, account_id: int, name: str, kind: str) -> int:
    cur = conn.execute("INSERT INTO categories (account_id, name, kind) VALUES (?,?,?)",
                       (account_id, name, kind))
    conn.commit()
    return cur.lastrowid


def category_id(conn, account_id: int, name: str) -> int:
    row = conn.execute("SELECT id FROM categories WHERE account_id=? AND name=?",
                       (account_id, name)).fetchone()
    if not row:
        raise NotFound(f"category {name!r}")
    return row["id"]


def add_event(conn, account_id: int, name: str) -> int:
    cur = conn.execute("INSERT INTO events (account_id, name) VALUES (?,?)", (account_id, name))
    conn.commit()
    return cur.lastrowid


def set_budget(conn, account_id: int, semester: str, category: str, amount_cents: int) -> None:
    cid = category_id(conn, account_id, category)
    conn.execute(
        "INSERT INTO budgets (account_id, semester, category_id, amount_cents) VALUES (?,?,?,?) "
        "ON CONFLICT (account_id, semester, category_id) DO UPDATE SET amount_cents=excluded.amount_cents",
        (account_id, semester, cid, amount_cents))
    conn.commit()


# ---- transactions --------------------------------------------------------------------------

def add_transaction(conn, account_id: int, t: NewTransaction, occurrence: int = 0) -> Optional[int]:
    """Append one row. Returns the new id, or None if it was already in the ledger."""
    h = make_hash(account_id, t, occurrence)
    cur = conn.execute(
        "INSERT OR IGNORE INTO transactions "
        "(account_id, posted_on, amount_cents, description, counterparty, source, dedupe_hash) "
        "VALUES (?,?,?,?,?,?,?)",
        (account_id, t.posted_on.isoformat(), t.amount_cents, t.description, t.counterparty,
         t.source, h))
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


def get_transaction(conn, account_id: int, txn_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM transactions WHERE id=? AND account_id=?",
                       (txn_id, account_id)).fetchone()
    if not row:
        raise NotFound(f"transaction {txn_id}")
    return row


def reverse_transaction(conn, account_id: int, txn_id: int, reason: str) -> int:
    """The only way to 'undo' money: append an equal and opposite row that points back."""
    orig = get_transaction(conn, account_id, txn_id)
    if conn.execute("SELECT 1 FROM transactions WHERE reverses_id=?", (txn_id,)).fetchone():
        raise ValueError(f"transaction {txn_id} is already reversed")
    if orig["reverses_id"] is not None:
        raise ValueError("cannot reverse a reversal; add a new transaction instead")
    cur = conn.execute(
        "INSERT INTO transactions (account_id, posted_on, amount_cents, description, counterparty, "
        "source, dedupe_hash, reverses_id) VALUES (?,?,?,?,?,?,?,?)",
        (account_id, orig["posted_on"], -orig["amount_cents"], f"REVERSAL of #{txn_id}: {reason}",
         orig["counterparty"], "reversal", f"reversal-{account_id}-{txn_id}", txn_id))
    conn.commit()
    return cur.lastrowid


def label_transaction(conn, account_id: int, txn_id: int, category: Optional[str],
                      event: Optional[str], decided_by: str) -> int:
    """Record which category/event a transaction belongs to. Newest label wins; history stays."""
    get_transaction(conn, account_id, txn_id)  # scoping check
    cid = category_id(conn, account_id, category) if category else None
    eid = None
    if event:
        row = conn.execute("SELECT id FROM events WHERE account_id=? AND name=?",
                           (account_id, event)).fetchone()
        if not row:
            raise NotFound(f"event {event!r}")
        eid = row["id"]
    cur = conn.execute(
        "INSERT INTO labels (account_id, txn_id, category_id, event_id, decided_by) VALUES (?,?,?,?,?)",
        (account_id, txn_id, cid, eid, decided_by))
    conn.commit()
    return cur.lastrowid


# Newest label per transaction. Used by every query that needs a category.
CURRENT_LABELS = """
    SELECT l.txn_id, l.category_id, l.event_id FROM labels l
    WHERE l.id = (SELECT MAX(id) FROM labels WHERE txn_id = l.txn_id)
"""


def list_transactions(conn, account_id: int, semester: Optional[str] = None,
                      category: Optional[str] = None, event: Optional[str] = None,
                      uncategorized: bool = False) -> list[dict]:
    q = f"""
        SELECT t.id, t.posted_on, t.amount_cents, t.description, t.counterparty, t.source,
               t.reverses_id, c.name AS category, e.name AS event
        FROM transactions t
        LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id = t.id
        LEFT JOIN categories c ON c.id = cl.category_id
        LEFT JOIN events e ON e.id = cl.event_id
        WHERE t.account_id = ?
    """
    args: list = [account_id]
    if category:
        q += " AND c.name = ?"; args.append(category)
    if event:
        q += " AND e.name = ?"; args.append(event)
    if uncategorized:
        q += " AND c.id IS NULL"
    q += " ORDER BY t.posted_on, t.id"
    rows = [dict(r) for r in conn.execute(q, args)]
    if semester:
        rows = [r for r in rows if semester_of(date.fromisoformat(r["posted_on"])) == semester]
    return rows

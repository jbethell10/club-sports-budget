"""Every number the app or the agent shows is computed here, in code, from ledger rows.
Each line carries the transaction ids it was built from, so any figure can be traced.
"""
from datetime import date

from pydantic import BaseModel

from .ledger import CURRENT_LABELS, semester_of


class Line(BaseModel):
    category: str
    kind: str                 # income | expense
    budget_cents: int
    actual_cents: int         # always positive: money in for income, money out for expense
    remaining_cents: int      # budget - actual; negative means overspent (expense) or beat the plan (income)
    over_budget: bool         # expense: actual > budget. Income: never flagged.
    txn_ids: list[int]


class BudgetReport(BaseModel):
    semester: str
    lines: list[Line]
    uncategorized_txn_ids: list[int]
    uncategorized_net_cents: int
    income_actual_cents: int
    expense_actual_cents: int
    net_cents: int            # income - expenses, including uncategorized rows


def budget_vs_actual(conn, account_id: int, semester: str) -> BudgetReport:
    cats = conn.execute("SELECT id, name, kind FROM categories WHERE account_id=? ORDER BY kind DESC, name",
                        (account_id,)).fetchall()
    budgets = {r["category_id"]: r["amount_cents"] for r in conn.execute(
        "SELECT category_id, amount_cents FROM budgets WHERE account_id=? AND semester=?",
        (account_id, semester))}
    txns = conn.execute(
        f"SELECT t.id, t.posted_on, t.amount_cents, cl.category_id FROM transactions t "
        f"LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id = t.id WHERE t.account_id=?",
        (account_id,)).fetchall()
    txns = [t for t in txns if semester_of(date.fromisoformat(t["posted_on"])) == semester]

    lines = []
    for c in cats:
        mine = [t for t in txns if t["category_id"] == c["id"]]
        net = sum(t["amount_cents"] for t in mine)
        actual = net if c["kind"] == "income" else -net
        budget = budgets.get(c["id"], 0)
        lines.append(Line(
            category=c["name"], kind=c["kind"], budget_cents=budget, actual_cents=actual,
            remaining_cents=budget - actual,
            over_budget=(c["kind"] == "expense" and actual > budget),
            txn_ids=[t["id"] for t in mine]))

    unc = [t for t in txns if t["category_id"] is None]
    income = sum(t["amount_cents"] for t in txns if t["amount_cents"] > 0)
    expense = -sum(t["amount_cents"] for t in txns if t["amount_cents"] < 0)
    return BudgetReport(
        semester=semester, lines=lines,
        uncategorized_txn_ids=[t["id"] for t in unc],
        uncategorized_net_cents=sum(t["amount_cents"] for t in unc),
        income_actual_cents=income, expense_actual_cents=expense, net_cents=income - expense)


def spend_by_event(conn, account_id: int) -> dict[str, dict]:
    """Per-event view: total spent and the ids behind it."""
    rows = conn.execute(
        f"SELECT e.name AS event, t.id, t.amount_cents FROM transactions t "
        f"JOIN ({CURRENT_LABELS}) cl ON cl.txn_id = t.id JOIN events e ON e.id = cl.event_id "
        f"WHERE t.account_id=? ORDER BY e.name, t.id", (account_id,)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        d = out.setdefault(r["event"], {"net_cents": 0, "txn_ids": []})
        d["net_cents"] += r["amount_cents"]
        d["txn_ids"].append(r["id"])
    return out

"""Past funding applications: import the lines and what the funder decided, then summarize the decisions.

Input is a CSV with the columns of a funding application's line table (names are matched loosely):
  Account | Line Description | Event Name | Requested Amount | Recommended Amount | Approved Amount
Only these columns are read. Contact lists, member rosters and free-text answers are never imported,
so personal data cannot end up in the ledger by accident.
"""
import csv
import io
import re
from decimal import Decimal, InvalidOperation
from typing import Optional

from pydantic import BaseModel

from .policy import account_code

ALIASES = {
    "account": ["account", "account code"],
    "description": ["line description", "line description (240 characters max)", "description"],
    "event": ["event name", "event"],
    "requested": ["requested amount", "requested", "amount"],
    "recommended": ["recommended amount", "recommended"],
    "approved": ["approved amount", "approved"],
}


class AppImport(BaseModel):
    added: int = 0
    duplicates: int = 0
    errors: list[str] = []


def _cents(raw: str) -> Optional[int]:
    s = re.sub(r"[\s$,]", "", raw or "")
    if s in ("", "-"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    try:
        d = Decimal(s.strip("()"))
    except InvalidOperation:
        raise ValueError(f"not an amount: {raw!r}")
    return int(-d * 100 if neg else d * 100)


def import_application_csv(conn, account_id: int, cycle: str, text: str) -> AppImport:
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        raise ValueError("empty file")
    first = next((i for i, r in enumerate(rows[:40]) if {h.strip().lower() for h in r} & set(ALIASES["account"])), 0)
    rows = rows[first:]                              # applications often have a title or answers above the table
    header = [h.strip().lower() for h in rows[0]]
    col = {}
    for key, names in ALIASES.items():
        for n in names:
            if n in header:
                col[key] = header.index(n); break
    for need in ("account", "description", "requested"):
        if need not in col:
            raise ValueError(f"missing a column for {need!r}; found {rows[0]}")
    res = AppImport()

    def get(r, k):
        return r[col[k]].strip() if k in col and col[k] < len(r) else ""

    for n, r in enumerate(rows[1:], start=first + 2):
        if not any(c.strip() for c in r) or get(r, "account").lower().startswith("total"):
            continue
        try:
            req = _cents(get(r, "requested"))
            if req is None or req <= 0:
                raise ValueError("requested amount missing or not positive")
            cur = conn.execute(
                "INSERT OR IGNORE INTO grant_lines (account_id, cycle, account_code, description, event, "
                "requested_cents, recommended_cents, approved_cents) VALUES (?,?,?,?,?,?,?,?)",
                (account_id, cycle, account_code(get(r, "account")), get(r, "description"), get(r, "event"),
                 req, _cents(get(r, "recommended")), _cents(get(r, "approved"))))
            res.added += cur.rowcount
            res.duplicates += 1 - cur.rowcount
        except ValueError as e:
            res.errors.append(f"row {n}: {e}")
    conn.commit()
    return res


class AccountHistory(BaseModel):
    account_code: str
    lines: int
    requested_cents: int
    approved_cents: int
    funded_share: float          # approved / requested, 0..1
    lines_fully_funded: int
    lines_unfunded: int


def decision_history(conn, account_id: int, cycle: Optional[str] = None) -> list[AccountHistory]:
    """Per funder account: how much was asked, how much was paid, and how many lines were cut entirely.
    Only lines with a decision (approved amount present) count. This is evidence, not a prediction:
    one cycle is a small sample and the funder's rules and budget change."""
    q = ("SELECT account_code, COUNT(*) n, SUM(requested_cents) req, SUM(approved_cents) app, "
         "SUM(approved_cents >= requested_cents) n_full, SUM(approved_cents = 0) n_zero "
         "FROM grant_lines WHERE account_id=? AND approved_cents IS NOT NULL")
    args: list = [account_id]
    if cycle:
        q += " AND cycle=?"; args.append(cycle)
    out = []
    for r in conn.execute(q + " GROUP BY account_code ORDER BY account_code", args):
        out.append(AccountHistory(account_code=r["account_code"], lines=r["n"], requested_cents=r["req"],
                                  approved_cents=r["app"], funded_share=round(r["app"] / r["req"], 3),
                                  lines_fully_funded=r["n_full"], lines_unfunded=r["n_zero"]))
    return out

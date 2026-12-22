"""A person's own changes to a finished draft: change, add or drop a line, vouch for a line, explain an increase.

A person's line goes through the same rule checks as an agent's. The differences:
  - they may go over the yearly ceiling. The draft then can't be approved until they write a justification or bring it back down,
    because the funder reviews increases case by case
  - nobody has to search for the coded rules that apply: code attaches them, word for word
  - where no rule is known, the person can confirm the line themselves, and their name is kept with it
Lines are still never overwritten. Every change is a new row pointing at the one it replaces.
"""
import json
from typing import Optional

from pydantic import BaseModel, Field

from .agent import ToolError
from .budgeter import BudgetToolbox, current_lines
from .policy import Basis, BudgetCheck, BudgetLine, Policy, account_code, check_budget, governing_rules
from .research import as_budget_line, coverage_gaps

EDITABLE = ("ready_for_review", "needs_attention", "incomplete")
# Findings about the whole request, or about research that was still missing. They are recomputed after every change, so the page
# shows the live answer (`problems`, `unsettled`) and hides the notes the agents' run left behind.
LIVE_FINDINGS = ("below_annual_minimum", "above_annual_maximum", "yoy_cap", "yoy_cap_justified", "uncited_rule")


class LineIn(BaseModel):
    account: str = Field(min_length=1, max_length=60)
    description: str = Field(min_length=1, max_length=240)
    event: str = Field(default="", max_length=120)
    amount_cents: int = Field(gt=0, le=1_000_000_000)
    basis: Optional[Basis] = None
    open_to_all: Optional[bool] = None


class _Desk(BudgetToolbox):
    """The toolbox's checks, for a person. No agent run is involved, so run_id is empty."""

    def __init__(self, conn, account_id: int, draft_id: int, policy: Policy):
        super().__init__(conn, account_id, draft_id, policy, None, "accountant")
        d = conn.execute("SELECT status FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()
        if d["status"] not in EDITABLE:
            raise ToolError(f"this draft is {d['status'].replace('_', ' ')}, so it can't be changed")
        self.ceiling = None                     # not enforced line by line for a person; _recheck looks at the whole request

    def save(self, a: LineIn, person: str, old=None) -> int:
        line = BudgetLine(account=account_code(a.account), description=a.description.strip(), event=a.event.strip(),
                          amount_cents=a.amount_cents, basis=a.basis, open_to_all=a.open_to_all)
        evidence = json.loads(old["evidence_json"]) if old else {"txns": [], "grant_lines": []}
        lid = self._store_line(line, evidence, "", old["id"] if old else None)
        self._mark(lid, person, "changed" if old else "added")
        if old and old["account_code"] == line.account:
            self.conn.execute("INSERT INTO rule_citations (draft_id, line_id, kind, chunk_id, source, quote, why) "
                              "SELECT draft_id, ?, kind, chunk_id, source, quote, why FROM rule_citations WHERE line_id=? AND kind='citation'", (lid, old["id"]))
        rules = {r.id: r for r in self.policy.rules}
        for rid in governing_rules(self.policy, line):
            self.conn.execute("INSERT OR IGNORE INTO rule_citations (draft_id, line_id, kind, chunk_id, source, quote, why) VALUES (?,?,'citation',?,?,?,?)",
                              (self.draft_id, lid, f"rule:{rid}", rules[rid].source, rules[rid].message, "Attached by code: this rule applies to the line."))
        return lid

    def _mark(self, line_id: int, person: str, action: str) -> None:
        self.conn.execute("INSERT INTO line_edits (line_id, person, action) VALUES (?,?,?)", (line_id, person, action))

    def drop(self, line_id: int, person: str, reason: str) -> None:
        old = self._line(line_id)
        lid = self.conn.execute(
            "INSERT INTO draft_lines (draft_id, account_code, description, event, amount_cents, evidence_json, rationale, status, replaces_id) "
            "VALUES (?,?,?,?,?,?,?,'dropped',?)", (self.draft_id, old["account_code"], old["description"], old["event"], old["amount_cents"],
                                                   old["evidence_json"], reason or "no reason given", old["id"])).lastrowid
        self._mark(lid, person, "dropped")


def _apply(conn, account_id: int, draft_id: int, policy: Policy, change) -> None:
    """All or nothing: a refused change leaves the draft, and its status, exactly as they were."""
    try:
        change(_Desk(conn, account_id, draft_id, policy))
        _recheck(conn, draft_id, policy)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def add_line(conn, account_id, draft_id, policy, line: LineIn, person: str) -> None:
    _apply(conn, account_id, draft_id, policy, lambda d: d.save(line, person))


def change_line(conn, account_id, draft_id, policy, line_id: int, line: LineIn, person: str) -> None:
    _apply(conn, account_id, draft_id, policy, lambda d: d.save(line, person, d._line(line_id)))


def drop_line(conn, account_id, draft_id, policy, line_id: int, person: str, reason: str = "") -> None:
    _apply(conn, account_id, draft_id, policy, lambda d: d.drop(line_id, person, reason))


def confirm_line(conn, account_id, draft_id, policy, line_id: int, person: str) -> None:
    _apply(conn, account_id, draft_id, policy, lambda d: conn.execute(
        "INSERT OR IGNORE INTO line_confirmations (line_id, person) VALUES (?,?)", (d._line(line_id)["id"], person)))


def set_justification(conn, account_id, draft_id, policy, text: str) -> None:
    _apply(conn, account_id, draft_id, policy, lambda d: conn.execute(
        "UPDATE budget_drafts SET justification=? WHERE id=?", (text.strip()[:2000], draft_id)))


# ---- where the draft stands ----------------------------------------------------------------------------

def confirmed(conn, draft_id: int) -> dict[int, str]:
    return {r["line_id"]: r["person"] for r in conn.execute(
        "SELECT c.line_id, c.person FROM line_confirmations c JOIN draft_lines l ON l.id=c.line_id WHERE l.draft_id=?", (draft_id,))}


def whole_check(conn, draft_id: int, policy: Policy) -> BudgetCheck:
    d = conn.execute("SELECT prior_award_cents, justification FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()
    return check_budget(policy, [as_budget_line(r) for r in current_lines(conn, draft_id)], d["prior_award_cents"], d["justification"])


def unsettled(conn, draft_id: int, policy: Policy) -> set[int]:
    """Lines whose rules nobody has found and no person has vouched for."""
    return {g["line_id"] for g in coverage_gaps(conn, draft_id, policy)} - set(confirmed(conn, draft_id))


def _recheck(conn, draft_id: int, policy: Policy) -> None:
    ids = {r["id"] for r in current_lines(conn, draft_id)}
    was = conn.execute("SELECT status FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()["status"]
    if was == "incomplete" and not (ids and ids <= set(confirmed(conn, draft_id))):
        return                          # some agent never finished, so a person has to vouch for every line instead
    good = ids and whole_check(conn, draft_id, policy).ok and not unsettled(conn, draft_id, policy)
    status = "ready_for_review" if good else "incomplete" if was == "incomplete" else "needs_attention"
    conn.execute("UPDATE budget_drafts SET status=? WHERE id=?", (status, draft_id))

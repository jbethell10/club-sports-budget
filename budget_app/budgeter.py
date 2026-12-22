"""Budget builder: three agents and a code orchestrator.

  Accountant  drafts the funding request from past spending and the last application (with the funder's decisions).
  Policy      judges how likely the funder is to pay each line, against what it actually funded before.
  Skeptic     tries to find reasons a line will be cut. It never sees the Accountant's reasoning.
  Orchestrator (plain code, no model): runs them in order, enforces hard caps, then asks the Accountant to
              revise once if the Skeptic or the history check found something. Code makes the final call.

Trust boundary (what to say in an interview):
  - Models only write rows into a draft. A draft is never applied to anything; humans review it.
  - Every line is checked by policy.check_line before it is stored. A line that breaks a published rule,
    does the wrong arithmetic, cites evidence that doesn't exist (or belongs to another club), or pushes the
    total past the funder's ceiling is rejected with an error the model can read and fix.
  - An objection of a *verified* type (precedent_unfunded, exceeds_precedent) is stored only if code finds the
    cited past application lines and confirms they are similar and were decided that way. The Policy agent's
    likelihood is stored next to a history check that code computes; disagreements are flagged.
  - Free text (rationales, notes, "other" objections) is shown to humans labeled as unverified.
"""
import csv
import io
import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from .agent import Model, SearchIn, ToolError, Toolbox, cost_usd, tool_loop
from .application import decision_history
from .ledger import CURRENT_LABELS, NotFound
from .spend import spend_by_season
from .policy import Basis, BudgetLine, Policy, account_code, ceiling_for, check_budget, check_line, usd

PROMPT_VERSION = "b6"   # b6: spending per year and funder account; no past application is possible. b5: use the rule's own basis unit. b4: no invented facts in descriptions; revision also after unverified objections. b3: precedent_unfunded must be the closest match (found on real data). b2: b2: tool schemas state the length limits (after run 2 showed 3 avoidable tool errors)
MAX_LINES = 60

# ---- prompts ---------------------------------------------------------------------------------------

ACCOUNTANT_PROMPT = """You are the Accountant for a student organization's financial officer. You draft next cycle's
funding request from (a) the last application, including what the funder decided on every line, and (b) what the
organization actually spent. You never change records; you only add lines to a draft that people will review.

How to work:
1. Read first: grant_history, spending_summary, policy_rules for the accounts you plan to use.
2. Add one line per request with propose_line: account code, a description of at most 240 characters, an event
   name, the amount in cents, and for anything priced per unit a basis (units x unit price in cents). When policy_rules
   gives a basis_unit for this kind of cost, use exactly that word as the basis unit so code can check the cap.
3. Cite evidence on every line: ledger transaction ids and/or past application line ids. Only a genuinely new
   line may cite nothing, and then it must set is_new=true and say why.
4. Ask only for predictable expenses. The funder cut some past lines to zero; do not resubmit a cut line unless
   something changed, and say what changed.
5. Stay under the ceiling. The tool tells you the headroom. Prefer lines the funder paid for before. If there is no past
   application, build the request from the latest full year of spending, and leave out anything the funder's rules exclude.
6. Code checks every line against the funder's published rules and rejects lines that break them. Read the error
   and fix the line. Never state a dollar figure from memory; cite ids.
7. A line's description is text the officer may submit. Do not state facts about the organization that your evidence does
   not show: storage arrangements, who can attend, that items are reusable, that a quote or receipt is attached. For a line
   the funder paid, keep last year's wording (it passed review, and it kept any itemization). Code flags claims it cannot
   verify for the humans, so inventing one only creates work for them.
In a revision pass you are shown objections and checks on your lines. Objections marked verified were recomputed
by code from the funder's real past decisions. Revise or drop lines accordingly, or leave a line alone if the
objection does not apply (say why in your note)."""

POLICY_PROMPT = """You assess a draft funding request for a student organization. For every line in the draft, call
assess_line with how likely the funder is to pay it (high, medium, low) and what to do (keep, reduce,
move_to_other_funding, drop). Base it on the funder's own past decisions (grant_history) and its published rules
(policy_rules), and cite the past application line ids you relied on. Code recomputes how similar past lines were
decided and flags you if you contradict that record, so cite what you actually saw. You do not edit the draft."""

SKEPTIC_PROMPT = """You are the Skeptic. You review a draft funding request and try to find reasons each line will be
cut or is wrong. You do not see the Accountant's reasoning on purpose: judge the line on its own. Use
grant_history to look for similar past lines that were cut or paid less, then call raise_objection with the
past application line ids you rely on. Code verifies precedent_unfunded, exceeds_precedent and account_unfunded claims and rejects
them if the cited lines do not support them, so cite real ones. account_unfunded (no evidence ids needed) is accepted only if the funder cut every past line in that account to $0. Use type 'other' only for a concern you cannot
back with a past line; it is shown as unverified. If you find nothing wrong with a line, call no_objection and say
what you checked. Be specific. Do not pad. You cannot approve, reject or edit anything."""

# ---- tool schemas ----------------------------------------------------------------------------------


def _tool(name, desc, props, required):
    return {"name": name, "description": desc, "input_schema": {"type": "object", "properties": props, "required": required}}


_IDS = {"type": "array", "items": {"type": "integer"}}
_BASIS = {"type": "object", "properties": {"unit": {"type": "string"}, "units": {"type": "integer"},
                                           "unit_cents": {"type": "integer"}}, "required": ["unit", "units", "unit_cents"]}
ALL_TOOLS = {t["name"]: t for t in [
    _tool("grant_history", "Past application lines with what was requested and approved (cents), plus per-account totals.", {}, []),
    _tool("spending_summary", "Actual ledger totals by category over every year on record, with example transaction ids you can cite, and what was "
          "spent in each academic year. Base next year's amounts on one year, not on the total.", {}, []),
    _tool("search_ledger", "Search ledger transactions by words in description or counterparty.",
          {"query": {"type": "string", "minLength": 2, "maxLength": 100}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, ["query"]),
    _tool("policy_rules", "The funder's rules for one account code.", {"account": {"type": "string"}}, ["account"]),
    _tool("list_draft_lines", "The current draft lines with the checks and notes on them.", {}, []),
    _tool("propose_line", "Add one line to the draft. Rejected with an error if it breaks a rule or cites bad evidence.",
          {"account": {"type": "string"}, "description": {"type": "string", "maxLength": 240}, "event": {"type": "string", "maxLength": 120},
           "amount_cents": {"type": "integer"}, "basis": _BASIS, "open_to_all": {"type": "boolean"},
           "evidence_txn_ids": _IDS, "evidence_grant_line_ids": _IDS, "is_new": {"type": "boolean"},
           "rationale": {"type": "string", "maxLength": 500}},
          ["account", "description", "event", "amount_cents", "rationale"]),
    _tool("revise_line", "Replace a draft line with a corrected version.",
          {"line_id": {"type": "integer"}, "amount_cents": {"type": "integer"}, "description": {"type": "string", "maxLength": 240},
           "basis": _BASIS, "rationale": {"type": "string", "maxLength": 500}}, ["line_id", "amount_cents", "rationale"]),
    _tool("drop_line", "Remove a line from the draft.", {"line_id": {"type": "integer"}, "reason": {"type": "string", "maxLength": 500}},
          ["line_id", "reason"]),
    _tool("assess_line", "Record how likely the funder is to pay a line.",
          {"line_id": {"type": "integer"}, "likelihood": {"type": "string", "enum": ["high", "medium", "low"]},
           "suggestion": {"type": "string", "enum": ["keep", "reduce", "move_to_other_funding", "drop"]},
           "evidence_grant_line_ids": _IDS, "note": {"type": "string", "maxLength": 500}},
          ["line_id", "likelihood", "suggestion", "evidence_grant_line_ids", "note"]),
    _tool("raise_objection", "Object to a line. precedent_unfunded, exceeds_precedent and account_unfunded are verified by code.",
          {"line_id": {"type": "integer"},
           "objection_type": {"type": "string", "enum": ["precedent_unfunded", "exceeds_precedent", "account_unfunded", "other"]},
           "evidence_grant_line_ids": _IDS, "argument": {"type": "string", "maxLength": 500}},
          ["line_id", "objection_type", "evidence_grant_line_ids", "argument"]),
    _tool("no_objection", "Record that you checked a line and found nothing wrong.",
          {"line_id": {"type": "integer"}, "checked": {"type": "string", "maxLength": 300}}, ["line_id", "checked"]),
]}
READS = ["grant_history", "spending_summary", "search_ledger", "policy_rules", "list_draft_lines"]
ROLE_TOOLS = {
    "accountant": READS + ["propose_line", "revise_line", "drop_line"],
    "policy": ["grant_history", "policy_rules", "list_draft_lines", "assess_line"],
    "skeptic": ["grant_history", "search_ledger", "policy_rules", "list_draft_lines", "raise_objection", "no_objection"],
}


def tool_specs(role: str) -> list[dict]:
    return [ALL_TOOLS[n] for n in ROLE_TOOLS[role]]


# ---- tool inputs -----------------------------------------------------------------------------------

class NoArgs(BaseModel):
    pass


class RulesIn(BaseModel):
    account: str = Field(min_length=1, max_length=40)


class ProposeLineIn(BaseModel):
    account: str = Field(min_length=1, max_length=60)
    description: str = Field(min_length=1, max_length=240)
    event: str = Field(default="", max_length=120)
    amount_cents: int = Field(gt=0, le=1_000_000_000)
    basis: Optional[Basis] = None
    open_to_all: Optional[bool] = None
    evidence_txn_ids: list[int] = Field(default_factory=list, max_length=15)
    evidence_grant_line_ids: list[int] = Field(default_factory=list, max_length=15)
    is_new: bool = False
    rationale: str = Field(min_length=1, max_length=500)


class ReviseLineIn(BaseModel):
    line_id: int
    amount_cents: int = Field(gt=0, le=1_000_000_000)
    description: Optional[str] = Field(default=None, min_length=1, max_length=240)
    basis: Optional[Basis] = None
    rationale: str = Field(min_length=1, max_length=500)


class DropLineIn(BaseModel):
    line_id: int
    reason: str = Field(min_length=1, max_length=500)


class AssessIn(BaseModel):
    line_id: int
    likelihood: Literal["high", "medium", "low"]
    suggestion: Literal["keep", "reduce", "move_to_other_funding", "drop"]
    evidence_grant_line_ids: list[int] = Field(default_factory=list, max_length=15)
    note: str = Field(min_length=1, max_length=500)


class ObjectIn(BaseModel):
    line_id: int
    objection_type: Literal["precedent_unfunded", "exceeds_precedent", "account_unfunded", "other"]
    evidence_grant_line_ids: list[int] = Field(default_factory=list, max_length=15)
    argument: str = Field(min_length=1, max_length=500)


class NoObjIn(BaseModel):
    line_id: int
    checked: str = Field(min_length=1, max_length=300)


# ---- similarity (documented, so "verified" has a precise meaning) -----------------------------------

_STOP = {"with", "from", "that", "this", "event", "food", "social", "game", "games", "fees", "fee", "payment", "service",
         "annual", "season", "students", "student", "full", "year", "critical", "replacements"}


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{4,}", s.lower())) - _STOP


def overlap(desc_a: str, event_a: str, desc_b: str, event_b: str) -> int:
    """How many significant words two lines share (description plus event name)."""
    return len(_words(f"{desc_a} {event_a}") & _words(f"{desc_b} {event_b}"))


def similar(desc_a: str, event_a: str, desc_b: str, event_b: str) -> bool:
    """Two lines are 'similar' if they share at least two significant words in description plus event name."""
    return overlap(desc_a, event_a, desc_b, event_b) >= 2


CURRENT = ("SELECT * FROM draft_lines WHERE draft_id=? AND status='active' AND id NOT IN "
           "(SELECT replaces_id FROM draft_lines WHERE draft_id=? AND replaces_id IS NOT NULL) ORDER BY id")


def current_lines(conn, draft_id: int) -> list:
    return conn.execute(CURRENT, (draft_id, draft_id)).fetchall()


# ---- the toolbox -----------------------------------------------------------------------------------

class BudgetToolbox:
    """Everything one agent can touch for one draft. Scoped to one account; role decides which tools exist."""

    def __init__(self, conn, account_id: int, draft_id: int, policy: Policy, run_id: int, role: str):
        self.conn, self.account_id, self.draft_id, self.policy, self.run_id, self.role = conn, account_id, draft_id, policy, run_id, role
        self.reader = Toolbox(conn, account_id, [], run_id)
        d = conn.execute("SELECT * FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)).fetchone()
        if not d:
            raise NotFound(f"draft {draft_id}")
        self.ceiling = d["ceiling_cents"]

    # -- reads -----------------------------------------------------------------------------------------
    def grant_history(self, _: NoArgs) -> dict:
        lines = [dict(r) for r in self.conn.execute(
            "SELECT id, cycle, account_code, description, event, requested_cents, recommended_cents, approved_cents "
            "FROM grant_lines WHERE account_id=? ORDER BY id LIMIT 120", (self.account_id,))]
        return {"by_account": [h.model_dump() for h in decision_history(self.conn, self.account_id)], "lines": lines}

    def spending_summary(self, _: NoArgs) -> dict:
        q = (f"SELECT COALESCE(c.name,'(uncategorized)') AS category, SUM(t.amount_cents) AS total_cents, COUNT(*) AS n, "
             f"GROUP_CONCAT(t.id) AS ids FROM transactions t LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id=t.id "
             f"LEFT JOIN categories c ON c.id=cl.category_id WHERE t.account_id=? GROUP BY 1 ORDER BY total_cents")
        return {"categories": [{"category": r["category"], "total_cents": r["total_cents"], "transactions": r["n"],
                                "example_txn_ids": [int(i) for i in r["ids"].split(",")[:5]]}
                               for r in self.conn.execute(q, (self.account_id,))],
                "spent_cents_by_academic_year_and_account": spend_by_season(self.conn, self.account_id)}

    def search_ledger(self, a: SearchIn) -> dict:
        return self.reader.search_ledger(a)

    def policy_rules(self, a: RulesIn) -> dict:
        code = account_code(a.account)
        if code not in self.policy.accounts:
            raise ToolError(f"unknown account {code}; valid: {sorted(self.policy.accounts)}")
        rules = [{"id": r.id, "severity": r.severity, "message": r.message, "source": r.source,
                  **({"basis_unit": r.unit, "max_cents_per_unit": r.max_cents} if r.type == "unit_cap" else {})}
                 for r in self.policy.rules if "*" in r.accounts or code in r.accounts]
        g = self.policy.grant
        return {"account": code, "name": self.policy.accounts[code], "rules": rules,
                "grant": {"min_request_cents": g.min_request_cents, "max_yoy_increase_pct": g.max_yoy_increase_pct,
                          "description_max_chars": g.description_max_chars}}

    def list_draft_lines(self, _: NoArgs) -> dict:
        out = []
        for ln in current_lines(self.conn, self.draft_id):
            d = {"line_id": ln["id"], "account": ln["account_code"], "description": ln["description"], "event": ln["event"],
                 "amount_cents": ln["amount_cents"], "basis": json.loads(ln["basis_json"]) if ln["basis_json"] else None,
                 "open_to_all": None if ln["open_to_all"] is None else bool(ln["open_to_all"]),
                 "notes": [] if self.role == "skeptic" else self._notes(ln["id"])}
            if self.role != "skeptic":                          # the Skeptic judges the line, not the Accountant's story
                d["rationale"] = ln["rationale"]
            out.append(d)
        total = sum(x["amount_cents"] for x in out)
        return {"lines": out, "total_cents": total, "ceiling_cents": self.ceiling,
                "headroom_cents": None if self.ceiling is None else self.ceiling - total}

    def _notes(self, line_id: int) -> list[dict]:
        return [{"author": r["author"], "kind": r["kind"], "severity": r["severity"], "rule": r["rule_id"],
                 "verified": bool(r["verified"]), "text": r["text"], "data": json.loads(r["data_json"])}
                for r in self.conn.execute("SELECT * FROM line_notes WHERE line_id=? ORDER BY id", (line_id,))]

    # -- helpers ---------------------------------------------------------------------------------------
    def _total(self, excluding: Optional[int] = None) -> int:
        return sum(r["amount_cents"] for r in current_lines(self.conn, self.draft_id) if r["id"] != excluding)

    def _line(self, line_id: int):
        for r in current_lines(self.conn, self.draft_id):
            if r["id"] == line_id:
                return r
        raise ToolError(f"line {line_id} is not a current line in this draft")

    def _txns(self, ids: list[int]) -> list[int]:
        ids = list(dict.fromkeys(ids))
        for i in ids:
            if not self.conn.execute("SELECT 1 FROM transactions WHERE id=? AND account_id=?", (i, self.account_id)).fetchone():
                raise ToolError(f"transaction {i} does not exist")
        return ids

    def _glines(self, ids: list[int]) -> list[dict]:
        out = []
        for i in dict.fromkeys(ids):
            r = self.conn.execute("SELECT * FROM grant_lines WHERE id=? AND account_id=?", (i, self.account_id)).fetchone()
            if not r:
                raise ToolError(f"past application line {i} does not exist")
            out.append(dict(r))
        return out

    def _note(self, line_id, author, kind, text, severity=None, rule_id="", verified=0, evidence=None, data=None):
        self.conn.execute(
            "INSERT INTO line_notes (draft_id, line_id, author, kind, severity, rule_id, verified, evidence_json, data_json, text, run_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.draft_id, line_id, author, kind, severity, rule_id, verified, json.dumps(evidence or []),
             json.dumps(data or {}), text[:500], self.run_id))

    def _store_line(self, line: BudgetLine, evidence: dict, rationale: str, replaces: Optional[int], index_of: Optional[int] = None) -> int:
        findings = check_line(self.policy, line)
        errors = [f for f in findings if f.severity == "error"]
        if errors:
            raise ToolError("; ".join(f"[{f.rule_id}] {f.message}" for f in errors))
        total = self._total(excluding=replaces) + line.amount_cents
        if self.ceiling is not None and total > self.ceiling:
            raise ToolError(f"would exceed the ceiling: total would be {total} cents ({usd(total)}), ceiling {self.ceiling} ({usd(self.ceiling)}), "
                            f"headroom {self.ceiling - self._total(excluding=replaces)} cents")
        dup = [r for r in current_lines(self.conn, self.draft_id) if r["id"] != replaces and r["account_code"] == line.account
               and r["description"] == line.description and r["event"] == line.event]
        if dup:
            raise ToolError(f"that line is already in the draft (line {dup[0]['id']})")
        if len(current_lines(self.conn, self.draft_id)) >= MAX_LINES and replaces is None:
            raise ToolError(f"draft is limited to {MAX_LINES} lines")
        lid = self.conn.execute(
            "INSERT INTO draft_lines (draft_id, account_code, description, event, amount_cents, basis_json, open_to_all, "
            "evidence_json, rationale, replaces_id, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.draft_id, line.account, line.description, line.event, line.amount_cents,
             line.basis.model_dump_json() if line.basis else None,
             None if line.open_to_all is None else int(line.open_to_all), json.dumps(evidence), rationale[:500],
             replaces, self.run_id)).lastrowid
        for f in findings:
            self._note(lid, "code", "finding", f.message, f.severity, f.rule_id, 1, data={"source": f.source})
        if not evidence["txns"] and not evidence["grant_lines"]:
            self._note(lid, "code", "finding", "No evidence cited: a new line with no ledger or application history behind it.",
                       "warning", "no_history", 1)
        return lid

    # -- Accountant writes -----------------------------------------------------------------------------
    def propose_line(self, a: ProposeLineIn) -> dict:
        txns, gls = self._txns(a.evidence_txn_ids), self._glines(a.evidence_grant_line_ids)
        if not (txns or gls) and not a.is_new:
            raise ToolError("cite at least one ledger transaction or past application line, or set is_new=true for a genuinely new line")
        line = BudgetLine(account=account_code(a.account), description=a.description, event=a.event,
                          amount_cents=a.amount_cents, basis=a.basis, open_to_all=a.open_to_all)
        lid = self._store_line(line, {"txns": txns, "grant_lines": [g["id"] for g in gls]}, a.rationale, None)
        total = self._total()
        return {"line_id": lid, "total_cents": total, "headroom_cents": None if self.ceiling is None else self.ceiling - total}

    def revise_line(self, a: ReviseLineIn) -> dict:
        old = self._line(a.line_id)
        basis = a.basis if a.basis else (Basis.model_validate_json(old["basis_json"]) if old["basis_json"] else None)
        line = BudgetLine(account=old["account_code"], description=a.description or old["description"], event=old["event"],
                          amount_cents=a.amount_cents, basis=basis,
                          open_to_all=None if old["open_to_all"] is None else bool(old["open_to_all"]))
        lid = self._store_line(line, json.loads(old["evidence_json"]), a.rationale, old["id"])
        self._note(lid, "accountant", "revision", f"revised from line {old['id']}: {a.rationale}")
        total = self._total()
        return {"line_id": lid, "total_cents": total, "headroom_cents": None if self.ceiling is None else self.ceiling - total}

    def drop_line(self, a: DropLineIn) -> dict:
        old = self._line(a.line_id)
        lid = self.conn.execute(
            "INSERT INTO draft_lines (draft_id, account_code, description, event, amount_cents, evidence_json, rationale, status, replaces_id, run_id) "
            "VALUES (?,?,?,?,?,?,?,'dropped',?,?)",
            (self.draft_id, old["account_code"], old["description"], old["event"], old["amount_cents"], old["evidence_json"],
             a.reason[:500], old["id"], self.run_id)).lastrowid
        self._note(lid, "accountant", "revision", f"dropped line {old['id']}: {a.reason}")
        return {"dropped": old["id"], "total_cents": self._total()}

    # -- Policy write ----------------------------------------------------------------------------------
    def _past_decisions(self, ln) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM grant_lines WHERE account_id=? AND account_code=? AND approved_cents IS NOT NULL",
                                 (self.account_id, ln["account_code"])).fetchall()
        return [dict(r) for r in rows if similar(ln["description"], ln["event"], r["description"], r["event"])]

    def assess_line(self, a: AssessIn) -> dict:
        ln = self._line(a.line_id)
        cited = self._glines(a.evidence_grant_line_ids)
        sim = self._past_decisions(ln)
        funded = sum(1 for s in sim if s["approved_cents"] > 0)
        stats = {"similar_past_lines": len(sim), "funded": funded, "cut_to_zero": len(sim) - funded,
                 "similar_ids": [s["id"] for s in sim]}
        self._note(ln["id"], "policy", "history_check", f"{len(sim)} similar past line(s): {funded} funded, {len(sim) - funded} cut to $0 "
                   "(computed by code; similar = at least two shared significant words)", None, "history_stats", 1,
                   [s["id"] for s in sim], stats)
        self._note(ln["id"], "policy", "assessment", f"likelihood {a.likelihood}, suggestion {a.suggestion}: {a.note}", None, "", 0,
                   [g["id"] for g in cited], {"likelihood": a.likelihood, "suggestion": a.suggestion})
        contradiction = (a.likelihood == "high" and sim and funded == 0) or (a.likelihood == "low" and sim and funded == len(sim))
        if contradiction:
            self._note(ln["id"], "policy", "finding", f"Policy agent said {a.likelihood} likelihood, but the funder's record on "
                       f"similar lines is {funded} funded / {len(sim) - funded} cut.", "warning", "contradicts_history", 1,
                       [s["id"] for s in sim], stats)
        return {"recorded": True, "history_contradiction": bool(contradiction)}

    # -- Skeptic writes --------------------------------------------------------------------------------
    def raise_objection(self, a: ObjectIn) -> dict:
        ln = self._line(a.line_id)
        existing = self.conn.execute("SELECT COUNT(*) FROM line_notes WHERE line_id=? AND kind='objection'", (ln["id"],)).fetchone()[0]
        if existing >= 3:
            raise ToolError("that line already has 3 objections")
        if self.conn.execute("SELECT 1 FROM line_notes WHERE line_id=? AND kind='no_objection'", (ln["id"],)).fetchone():
            raise ToolError("you already recorded no_objection for that line")
        cited = self._glines(a.evidence_grant_line_ids)
        verified, data = 0, {}
        if a.objection_type == "account_unfunded":
            h = {x.account_code: x for x in decision_history(self.conn, self.account_id)}.get(ln["account_code"])
            if not h or h.lines < 2 or h.approved_cents > 0:
                raise ToolError("account_unfunded needs an account where at least 2 past lines were decided and every one was cut to $0; "
                                "that is not true of this line's account")
            cited, verified = [], 1
            data = {"account": h.account_code, "past_lines": h.lines, "requested_cents": h.requested_cents, "approved_cents": 0}
        elif a.objection_type in ("precedent_unfunded", "exceeds_precedent"):
            good = [g for g in cited if g["account_code"] == ln["account_code"] and g["approved_cents"] is not None
                    and similar(ln["description"], ln["event"], g["description"], g["event"])]
            if a.objection_type == "precedent_unfunded":
                # A cut line is only precedent if it is the closest match: when a similar line the funder PAID matches
                # this line as closely or more closely, the precedent is mixed and the objection is refused.
                paid = max((overlap(ln["description"], ln["event"], r["description"], r["event"])
                            for r in self._past_decisions(ln) if r["approved_cents"] > 0), default=0)
                good = [g for g in good if g["approved_cents"] == 0
                        and overlap(ln["description"], ln["event"], g["description"], g["event"]) > paid]
            else:
                good = [g for g in good if 0 < g["approved_cents"] < ln["amount_cents"]]
            if not good:
                raise ToolError(f"no cited past line supports {a.objection_type}: it must be in the same account, similar to this "
                                f"line, and " + ("cut to $0, and match this line more closely than any line the funder paid"
                                                 if a.objection_type == "precedent_unfunded" else
                                                 "approved for less than this line asks") + ". Cite real ones or use type 'other'.")
            cited, verified = good, 1
        if self.conn.execute("SELECT 1 FROM line_notes WHERE line_id=? AND kind='objection' AND rule_id=? AND verified=?",
                             (ln["id"], a.objection_type, verified)).fetchone():
            raise ToolError(f"that line already has a {a.objection_type} objection")
        self._note(ln["id"], "skeptic", "objection", a.argument, None, a.objection_type, verified, [g["id"] for g in cited], data)
        return {"recorded": True, "verified": bool(verified)}

    def no_objection(self, a: NoObjIn) -> dict:
        ln = self._line(a.line_id)
        if self.conn.execute("SELECT 1 FROM line_notes WHERE line_id=? AND kind='objection'", (ln["id"],)).fetchone():
            raise ToolError("that line already has an objection")
        self._note(ln["id"], "skeptic", "no_objection", a.checked)
        return {"recorded": True}

    # -- dispatch --------------------------------------------------------------------------------------
    def specs(self) -> dict:
        every = {"grant_history": (NoArgs, self.grant_history), "spending_summary": (NoArgs, self.spending_summary),
                 "search_ledger": (SearchIn, self.search_ledger), "policy_rules": (RulesIn, self.policy_rules),
                 "list_draft_lines": (NoArgs, self.list_draft_lines), "propose_line": (ProposeLineIn, self.propose_line),
                 "revise_line": (ReviseLineIn, self.revise_line), "drop_line": (DropLineIn, self.drop_line),
                 "assess_line": (AssessIn, self.assess_line), "raise_objection": (ObjectIn, self.raise_objection),
                 "no_objection": (NoObjIn, self.no_objection)}
        return {n: every[n] for n in ROLE_TOOLS[self.role]}

    def call(self, name: str, raw_input: Any) -> tuple[dict, bool]:
        spec = self.specs()
        if name not in spec:
            return {"error": f"unknown tool {name!r}"}, True
        model, fn = spec[name]
        try:
            return fn(model.model_validate(raw_input if raw_input is not None else {})), False
        except ValidationError as e:
            return {"error": "invalid input: " + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())}, True
        except (ToolError, NotFound) as e:
            return {"error": str(e)}, True


# ---- the orchestrator (plain code) -----------------------------------------------------------------

class BuildResult(BaseModel):
    draft_id: int
    status: str                      # ready_for_review | needs_attention | incomplete
    total_cents: int
    ceiling_cents: Optional[int]
    lines: int
    errors: int
    verified_objections: int
    cost_usd: float
    run_statuses: dict[str, str]


def create_draft(conn, account_id: int, cycle: str, policy: Policy, prior_award_cents: Optional[int],
                 justification: str = "") -> int:
    ceiling = ceiling_for(policy, prior_award_cents)
    cur = conn.execute("INSERT INTO budget_drafts (account_id, cycle, policy_id, prior_award_cents, ceiling_cents, justification) "
                       "VALUES (?,?,?,?,?,?)", (account_id, cycle, policy.id, prior_award_cents, ceiling, justification[:500]))
    conn.commit()
    return cur.lastrowid


def _context(phase: str, conn, draft_id: int, policy: Policy, extra: dict) -> str:
    d = conn.execute("SELECT * FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()
    return json.dumps({"phase": phase, "cycle": d["cycle"], "funder": policy.name, "accounts": policy.accounts,
                       "prior_award_cents": d["prior_award_cents"], "ceiling_cents": d["ceiling_cents"],
                       "min_request_cents": policy.grant.min_request_cents, "max_request_cents": policy.grant.max_request_cents, **extra})


def _run(conn, account_id, draft_id, policy, model: Model, role: str, system: str, first: str, spent: float,
         max_turns: int, max_usd: float, make_toolbox=None):
    """One agent, one stage. `make_toolbox(run_id)` lets graph.py hand the agent extra tools (rule search); by default
    it gets the plain toolbox for its role."""
    run_id = conn.execute("INSERT INTO agent_runs (account_id, model, label) VALUES (?,?,?)",
                          (account_id, model.name, f"{role}:draft{draft_id}")).lastrowid
    conn.commit()
    tb = make_toolbox(run_id) if make_toolbox else BudgetToolbox(conn, account_id, draft_id, policy, run_id, role)
    specs = tb.tool_specs() if make_toolbox else tool_specs(role)
    status, turns, errors, _, new_spent = tool_loop(conn, model, system, specs, tb, first, run_id, 0, spent, max_turns, max_usd)
    conn.execute("UPDATE agent_runs SET status=?, turns=?, cost_usd=? WHERE id=?", (status, turns, round(new_spent - spent, 4), run_id))
    conn.commit()
    return status, new_spent


def build_budget(conn, account_id: int, accountant: Model, policy_agent: Model, skeptic: Model, policy: Policy, cycle: str,
                 prior_award_cents: Optional[int], justification: str = "", max_usd: float = 3.0, max_turns: int = 14,
                 extra: Optional[dict] = None) -> BuildResult:
    draft = create_draft(conn, account_id, cycle, policy, prior_award_cents, justification)
    extra, spent, statuses = extra or {}, 0.0, {}

    def stage(name, model, role, system, phase, payload=None):
        nonlocal spent
        if spent >= max_usd:
            statuses[name] = "budget_exceeded"; return
        st, spent = _run(conn, account_id, draft, policy, model, role, system,
                         _context(phase, conn, draft, policy, {**extra, **(payload or {})}), spent, max_turns, max_usd)
        statuses[name] = st

    stage("accountant", accountant, "accountant", ACCOUNTANT_PROMPT, "draft")
    if current_lines(conn, draft):
        stage("policy", policy_agent, "policy", POLICY_PROMPT, "assess")
        stage("skeptic", skeptic, "skeptic", SKEPTIC_PROMPT, "challenge")
        if _actionable(conn, draft):
            stage("revision", accountant, "accountant", ACCOUNTANT_PROMPT, "revise", {"note": "revision pass: see objections on your lines"})
    return _finish(conn, account_id, draft, policy, spent, statuses)


def _actionable(conn, draft_id: int) -> bool:
    ids = [r["id"] for r in current_lines(conn, draft_id)]
    if not ids:
        return False
    q = ",".join("?" * len(ids))
    # any objection earns a revision pass, verified or not: the Accountant may decline it, and code re-checks every
    # revised line anyway. A history contradiction only counts when code verified it.
    return bool(conn.execute(f"SELECT 1 FROM line_notes WHERE line_id IN ({q}) AND "
                             f"(kind='objection' OR (verified=1 AND rule_id='contradicts_history')) LIMIT 1", ids).fetchone())


def _finish(conn, account_id, draft_id, policy, spent, statuses) -> BuildResult:
    d = conn.execute("SELECT * FROM budget_drafts WHERE id=?", (draft_id,)).fetchone()
    rows = current_lines(conn, draft_id)
    lines = [BudgetLine(account=r["account_code"], description=r["description"], event=r["event"], amount_cents=r["amount_cents"],
                        basis=Basis.model_validate_json(r["basis_json"]) if r["basis_json"] else None,
                        open_to_all=None if r["open_to_all"] is None else bool(r["open_to_all"])) for r in rows]
    chk = check_budget(policy, lines, d["prior_award_cents"], d["justification"]) if lines else None
    errors = len(chk.errors) if chk else 1
    if chk:
        for f in chk.findings:
            if f.line_index is None:       # grant-level finding: attach to the first line so it is visible
                conn.execute("INSERT INTO line_notes (draft_id, line_id, author, kind, severity, rule_id, verified, text) VALUES (?,?,?,?,?,?,1,?)",
                             (draft_id, rows[0]["id"], "code", "finding", f.severity, f.rule_id, f.message[:500]))
    ids = [r["id"] for r in rows]
    vo = conn.execute(f"SELECT COUNT(*) FROM line_notes WHERE kind='objection' AND verified=1 AND line_id IN ({','.join('?' * len(ids))})",
                      ids).fetchone()[0] if ids else 0
    complete = all(s == "done" for s in statuses.values()) and "policy" in statuses and "skeptic" in statuses
    status = "incomplete" if not complete else ("ready_for_review" if errors == 0 else "needs_attention")
    conn.execute("UPDATE budget_drafts SET status=? WHERE id=?", (status, draft_id))
    conn.commit()
    return BuildResult(draft_id=draft_id, status=status, total_cents=sum(x.amount_cents for x in lines), ceiling_cents=d["ceiling_cents"],
                       lines=len(lines), errors=errors, verified_objections=vo, cost_usd=round(spent, 4), run_statuses=statuses)


def export_application_csv(conn, account_id: int, draft_id: int, policy: Policy) -> str:
    """The lines in the funder's application template order: Account, Line Description, Event Name, Amount."""
    d = conn.execute("SELECT justification FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)).fetchone()
    if not d:
        raise NotFound(f"draft {draft_id}")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Account", "Line Description (240 characters max)", "Event Name", "Amount"])
    total = 0
    for r in current_lines(conn, draft_id):
        w.writerow([f"{r['account_code']} {policy.accounts.get(r['account_code'], '')}".strip(), r["description"][:240],
                    r["event"], f"{r['amount_cents'] / 100:.2f}"])
        total += r["amount_cents"]
    w.writerow(["TOTAL", "", "", f"{total / 100:.2f}"])
    if d["justification"].strip():
        w.writerow([])
        w.writerow(["Reason for the increase", d["justification"]])
    return buf.getvalue()

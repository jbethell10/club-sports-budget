"""Funding rules as data, plus the code that enforces them.

A *policy pack* (policies/*.json) says what a funder allows: accounts, per-unit caps, forbidden items,
documents required, and grant-level limits. Nothing here is specific to one club or one university:
to support another funder you add a pack, not code. Models draft budget lines; this module decides
whether a line breaks a rule. A model never gets to say "this complies".

Severity:
  error     breaks a published rule; the line should not be submitted as written
  warning   probably a problem or at the funder's discretion; a human should look
  document  allowed, but the funder wants paperwork (a quote, an approval)
"""
import json
import re
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

POLICY_DIR = Path(__file__).resolve().parent.parent / "policies"
Severity = Literal["error", "warning", "document"]


class GrantRules(BaseModel):
    min_request_cents: int
    max_request_cents: Optional[int] = None
    max_yoy_increase_pct: Optional[int] = None     # None: this funder sets no yearly limit, or we don't know of one
    description_max_chars: int
    source: str = ""


class Rule(BaseModel):
    id: str
    type: Literal["unit_cap", "basis_required", "open_to_all_required", "text_match", "docs_required"]
    accounts: list[str]
    severity: Severity = "document"
    message: str
    source: str = ""
    unit: Optional[str] = None
    max_cents: Optional[int] = None
    pattern: Optional[str] = None
    min_amount_cents: Optional[int] = None


class Policy(BaseModel):
    id: str
    name: str
    sources: list[str]
    verified: bool = False
    note: str = ""
    guidelines_url: str = ""      # where the funder publishes the full text
    superseded_by: str = ""       # kept for old drafts and tests, but not offered to clubs
    demo_only: bool = False
    grant: GrantRules
    accounts: dict[str, str]
    rules: list[Rule]


def load_policy(name: str = "assu_annual_grants") -> Policy:
    return Policy.model_validate(json.loads((POLICY_DIR / f"{name}.json").read_text()))


def available_packs(demo: bool = False) -> list[Policy]:
    """The rule packs a club can choose from. Add a JSON file to policies/ and it shows up here."""
    packs = [load_policy(p.stem) for p in sorted(POLICY_DIR.glob("*.json"))]
    return [p for p in packs if not p.superseded_by and p.demo_only == demo]


def load_policy_id(policy_id: str) -> Policy:
    """By the id inside the pack. Compares against real files, so an id from a request can never become a path."""
    for path in POLICY_DIR.glob("*.json"):
        if path.stem == policy_id.replace("-", "_"):
            return load_policy(path.stem)
    raise ValueError(f"unknown rules pack {policy_id!r}")


def ceiling_for(policy, prior_award_cents: Optional[int]) -> Optional[int]:
    pct = policy.grant.max_yoy_increase_pct
    return None if prior_award_cents is None or pct is None else prior_award_cents * (100 + pct) // 100


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def account_code(raw: str) -> str:
    """'01-7750-30-2980', '2980' and '2980 Registration & Tickets' all mean account 2980."""
    s = raw.split("(")[0].strip()
    m = re.search(r"(\d{4})$", s) or re.match(r"(\d{4})\b", s) or re.match(r"\d{2}-\d{4}-\d{2}-(\d{4})\b", s)
    return m.group(1) if m else raw.strip()


class Basis(BaseModel):
    """How the amount was computed, so code can check the arithmetic and the per-unit cap."""
    unit: str = Field(min_length=1, max_length=30)       # meal, snack, meeting, mile, prize, flat ...
    units: int = Field(ge=1, le=1_000_000)               # e.g. people x occurrences
    unit_cents: int = Field(ge=0, le=100_000_000)


class BudgetLine(BaseModel):
    account: str
    description: str = Field(min_length=1)
    event: str = ""
    amount_cents: int = Field(gt=0, le=1_000_000_000)
    basis: Optional[Basis] = None
    open_to_all: Optional[bool] = None


class Finding(BaseModel):
    severity: Severity
    rule_id: str
    message: str
    source: str = ""
    line_index: Optional[int] = None


def check_line(policy: Policy, line: BudgetLine, index: Optional[int] = None) -> list[Finding]:
    out: list[Finding] = []
    code = account_code(line.account)

    def add(sev, rule_id, msg, src=""):
        out.append(Finding(severity=sev, rule_id=rule_id, message=msg, source=src, line_index=index))

    if code not in policy.accounts:
        add("error", "unknown_account", f"Account {code} is not one of this funder's accounts.")
        return out
    if len(line.description) > policy.grant.description_max_chars:
        add("error", "description_too_long",
            f"Description is {len(line.description)} characters; the limit is {policy.grant.description_max_chars}.")
    if not line.event.strip():
        add("warning", "missing_event", "Every line should name an event (the application has an Event Name column).")
    b = line.basis
    if b and b.units * b.unit_cents != line.amount_cents:
        add("error", "arithmetic", f"The amount {usd(line.amount_cents)} is not the count times the unit price "
                                   f"({b.units} x {usd(b.unit_cents)} = {usd(b.units * b.unit_cents)}).")
    text = f"{line.description} {line.event}".lower()
    for r in policy.rules:
        if "*" not in r.accounts and code not in r.accounts:
            continue
        if r.type == "unit_cap":
            if b and b.unit == r.unit:
                if b.unit_cents > (r.max_cents or 0):
                    add(r.severity, r.id, f"{r.message} This line uses {usd(b.unit_cents)} per {b.unit}.", r.source)
            elif r.pattern and re.search(r.pattern, text):
                # Without the right unit the cap can't be checked, and skipping it silently would let a line dodge the rule.
                add("warning", r.id, f"{r.message} Give the count and the price per {r.unit} so this can be checked.", r.source)
        elif r.type == "basis_required":
            if b is None:
                add(r.severity, r.id, r.message, r.source)
        elif r.type == "open_to_all_required":
            if line.open_to_all is False:
                add(r.severity, r.id, r.message, r.source)
            elif line.open_to_all is None:
                add("document", r.id, "Confirm this event is open to all students.", r.source)
        elif r.type == "text_match":
            if r.pattern and re.search(r.pattern, text):
                add(r.severity, r.id, r.message, r.source)
        elif r.type == "docs_required":
            if r.min_amount_cents is not None and line.amount_cents < r.min_amount_cents:
                continue
            if r.pattern and not re.search(r.pattern, text):
                continue
            add("document", r.id, r.message, r.source)
    return out


def governing_rules(policy: Policy, line: BudgetLine) -> list[str]:
    """Ids of the coded rules that speak to this line, whether it passes them or not. A $12 meal passes the meal cap, but the
    cap is still the rule behind it. The Researcher must cite every one of these, which gives code a way to check its work."""
    code, text = account_code(line.account), f"{line.description} {line.event}".lower()
    out = []
    for r in policy.rules:
        if "*" not in r.accounts and code not in r.accounts:
            continue
        if r.type == "unit_cap" and line.basis and line.basis.unit == r.unit:
            out.append(r.id)
            continue
        if r.type == "unit_cap" and not r.pattern:
            continue
        if r.pattern and not re.search(r.pattern, text):
            continue
        if r.min_amount_cents is not None and line.amount_cents < r.min_amount_cents:
            continue
        out.append(r.id)
    return out


class BudgetCheck(BaseModel):
    total_cents: int
    ceiling_cents: Optional[int]
    findings: list[Finding]

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors


def check_budget(policy: Policy, lines: list[BudgetLine], prior_award_cents: Optional[int] = None,
                 increase_justification: str = "") -> BudgetCheck:
    """Line checks plus the grant-level rules: the request threshold and the year-over-year cap."""
    findings = [f for i, ln in enumerate(lines) for f in check_line(policy, ln, i)]
    total = sum(ln.amount_cents for ln in lines)
    g, ceiling = policy.grant, ceiling_for(policy, prior_award_cents)
    if total <= g.min_request_cents:
        findings.append(Finding(severity="error", rule_id="below_annual_minimum", source=g.source,
                                message=f"The total of {usd(total)} is not over the {usd(g.min_request_cents)} annual grant minimum; "
                                        f"such requests are returned and belong in a quick grant."))
    if g.max_request_cents is not None and total > g.max_request_cents:
        findings.append(Finding(severity="error", rule_id="above_annual_maximum", source=g.source,
                                message=f"The total of {usd(total)} is over the {usd(g.max_request_cents)} this funder allows one group in a year."))
    if ceiling is not None:
        if total > ceiling:
            if increase_justification.strip():
                findings.append(Finding(severity="warning", rule_id="yoy_cap_justified", source=g.source,
                                        message=f"Total exceeds the +{g.max_yoy_increase_pct}% ceiling of {usd(ceiling)}; "
                                                f"reviewed case by case on the justification given."))
            else:
                findings.append(Finding(severity="error", rule_id="yoy_cap", source=g.source,
                                        message=f"The total of {usd(total)} exceeds the +{g.max_yoy_increase_pct}% ceiling of "
                                                f"{usd(ceiling)} over last year's award, and no justification was given."))
    return BudgetCheck(total_cents=total, ceiling_cents=ceiling, findings=findings)

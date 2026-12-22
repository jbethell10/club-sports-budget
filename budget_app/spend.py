"""Past spending, made usable for budgeting: scrub names, label by keyword, group by season and funder account.

Keyword labels are a $0, transparent first pass (`decided_by = 'keyword-rule'`), not a model's opinion, and a human can
relabel any row. The rules are a default list; pass your own for a different club. Nothing here calls an API.
"""
import re
from collections import defaultdict
from datetime import date
from typing import Optional

from .ledger import CURRENT_LABELS, add_category, label_transaction

# first match wins; order matters
RULES = [
    (r"\b(coach|coaching)\b", "Coaching"),
    (r"\b(referee|referees|official|officials)\b", "Referee Fees"),
    (r"\b(insurance)\b", "Insurance"),
    (r"\b(registration|registrations|usa rugby|league fee|league dues|entry fee|entry fees|affiliation)\b", "Registration Fees"),
    (r"\b(bus|charter|van|flight|airfare|hotel|lodging|nationals|trip|transportation)\b", "Travel"),
    (r"\b(jersey|jerseys|uniform|uniforms|hoodie|hoodies|tees|t-?shirts?|kit|kit bag)\b", "Uniforms & Kit"),
    (r"\b(field rental|court rental|pool rental|ice time|facility|facilities)\b", "Facilities"),
    (r"\b(ball|balls|equipment|mouthguard|mouthguards|pads|tackle|studs|wedges|shield|shields)\b", "Equipment"),
    (r"\b(food|dinner|lunch|breakfast|snacks|catering|pizza|banquet)\b", "Food"),
]
INCOME_RULES = [
    (r"\b(dues|membership)\b", "Dues"),
    (r"\b(allocation|annual grant|quick grant|assu)\b", "University Allocation"),
    (r"\b(donation|donations|fundraiser|fundraising|bake sale|gift)\b", "Fundraising"),
]
EXTRA_CATEGORIES = [("Coaching", "expense"), ("Uniforms & Kit", "expense"), ("Food", "expense")]
# which funder account a category usually maps to (a default, edit per club)
CATEGORY_ACCOUNT = {"Travel": "2990", "Referee Fees": "2900", "Coaching": "2900", "Registration Fees": "2980",
                    "Equipment": "2955", "Uniforms & Kit": "2940", "Food": "2920"}

_PERSON = re.compile(r"\b((?i:(?:payment|reimbursement|paid|pay|transfer)\s+to\s+))([A-Z][a-z]+(?:\s[A-Z][a-z]+){1,2})\b")


def scrub_names(text: str) -> tuple[str, int]:
    """Replace 'Payment to First Last' style names with [person]. Catches the common pattern only: read the result."""
    out, n = _PERSON.subn(r"\1[person]", text)
    return out.replace("\u00bf", "-").replace("\u00d7", "x"), n


def ensure_categories(conn, account_id: int) -> None:
    have = {r["name"] for r in conn.execute("SELECT name FROM categories WHERE account_id=?", (account_id,))}
    for name, kind in EXTRA_CATEGORIES:
        if name not in have:
            add_category(conn, account_id, name, kind)


def label_by_keywords(conn, account_id: int, rules=RULES, unmatched: Optional[str] = "Other") -> dict:
    """Label every unlabeled row by the first matching rule. Expenses that match nothing go to `unmatched`; pass None to leave
    them uncategorized, so a person can see what still needs sorting. Returns {category: rows}."""
    ensure_categories(conn, account_id)
    have = {r["name"] for r in conn.execute("SELECT name FROM categories WHERE account_id=?", (account_id,))}
    rows = conn.execute(f"SELECT t.id, t.description, t.amount_cents FROM transactions t LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id=t.id "
                        f"WHERE t.account_id=? AND cl.txn_id IS NULL AND t.reverses_id IS NULL", (account_id,)).fetchall()
    counts: dict = defaultdict(int)
    for r in rows:
        spent = r["amount_cents"] < 0
        cat = next((c for pat, c in (rules if spent else INCOME_RULES) if re.search(pat, r["description"].lower())), unmatched if spent else None)
        if cat in have:
            label_transaction(conn, account_id, r["id"], cat, None, "keyword-rule")
            counts[cat] += 1
    return dict(counts)


def season_of(d: date) -> str:
    """Academic year starting 1 August: 2026-07-14 is '2025-2026'."""
    y = d.year if d.month >= 8 else d.year - 1
    return f"{y}-{y + 1}"


def spend_by_season(conn, account_id: int) -> dict:
    """{season: {funder_account_code or category: cents spent (positive)}} for labeled expense rows."""
    q = (f"SELECT t.posted_on, t.amount_cents, c.name AS category FROM transactions t JOIN ({CURRENT_LABELS}) cl ON cl.txn_id=t.id "
         f"JOIN categories c ON c.id=cl.category_id WHERE t.account_id=? AND t.amount_cents < 0")
    out: dict = defaultdict(lambda: defaultdict(int))
    for r in conn.execute(q, (account_id,)):
        key = CATEGORY_ACCOUNT.get(r["category"], r["category"])
        out[season_of(date.fromisoformat(r["posted_on"]))][key] += -r["amount_cents"]
    return {s: dict(v) for s, v in sorted(out.items())}

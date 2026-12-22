"""Create a fresh demo database with two fake clubs and print sign-in tokens.

Run:  .venv/bin/python scripts/seed_demo.py
Tokens are written to .dev/tokens.json (git-ignored). Delete budget.db to start over.

The keyword rules below are a crude stand-in so the UI isn't empty. Vague rows are left
uncategorized on purpose: sorting those out is the agent's job (milestone 3).
"""
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from budget_app import ledger  # noqa: E402
from budget_app.application import import_application_csv  # noqa: E402
from budget_app.auth import create_user  # noqa: E402
from budget_app.clubs import save_policy  # noqa: E402
from budget_app.db import connect  # noqa: E402
from budget_app.ledger import NewTransaction  # noqa: E402
from budget_app.seed import create_club, load_demo  # noqa: E402
from evals.budget_world import _csv as past_application_csv  # noqa: E402

RULES = [("ALLOCATION", "University Allocation"), ("dues", "Dues"), ("bake sale", "Fundraising"),
         ("donation", "Fundraising"), ("INSURANCE", "Insurance"), ("FIELD RENTAL", "Facilities"),
         ("REFEREE", "Referee Fees"), ("AIRLINES", "Travel"), ("HOTEL", "Travel"),
         ("VAN RENTAL", "Travel"), ("gas", "Travel"), ("dinner", "Travel"),
         ("REGISTRATION", "Registration Fees"), ("GEAR", "Equipment"), ("water jugs", "Equipment")]

ROOT = Path(__file__).resolve().parent.parent


def seed(db_path: str) -> dict[str, str]:
    """Fill a new database. Returns {role: sign-in code}."""
    conn = connect(db_path)
    demo = load_demo(conn, "Demo Club")
    for t in ledger.list_transactions(conn, demo):
        for needle, cat in RULES:
            if needle.lower() in t["description"].lower():
                ledger.label_transaction(conn, demo, t["id"], cat, None, "import:demo-rules")
                break
    for sem, plan in {"2025-Fall": {"Dues": 180_000, "University Allocation": 1_000_000, "Fundraising": 25_000,
                                     "Travel": 450_000, "Equipment": 40_000, "Referee Fees": 100_000,
                                     "Insurance": 120_000, "Facilities": 100_000, "Registration Fees": 60_000, "Other": 20_000},
                      "2026-Spring": {"Dues": 180_000, "University Allocation": 1_000_000, "Fundraising": 40_000,
                                      "Travel": 450_000, "Equipment": 150_000, "Referee Fees": 100_000,
                                      "Insurance": 0, "Facilities": 100_000, "Other": 20_000}}.items():
        for cat, cents in plan.items():
            ledger.set_budget(conn, demo, sem, cat, cents)

    save_policy(conn, demo, "example-funder")
    import_application_csv(conn, demo, "2026-2027", past_application_csv())   # invented: gives the AI team something to work from

    other = create_club(conn, "Other Club")   # exists to prove scoping: you never see its rows
    ledger.add_transaction(conn, other, NewTransaction(
        posted_on=date(2025, 10, 1), amount_cents=-99_900, description="OTHER CLUB PRIVATE SPEND", source="manual"))

    return {
        "president": create_user(conn, demo, "Pat President", "president"),
        "financial_officer": create_user(conn, demo, "Fin Officer", "financial_officer"),
        "advisor": create_user(conn, demo, "Alex Advisor", "advisor"),
        "other_club_officer": create_user(conn, other, "Other Officer", "financial_officer"),
    }


if __name__ == "__main__":
    path = os.environ.get("BUDGET_DB", str(ROOT / "budget.db"))
    if os.path.exists(path):
        sys.exit(f"{path} exists. Delete it first to re-seed.")
    tokens = seed(path)
    (ROOT / ".dev").mkdir(exist_ok=True)
    (ROOT / ".dev" / "tokens.json").write_text(json.dumps(tokens, indent=2))
    print("Seeded. Sign-in codes are in .dev/tokens.json: paste one into the page.")
    print("To try the AI team: sign in as financial_officer and open the Funding request tab.")

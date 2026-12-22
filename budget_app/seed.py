"""Default categories and a demo account. Used by tests and by scripts/seed_demo.py."""
from pathlib import Path

from .importer import import_csv
from .ledger import add_category, add_event, create_account

INCOME = ["Dues", "University Allocation", "Fundraising"]
EXPENSE = ["Travel", "Equipment", "Referee Fees", "Insurance", "Facilities", "Registration Fees", "Other"]
EVENTS = ["Fall Tournament", "Spring Tournament", "Season Opener"]

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def create_club(conn, name: str, events: list[str] = EVENTS) -> int:
    account_id = create_account(conn, name)
    for c in INCOME:
        add_category(conn, account_id, c, "income")
    for c in EXPENSE:
        add_category(conn, account_id, c, "expense")
    for e in events:
        add_event(conn, account_id, e)
    return account_id


def load_demo(conn, name: str = "Demo Club") -> int:
    """Create a club and import the fake sample CSVs (no labels yet: that is the agent's job)."""
    account_id = create_club(conn, name)
    for fmt in ("grant_stanford", "venmo"):
        import_csv(conn, account_id, (SAMPLE_DIR / f"{fmt}.csv").read_text(), fmt)
    return account_id

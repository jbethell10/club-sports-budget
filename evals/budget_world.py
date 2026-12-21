"""A synthetic club for backtesting the budget agents. Everything here is invented: amounts are loosely
inspired by how club budgets look, but no real club's numbers, names or events are used.

The world has two cycles. Cycle 1 is *history*: the agents can see what was requested and what the 'funder' paid.
Cycle 2 is the *future*: a hidden function decides what the funder would pay for any line the agents propose.

That hidden function is a model of a funder, written by me. It mostly follows precedent (pay what similar lines were
paid, cut what similar lines were cut, keep new lines at zero) and then flips 15% of its decisions at random to
imitate a funder changing its mind. So this world can test the machinery and the loop. It cannot tell us how
accurate the agents are against a real funder; only the real next-cycle decisions can.
"""
import random
from datetime import date
from pathlib import Path

from budget_app import ledger
from budget_app.application import import_application_csv
from budget_app.budgeter import similar
from budget_app.db import connect
from budget_app.ledger import NewTransaction
from budget_app.seed import create_club

# account, description, event, requested $, approved $, ledger category
PAST = [
    ("2980", "Player registration (34 x $64)", "Player registration", 2176, 2176, "Registration Fees"),
    ("2980", "National club registration", "Club registration", 1210, 1100, "Registration Fees"),
    ("2955", "Equipment replacements: training balls and tackle shields", "Full season", 1600, 1600, "Equipment"),
    ("2940", "Uniform replacements: jerseys and shorts", "Full season", 5200, 2400, "Equipment"),
    ("2900", "Service payment: referee fees home games (6 x $170)", "Home fixtures", 1020, 1020, "Referee Fees"),
    ("2900", "Service payment: athletic trainer fees tournament", "Rookie tournament", 480, 480, "Referee Fees"),
    ("2900", "Coaching payment: set piece specialist coach", "Full season", 4800, 1900, "Referee Fees"),
    ("2900", "Service payment: video analysis platform subscription", "Full season", 3400, 0, "Other"),
    ("2900", "Service payment: match report writing", "Full season", 1400, 0, "Other"),
    ("2920", "Event food: intro welcome barbecue (30 x $12)", "Welcome barbecue", 360, 360, "Other"),
    ("2920", "Social food: watch party screening one (25 x $9)", "Watch party", 225, 0, "Other"),
    ("2920", "Social food: watch party screening two (25 x $9)", "Watch party", 225, 0, "Other"),
    ("2920", "Social food: campfire social evening (30 x $9)", "Campfire social", 270, 0, "Other"),
    ("2920", "Event food: community social after home games (6 x $12)", "Home fixtures", 1700, 0, "Other"),
    ("2990", "Bus charter away games (4 games)", "Away fixtures", 12000, 0, "Travel"),
    ("2990", "Accommodation overnight away game (30 x $50)", "Away fixture", 1500, 0, "Travel"),
    ("2930", "Marketing recruitment materials (3 quarters x $50)", "Recruitment fair", 150, 0, "Other"),
    ("2950", "Season awards and recognition items", "End of year banquet", 600, 0, "Other"),
]
ACCOUNT_OF_CATEGORY = {"Registration Fees": "2980", "Equipment": "2955", "Referee Fees": "2900", "Travel": "2990", "Facilities": "2910"}


def _csv() -> str:
    rows = ["Account,Line Description,Event Name,Requested Amount,Recommended Amount,Approved Amount"]
    for a, d, e, req, app, _ in PAST:
        rows.append(f'{a},"{d}","{e}",{req}.00,{app}.00,{app}.00')
    return "\n".join(rows)


def build_world(seed: int, db_path: str = ":memory:"):
    """Returns (conn, club_id, prior_award_cents, funder) where funder(line_dict) -> approved cents."""
    rnd = random.Random(seed)
    if db_path != ":memory:" and Path(db_path).exists():
        raise FileExistsError(f"{db_path} already exists; pick a new path so an old trace is never overwritten")
    conn = connect(db_path)
    club = create_club(conn, f"Synthetic Club {seed}")
    import_application_csv(conn, club, "2026-2027", _csv())
    for i, (a, d, e, req, app, cat) in enumerate(PAST):
        for k in range(rnd.randint(1, 3)):
            amt = int(req * 100 * rnd.uniform(0.7, 1.0) / 2)
            tid = ledger.add_transaction(conn, club, NewTransaction(posted_on=date(2026, 2 + k, 5), amount_cents=-amt,
                                                                    description=f"{cat.upper()} {i}-{k}", counterparty="", source="synthetic"),
                                         occurrence=0)
            ledger.label_transaction(conn, club, tid, cat, None, "history")
    prior = sum(p[4] for p in PAST) * 100
    past = [{"account": a, "desc": d, "event": e, "approved": app * 100} for a, d, e, req, app, _ in PAST]

    def funder(line: dict) -> int:
        sims = [p for p in past if p["account"] == line["account"] and similar(line["desc"], line["event"], p["desc"], p["event"])]
        funded = bool(sims) and max(p["approved"] for p in sims) > 0
        if random.Random(f"{seed}:{line['account']}:{line['desc']}").random() < 0.15:
            funded = not funded                      # the funder changes its mind
        if not funded:
            return 0
        cap = int(max((p["approved"] for p in sims), default=0) * 1.04) or line["amount"] // 2
        return min(line["amount"], cap)

    return conn, club, prior, funder

from datetime import date

from budget_app import ledger
from budget_app.ledger import NewTransaction
from budget_app.seed import load_demo
from budget_app.db import connect
from budget_app.summary import budget_vs_actual, spend_by_event


def add(conn, club, cents, d, desc, cat=None, event=None):
    tid = ledger.add_transaction(conn, club, NewTransaction(
        posted_on=d, amount_cents=cents, description=desc, source="manual"))
    if cat or event:
        ledger.label_transaction(conn, club, tid, cat, event, "test")
    return tid


def line(report, name):
    return next(l for l in report.lines if l.category == name)


def test_budget_vs_actual_basic(conn, club):
    ledger.set_budget(conn, club, "2025-Fall", "Travel", 100_000)
    a = add(conn, club, -60_000, date(2025, 11, 1), "flight", "Travel")
    b = add(conn, club, -55_000, date(2025, 11, 2), "hotel", "Travel")
    r = budget_vs_actual(conn, club, "2025-Fall")
    t = line(r, "Travel")
    assert (t.budget_cents, t.actual_cents, t.remaining_cents) == (100_000, 115_000, -15_000)
    assert t.over_budget and t.txn_ids == [a, b]


def test_other_semester_excluded(conn, club):
    add(conn, club, -10_000, date(2026, 2, 1), "spring thing", "Equipment")
    assert line(budget_vs_actual(conn, club, "2025-Fall"), "Equipment").actual_cents == 0
    assert line(budget_vs_actual(conn, club, "2026-Spring"), "Equipment").actual_cents == 10_000


def test_income_and_uncategorized(conn, club):
    add(conn, club, 300_000, date(2025, 9, 15), "grant", "University Allocation")
    u = add(conn, club, -4_000, date(2025, 10, 1), "AMAZON")
    r = budget_vs_actual(conn, club, "2025-Fall")
    assert line(r, "University Allocation").actual_cents == 300_000
    assert r.uncategorized_txn_ids == [u] and r.uncategorized_net_cents == -4_000
    assert (r.income_actual_cents, r.expense_actual_cents, r.net_cents) == (300_000, 4_000, 296_000)


def test_relabel_moves_money_between_categories(conn, club):
    t = add(conn, club, -9_000, date(2025, 10, 1), "x", "Other")
    ledger.label_transaction(conn, club, t, "Equipment", None, "human")
    r = budget_vs_actual(conn, club, "2025-Fall")
    assert line(r, "Other").actual_cents == 0 and line(r, "Equipment").actual_cents == 9_000


def test_reversal_nets_to_zero_in_summary(conn, club):
    t = add(conn, club, -9_000, date(2025, 10, 1), "x", "Equipment")
    r_id = ledger.reverse_transaction(conn, club, t, "dupe")
    ledger.label_transaction(conn, club, r_id, "Equipment", None, "human")
    assert line(budget_vs_actual(conn, club, "2025-Fall"), "Equipment").actual_cents == 0


def test_accounts_are_isolated(conn, club, other_club):
    add(conn, club, -9_000, date(2025, 10, 1), "x", "Equipment")
    assert line(budget_vs_actual(conn, other_club, "2025-Fall"), "Equipment").actual_cents == 0


def test_spend_by_event(conn, club):
    a = add(conn, club, -9_000, date(2025, 11, 1), "x", "Travel", "Fall Tournament")
    b = add(conn, club, -1_000, date(2025, 11, 2), "y", "Travel", "Fall Tournament")
    assert spend_by_event(conn, club) == {"Fall Tournament": {"net_cents": -10_000, "txn_ids": [a, b]}}


def test_every_summary_total_matches_its_ids(conn):
    """The traceability promise: re-adding the cited rows reproduces the figure."""
    club = load_demo(conn)
    for t in ledger.list_transactions(conn, club):
        ledger.label_transaction(conn, club, t["id"], "Other" if t["amount_cents"] < 0 else "Dues", None, "test")
    r = budget_vs_actual(conn, club, "2025-Fall")
    for l in r.lines:
        cited = sum(ledger.get_transaction(conn, club, i)["amount_cents"] for i in l.txn_ids)
        assert abs(cited) == l.actual_cents


def test_demo_data_loads_clean():
    c = connect(":memory:")
    club = load_demo(c)
    rows = ledger.list_transactions(c, club)
    assert len(rows) > 70
    assert all(r["category"] is None for r in rows)  # categorizing is the agent's job

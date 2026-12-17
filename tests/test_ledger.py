import sqlite3
from datetime import date

import pytest
from pydantic import ValidationError

from budget_app import ledger
from budget_app.ledger import NewTransaction, NotFound


def txn(cents=-5000, d=date(2025, 10, 1), desc="FIELD RENTAL"):
    return NewTransaction(posted_on=d, amount_cents=cents, description=desc, source="manual")


def test_add_and_get(conn, club):
    tid = ledger.add_transaction(conn, club, txn())
    assert ledger.get_transaction(conn, club, tid)["amount_cents"] == -5000


def test_ledger_rejects_update_and_delete(conn, club):
    tid = ledger.add_transaction(conn, club, txn())
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE transactions SET amount_cents=1 WHERE id=?", (tid,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM transactions WHERE id=?", (tid,))


def test_labels_are_append_only_and_newest_wins(conn, club):
    tid = ledger.add_transaction(conn, club, txn())
    ledger.label_transaction(conn, club, tid, "Other", None, "import")
    ledger.label_transaction(conn, club, tid, "Facilities", None, "human:jacob")
    assert ledger.list_transactions(conn, club)[0]["category"] == "Facilities"
    n = conn.execute("SELECT COUNT(*) FROM labels WHERE txn_id=?", (tid,)).fetchone()[0]
    assert n == 2  # history kept
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM labels")


def test_zero_amount_rejected():
    with pytest.raises(ValidationError):
        txn(cents=0)


def test_duplicate_is_skipped(conn, club):
    assert ledger.add_transaction(conn, club, txn()) is not None
    assert ledger.add_transaction(conn, club, txn()) is None


def test_reversal_cancels_out_and_cannot_repeat(conn, club):
    tid = ledger.add_transaction(conn, club, txn(-5000))
    rid = ledger.reverse_transaction(conn, club, tid, "entered twice")
    assert ledger.get_transaction(conn, club, rid)["amount_cents"] == 5000
    assert sum(r["amount_cents"] for r in ledger.list_transactions(conn, club)) == 0
    with pytest.raises(ValueError):
        ledger.reverse_transaction(conn, club, tid, "again")
    with pytest.raises(ValueError):
        ledger.reverse_transaction(conn, club, rid, "reverse the reversal")


def test_other_account_gets_not_found(conn, club, other_club):
    tid = ledger.add_transaction(conn, club, txn())
    with pytest.raises(NotFound):
        ledger.get_transaction(conn, other_club, tid)
    with pytest.raises(NotFound):
        ledger.reverse_transaction(conn, other_club, tid, "nope")
    with pytest.raises(NotFound):
        ledger.label_transaction(conn, other_club, tid, "Other", None, "x")
    assert ledger.list_transactions(conn, other_club) == []


def test_same_hash_allowed_in_different_accounts(conn, club, other_club):
    assert ledger.add_transaction(conn, club, txn()) is not None
    assert ledger.add_transaction(conn, other_club, txn()) is not None


@pytest.mark.parametrize("d,expected", [
    (date(2025, 8, 1), "2025-Fall"), (date(2025, 12, 31), "2025-Fall"),
    (date(2026, 1, 1), "2026-Spring"), (date(2026, 7, 31), "2026-Spring")])
def test_semester_of(d, expected):
    assert ledger.semester_of(d) == expected

from datetime import date

import pytest

from budget_app import ledger, queue
from budget_app.auth import User
from budget_app.ledger import NewTransaction, NotFound
from budget_app.queue import NotYourTurn


def u(role, account, name=None):
    return User(id=1, account_id=account, name=name or role, role=role)


@pytest.fixture
def prop(conn, club):
    tid = ledger.add_transaction(conn, club, NewTransaction(
        posted_on=date(2025, 10, 1), amount_cents=-5000, description="FIELD", source="manual"))
    cid = ledger.category_id(conn, club, "Facilities")
    pid = queue.create_proposal(conn, club, "categorize", tid, "looks like field rental", category_id=cid, evidence=[tid])
    return tid, pid


def test_nothing_changes_until_all_three_approve(conn, club, prop):
    tid, pid = prop
    queue.decide(conn, u("president", club), pid, "approve")
    queue.decide(conn, u("financial_officer", club), pid, "approve")
    assert ledger.list_transactions(conn, club)[0]["category"] is None  # two of three: still nothing
    p = queue.decide(conn, u("advisor", club, "Alex"), pid, "approve")
    assert p["status"] == "applied"
    row = ledger.list_transactions(conn, club)[0]
    assert row["category"] == "Facilities"
    who = conn.execute("SELECT decided_by FROM labels WHERE txn_id=?", (tid,)).fetchone()[0]
    assert who.startswith("agent+approved:") and "Alex" in who


def test_order_is_enforced(conn, club, prop):
    _, pid = prop
    with pytest.raises(NotYourTurn):
        queue.decide(conn, u("advisor", club), pid, "approve")
    with pytest.raises(NotYourTurn):
        queue.decide(conn, u("financial_officer", club), pid, "approve")
    queue.decide(conn, u("president", club), pid, "approve")
    with pytest.raises(NotYourTurn):
        queue.decide(conn, u("president", club), pid, "approve")  # cannot approve twice
    with pytest.raises(NotYourTurn):
        queue.decide(conn, u("member", club), pid, "approve")


def test_reject_ends_it_and_labels_nothing(conn, club, prop):
    _, pid = prop
    queue.decide(conn, u("president", club), pid, "approve")
    p = queue.decide(conn, u("financial_officer", club), pid, "reject", "wrong category")
    assert p["status"] == "rejected"
    assert ledger.list_transactions(conn, club)[0]["category"] is None
    with pytest.raises(ValueError):
        queue.decide(conn, u("advisor", club), pid, "approve")


def test_human_label_made_while_waiting_is_not_overwritten(conn, club, prop):
    tid, pid = prop
    for r in ("president", "financial_officer"):
        queue.decide(conn, u(r, club), pid, "approve")
    ledger.label_transaction(conn, club, tid, "Other", None, "human:someone")
    p = queue.decide(conn, u("advisor", club), pid, "approve")
    assert p["status"] == "rejected"
    assert ledger.list_transactions(conn, club)[0]["category"] == "Other"


def test_other_club_cannot_see_or_decide(conn, club, other_club, prop):
    _, pid = prop
    assert queue.list_proposals(conn, other_club) == []
    with pytest.raises(NotFound):
        queue.decide(conn, u("president", other_club), pid, "approve")


def test_identical_pending_proposal_is_not_duplicated(conn, club, prop):
    tid, pid = prop
    cid = ledger.category_id(conn, club, "Facilities")
    assert queue.create_proposal(conn, club, "categorize", tid, "again", category_id=cid) is None


def test_approvals_are_append_only(conn, club, prop):
    import sqlite3
    _, pid = prop
    queue.decide(conn, u("president", club), pid, "approve")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE approvals SET decision='reject'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM approvals")

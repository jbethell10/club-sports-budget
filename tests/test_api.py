import pytest
from fastapi.testclient import TestClient

from budget_app import ledger
from budget_app.api import app
from budget_app.auth import create_user
from budget_app.db import connect
from budget_app.ledger import NewTransaction, semester_of
from budget_app.seed import create_club
from datetime import date


@pytest.fixture
def world(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    monkeypatch.setenv("BUDGET_DB", path)
    conn = connect(path)
    a, b = create_club(conn, "A"), create_club(conn, "B")
    txn_a = ledger.add_transaction(conn, a, NewTransaction(
        posted_on=date(2025, 10, 1), amount_cents=-5000, description="FIELD", source="manual"))
    txn_b = ledger.add_transaction(conn, b, NewTransaction(
        posted_on=date(2025, 10, 1), amount_cents=-7000, description="B SECRET", source="manual"))
    tokens = {r: create_user(conn, a, r, r) for r in ("president", "financial_officer", "advisor", "member")}
    tokens["b_officer"] = create_user(conn, b, "bo", "financial_officer")
    conn.close()
    return TestClient(app), tokens, txn_a, txn_b


def H(token):
    return {"Authorization": f"Bearer {token}"}


def test_no_token_or_bad_token_is_401(world):
    client, *_ = world
    assert client.get("/api/transactions").status_code == 401
    assert client.get("/api/transactions", headers=H("nope")).status_code == 401


def test_other_clubs_transaction_is_404_not_403(world):
    client, t, txn_a, txn_b = world
    assert client.get(f"/api/transactions/{txn_a}", headers=H(t["financial_officer"])).status_code == 200
    r = client.get(f"/api/transactions/{txn_b}", headers=H(t["financial_officer"]))
    assert r.status_code == 404
    # writes against the other club's row are also 404, and change nothing
    assert client.post(f"/api/transactions/{txn_b}/label", json={"category": "Other"},
                       headers=H(t["president"])).status_code == 404
    assert client.post(f"/api/transactions/{txn_b}/reverse", json={"reason": "snoop"},
                       headers=H(t["president"])).status_code == 404


def test_list_never_includes_other_club(world):
    client, t, *_ = world
    descs = [x["description"] for x in client.get("/api/transactions", headers=H(t["advisor"])).json()]
    assert descs == ["FIELD"]


def test_advisor_and_member_can_read_not_write(world):
    client, t, txn_a, _ = world
    for role in ("advisor", "member"):
        assert client.get("/api/transactions", headers=H(t[role])).status_code == 200
        r = client.post(f"/api/transactions/{txn_a}/label", json={"category": "Facilities"}, headers=H(t[role]))
        assert r.status_code == 403
        assert client.put("/api/budgets", headers=H(t[role]),
                          json={"semester": "2025-Fall", "category": "Travel", "amount_cents": 1}).status_code == 403


def test_officer_labels_and_it_records_who(world):
    client, t, txn_a, _ = world
    r = client.post(f"/api/transactions/{txn_a}/label", json={"category": "Facilities"},
                    headers=H(t["financial_officer"]))
    assert r.status_code == 200
    rows = client.get("/api/transactions", headers=H(t["advisor"])).json()
    assert rows[0]["category"] == "Facilities"
    conn = connect(__import__("os").environ["BUDGET_DB"])
    assert conn.execute("SELECT decided_by FROM labels").fetchone()[0] == "human:financial_officer"


def test_unknown_category_is_404_and_bad_budget_is_422(world):
    client, t, txn_a, _ = world
    assert client.post(f"/api/transactions/{txn_a}/label", json={"category": "Nope"},
                       headers=H(t["president"])).status_code == 404
    bad = {"semester": "fall 2025", "category": "Travel", "amount_cents": 5}
    assert client.put("/api/budgets", json=bad, headers=H(t["president"])).status_code == 422
    neg = {"semester": "2025-Fall", "category": "Travel", "amount_cents": -5}
    assert client.put("/api/budgets", json=neg, headers=H(t["president"])).status_code == 422


def test_budget_roundtrip_and_summary(world):
    client, t, txn_a, _ = world
    h = H(t["financial_officer"])
    client.post(f"/api/transactions/{txn_a}/label", json={"category": "Facilities"}, headers=h)
    client.put("/api/budgets", json={"semester": "2025-Fall", "category": "Facilities", "amount_cents": 8000}, headers=h)
    s = client.get("/api/summary?semester=2025-Fall", headers=h).json()
    fac = next(l for l in s["lines"] if l["category"] == "Facilities")
    assert (fac["budget_cents"], fac["actual_cents"], fac["remaining_cents"]) == (8000, 5000, 3000)
    assert fac["txn_ids"] == [txn_a]
    assert client.get("/api/summary?semester=garbage", headers=h).status_code == 422


def test_import_endpoint_and_reverse(world):
    client, t, *_ = world
    h = H(t["president"])
    csv_text = "Date,Description,Debit,Credit,Reference\n11/01/2025,HOTEL,100.00,,x\n"
    r = client.post("/api/import", json={"format": "grant_stanford", "csv_text": csv_text}, headers=h)
    assert r.json()["added"] == 1
    assert client.post("/api/import", json={"format": "nope", "csv_text": csv_text}, headers=h).status_code == 422
    new_id = max(x["id"] for x in client.get("/api/transactions", headers=h).json())
    assert client.post(f"/api/transactions/{new_id}/reverse", json={"reason": "oops"}, headers=h).status_code == 201
    assert client.post(f"/api/transactions/{new_id}/reverse", json={"reason": "again"}, headers=h).status_code == 409


def test_meta_lists_only_own_club(world):
    client, t, *_ = world
    m = client.get("/api/meta", headers=H(t["advisor"])).json()
    assert m["semesters"] == sorted({"2025-Fall", semester_of(date.today())}) and "Travel" in [c["name"] for c in m["categories"]]


# ---- approval queue and agent endpoints -----------------------------------------------------------

def test_queue_flow_over_http(world):
    from budget_app import queue
    client, t, txn_a, txn_b = world
    conn = connect(__import__("os").environ["BUDGET_DB"])
    acct = conn.execute("SELECT account_id FROM transactions WHERE id=?", (txn_a,)).fetchone()[0]
    pid = queue.create_proposal(conn, acct, "categorize", txn_a, "field", category_id=ledger.category_id(conn, acct, "Facilities"))
    conn.close()
    got = client.get("/api/proposals?status=pending", headers=H(t["member"])).json()
    assert got[0]["id"] == pid and got[0]["next_role"] == "president" and got[0]["agent_note"] == "field"
    d = lambda role, decision: client.post(f"/api/proposals/{pid}/decision", json={"decision": decision}, headers=H(t[role]))
    assert d("advisor", "approve").status_code == 403           # not their turn
    assert d("financial_officer", "approve").status_code == 403
    assert d("president", "approve").status_code == 200
    assert d("financial_officer", "approve").status_code == 200
    assert client.get("/api/transactions", headers=H(t["member"])).json()[0]["category"] is None
    assert d("advisor", "approve").json()["status"] == "applied"
    assert client.get("/api/transactions", headers=H(t["member"])).json()[0]["category"] == "Facilities"
    assert d("president", "approve").status_code == 409         # already applied


def test_other_club_cannot_see_or_decide_proposals(world):
    from budget_app import queue
    client, t, txn_a, _ = world
    conn = connect(__import__("os").environ["BUDGET_DB"])
    acct = conn.execute("SELECT account_id FROM transactions WHERE id=?", (txn_a,)).fetchone()[0]
    pid = queue.create_proposal(conn, acct, "flag", txn_a, "x", flag_type="needs_review")
    conn.close()
    assert client.get("/api/proposals", headers=H(t["b_officer"])).json() == []
    r = client.post(f"/api/proposals/{pid}/decision", json={"decision": "approve"}, headers=H(t["b_officer"]))
    assert r.status_code == 404


def test_agent_is_off_by_default_and_cannot_be_run_by_readers(world, monkeypatch):
    client, t, *_ = world
    monkeypatch.delenv("AGENT_ENABLED", raising=False)
    assert client.post("/api/agent/run", headers=H(t["president"])).status_code == 503
    assert client.post("/api/agent/run", headers=H(t["advisor"])).status_code == 403


def test_agent_endpoint_enforces_daily_cap(world, monkeypatch):
    from budget_app.api import get_model
    client, t, *_ = world
    conn = connect(__import__("os").environ["BUDGET_DB"])
    acct = conn.execute("SELECT account_id FROM transactions LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO agent_runs (account_id, model, cost_usd, status) VALUES (?, 'm', 9.0, 'done')", (acct,))
    conn.commit(); conn.close()
    app.dependency_overrides[get_model] = lambda: object()
    try:
        assert client.post("/api/agent/run", headers=H(t["president"])).status_code == 429
    finally:
        app.dependency_overrides.clear()


def test_connection_is_usable_from_another_thread():
    """Regression: FastAPI opens a request's connection on one worker thread and uses it on another
    (seen when the UI fired two requests at once). TestClient hides this, so test the property directly."""
    from concurrent.futures import ThreadPoolExecutor
    conn = connect(":memory:")
    with ThreadPoolExecutor(1) as ex:
        assert ex.submit(lambda: conn.execute("SELECT 1").fetchone()[0]).result() == 1

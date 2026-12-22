"""The Funding request page's API: background runs, who may do what, and picking up after a failure."""
import threading
import time

import pytest
from fastapi.testclient import TestClient

from budget_app import drafting
from budget_app.api import app, team_mode
from budget_app.auth import create_user
from budget_app.db import connect
from budget_app.seed import create_club
from evals.budget_world import _csv
from tests.test_rag import embed


@pytest.fixture
def web(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    monkeypatch.setenv("BUDGET_DB", path)
    for k in ("AGENT_ENABLED", "BUDGET_POLICY", "BUDGET_HANDBOOK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(drafting, "_embedder", embed)
    conn = connect(path)
    a, b = create_club(conn, "A"), create_club(conn, "B")
    tokens = {r: create_user(conn, a, r, r) for r in ("president", "financial_officer", "advisor", "member")}
    tokens["other"] = create_user(conn, b, "bo", "financial_officer")
    conn.close()
    client = TestClient(app)

    def call(method, url, who="financial_officer", **body):
        r = client.request(method, "/api" + url, headers={"Authorization": f"Bearer {tokens[who]}"}, json=body or None)
        return r.status_code, r.json()
    assert call("POST", "/applications/import", cycle="2026-2027", csv_text=_csv())[1]["added"] == 18
    yield call
    app.dependency_overrides.clear()


def wait(call, draft, want=None):
    for _ in range(600):
        d = call("GET", f"/drafts/{draft}")[1]
        if d["state"] != "working":
            assert want is None or d["state"] == want
            return d
        time.sleep(0.02)
    raise AssertionError("still working")


def use_models(**over):
    app.dependency_overrides[team_mode] = lambda: {"live": False, "model": "practice", "make": lambda: {**drafting.practice_models(), **over}}


def test_start_watch_approve_and_download(web):
    code, body = web("POST", "/drafts")
    assert code == 202
    d = wait(web, body["id"], "ready_for_review")
    assert d["cycle"] == "2027-2028" and d["practice"] and len(d["lines"]) == 8 and all(x["citations"] for x in d["lines"])
    assert [r["agent"] for r in d["runs"]][0] == "accountant" and {r["status"] for r in d["runs"]} == {"done"}
    assert web("POST", f"/drafts/{d['id']}/review", decision="approve", note="ok")[1] == {"status": "approved"}
    after = web("GET", f"/drafts/{d['id']}")[1]
    assert after["review"]["reviewer"] == "financial_officer (financial officer)"             # from the sign-in, not the request
    assert web("POST", f"/drafts/{d['id']}/review", decision="reject")[0] == 409
    assert "TOTAL" in web("GET", f"/drafts/{d['id']}/export")[1]["csv"]


def test_other_clubs_get_404_and_readers_cannot_start_or_approve(web):
    d = wait(web, web("POST", "/drafts")[1]["id"])["id"]
    for method, url, body in [("GET", "", {}), ("GET", "/export", {}), ("POST", "/continue", {}), ("POST", "/review", {"decision": "approve"})]:
        assert web(method, f"/drafts/{d}{url}", "other", **body)[0] == 404
    assert web("GET", "/drafts", "other")[1]["drafts"] == []
    for who in ("advisor", "member"):
        assert web("GET", f"/drafts/{d}", who)[0] == 200
        assert web("POST", "/drafts", who)[0] == web("POST", f"/drafts/{d}/review", who, decision="approve")[0] == 403


def test_a_club_without_history_is_told_to_import_it(web):
    code, body = web("POST", "/drafts", "other")
    assert code == 409 and "import a past application" in body["detail"]


class Gate:
    """An Accountant that waits until the test lets it go."""
    name = "accountant-history"

    def __init__(self):
        self.go, self.inner = threading.Event(), drafting.practice_models()["accountant"]

    def step(self, *a):
        assert self.go.wait(10)
        return self.inner.step(*a)


def test_only_one_run_at_a_time_and_no_review_until_it_is_done(web):
    gate = Gate()
    use_models(accountant=gate)
    d = web("POST", "/drafts")[1]["id"]
    assert web("GET", f"/drafts/{d}")[1]["state"] == "working"
    code, body = web("POST", "/drafts", "president")
    assert code == 409 and "still being written" in body["detail"]
    code, body = web("POST", f"/drafts/{d}/review", decision="reject")
    assert code == 409 and "still being written" in body["detail"]
    assert web("POST", f"/drafts/{d}/continue")[0] == 409
    code, body = web("PUT", f"/drafts/{d}/justification", text="x")
    assert code == 409 and "still being written" in body["detail"]
    gate.go.set()
    wait(web, d, "ready_for_review")
    assert web("POST", f"/drafts/{d}/continue")[0] == 409                                     # nothing to continue
    assert len(web("GET", "/drafts")[1]["drafts"]) == 1


def test_a_failed_run_continues_without_repeating_finished_agents(web):
    class Down:
        name = "policy-scripted"

        def step(self, *a):
            raise ConnectionError("secret-host unreachable")

    use_models(policy_agent=Down())
    d = web("POST", "/drafts")[1]["id"]
    broken = wait(web, d, "interrupted")
    assert broken["runs"][-1]["status"] == "cut_off" and "secret-host" not in str(broken)
    use_models()
    assert web("POST", f"/drafts/{d}/continue")[0] == 202
    fixed = wait(web, d, "ready_for_review")
    assert [r["agent"] for r in fixed["runs"]].count("accountant") == 1


def test_a_run_that_fails_before_any_agent_starts_can_be_continued(web, monkeypatch):
    def broken():
        raise OSError("model download failed")
    monkeypatch.setattr(drafting, "embedder", broken)
    d = web("POST", "/drafts")[1]["id"]
    assert wait(web, d, "interrupted")["runs"] == []
    monkeypatch.setattr(drafting, "embedder", lambda: embed)
    web("POST", f"/drafts/{d}/continue")
    wait(web, d, "ready_for_review")


def test_live_runs_respect_the_daily_cap(web, monkeypatch):
    monkeypatch.setenv("AGENT_ENABLED", "1")
    monkeypatch.setenv("AGENT_DAILY_CAP_USD", "0")
    assert web("GET", "/drafts")[1]["live"] is True
    assert web("POST", "/drafts")[0] == 429

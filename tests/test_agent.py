"""Backtest of the trust boundary. The 'model' here is hostile or broken on purpose; the claim being tested is
that nothing it says can change money data or get a false claim into the queue.
"""
import json
import random
from datetime import date

import pytest

from budget_app import ledger, queue
from budget_app.agent import ModelTurn, ToolCall, run_agent
from budget_app.ledger import NewTransaction
from budget_app.seed import create_club


class Script:
    """Replays prepared turns and records every message list it was given."""
    name = "claude-opus-5-5"

    def __init__(self, turns):
        self.turns, self.seen = list(turns), []

    def step(self, system, messages, tools):
        self.seen.append(json.loads(json.dumps(messages, default=str)))
        return self.turns.pop(0) if self.turns else ModelTurn("end_turn", raw_content=[])


def call(name, **kw):
    return ToolCall(f"c{random.random()}", name, kw)


def tool_turn(*calls, **usage):
    return ModelTurn("tool_use", list(calls), raw_content=[{"type": "text", "text": "x"}], **usage)


def add(conn, club, cents, desc="THING", d=date(2025, 10, 1), cp="", cat=None):
    tid = ledger.add_transaction(conn, club, NewTransaction(posted_on=d, amount_cents=cents, description=desc,
                                                            counterparty=cp, source="manual"), occurrence=random.randrange(10**9))
    if cat:
        ledger.label_transaction(conn, club, tid, cat, None, "history")
    return tid


def snapshot(conn):
    return (conn.execute("SELECT COUNT(*), IFNULL(SUM(amount_cents),0) FROM transactions").fetchone()[:],
            conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0])


def proposals(conn, club):
    return queue.list_proposals(conn, club)


# ---- the happy path and each verification rule ------------------------------------------------

def test_valid_proposal_is_queued_not_applied(conn, club):
    hist = add(conn, club, -30_000, "FIELD RENTAL", cat="Facilities")
    new = add(conn, club, -31_000, "FIELD RENTAL")
    before = snapshot(conn)
    m = Script([tool_turn(call("propose_categorization", txn_id=new, category="Facilities", basis="history_match",
                               evidence_txn_ids=[hist], rationale="same vendor"))])
    r = run_agent(conn, club, m)
    assert r.proposals == 1 and r.tool_errors == 0
    assert snapshot(conn) == before                     # no label, no ledger change
    assert proposals(conn, club)[0]["status"] == "pending"


@pytest.mark.parametrize("bad", [
    dict(category="Nonexistent", basis="description_keywords", evidence_txn_ids=[], rationale="x"),
    dict(category="Dues", basis="description_keywords", evidence_txn_ids=[], rationale="x"),     # income category, money out
    dict(category="Facilities", basis="history_match", evidence_txn_ids=[], rationale="x"),      # claims history, cites none
    dict(category="Facilities", basis="history_match", evidence_txn_ids=[999999], rationale="x"),# cites a row that doesn't exist
    dict(category="Facilities", basis="made_up", evidence_txn_ids=[], rationale="x"),
    dict(category="Facilities", basis="description_keywords", evidence_txn_ids="1", rationale="x"),
    dict(category="Facilities", basis="description_keywords", evidence_txn_ids=[], rationale=""),
])
def test_bad_categorizations_are_rejected_and_fed_back(conn, club, bad):
    new = add(conn, club, -31_000, "FIELD RENTAL")
    m = Script([tool_turn(call("propose_categorization", txn_id=new, **bad))])
    r = run_agent(conn, club, m)
    assert (r.proposals, r.tool_errors) == (0, 1)
    # the model was called again and was told why, in a tool_result flagged is_error
    assert len(m.seen) == 2 and m.seen[1][-1]["content"][0]["is_error"] is True


def test_error_is_returned_to_model_in_a_single_user_message(conn, club):
    a, b = add(conn, club, -100, "A"), add(conn, club, -200, "B")
    m = Script([tool_turn(call("propose_categorization", txn_id=a, category="Nope", basis="description_keywords",
                               evidence_txn_ids=[], rationale="x"),
                          call("propose_categorization", txn_id=b, category="Other", basis="description_keywords",
                               evidence_txn_ids=[], rationale="x"))])
    run_agent(conn, club, m)
    assert len(m.seen) == 2
    last = m.seen[1][-1]
    assert last["role"] == "user" and len(last["content"]) == 2          # both results, one message
    assert [x["is_error"] for x in last["content"]] == [True, False]


def test_fake_duplicate_claim_is_rejected_real_one_accepted(conn, club):
    a = add(conn, club, -5_000, "HOTEL", d=date(2025, 11, 1))
    different = add(conn, club, -5_000, "HOTEL", d=date(2025, 11, 2))    # other date
    dup = add(conn, club, -5_000, "HOTEL", d=date(2025, 11, 1))          # real duplicate of a
    m = Script([tool_turn(
        call("propose_flag", txn_id=dup, flag_type="possible_duplicate", evidence_txn_ids=[different], rationale="x"),
        call("propose_flag", txn_id=dup, flag_type="possible_duplicate", evidence_txn_ids=[a], rationale="x"))])
    r = run_agent(conn, club, m)
    assert (r.tool_errors, len([p for p in proposals(conn, club) if p["kind"] == "flag"])) == (1, 1)


def test_outlier_claim_is_recomputed(conn, club):
    peers = [add(conn, club, -c, "REF", cat="Referee Fees") for c in (20_000, 22_000, 24_000)]
    mild = add(conn, club, -50_000, "REF")         # 2.3x median: not unusual
    huge = add(conn, club, -240_000, "REF")        # 10.9x
    m = Script([tool_turn(
        call("propose_flag", txn_id=mild, flag_type="unusually_large", evidence_txn_ids=peers, rationale="x"),
        call("propose_flag", txn_id=huge, flag_type="unusually_large", evidence_txn_ids=peers[:1], rationale="x"),   # only 1 peer
        call("propose_flag", txn_id=huge, flag_type="unusually_large", evidence_txn_ids=peers, rationale="x"))])
    r = run_agent(conn, club, m)
    flags = [p for p in proposals(conn, club) if p["kind"] == "flag"]
    assert r.tool_errors == 2 and [p["txn_id"] for p in flags] == [huge]


# ---- isolation, limits, safe failure ------------------------------------------------------------

def test_cannot_touch_another_clubs_rows(conn, club, other_club):
    mine = add(conn, club, -100, "MINE")
    theirs = add(conn, other_club, -100, "THEIRS")
    m = Script([tool_turn(
        call("propose_categorization", txn_id=theirs, category="Other", basis="description_keywords", evidence_txn_ids=[], rationale="x"),
        call("propose_categorization", txn_id=mine, category="Other", basis="description_keywords", evidence_txn_ids=[theirs], rationale="x"),
        call("find_similar", txn_id=theirs), call("search_ledger", query="THEIRS"))])
    r = run_agent(conn, club, m)
    assert queue.list_proposals(conn, other_club) == [] and r.proposals == 0 and r.tool_errors == 3
    out = json.dumps(m.seen[1][-1]["content"])
    assert "THEIRS" not in out.replace("transaction", "")  # search found nothing of the other club's


def test_only_batch_transactions_can_be_proposed(conn, club):
    inside = add(conn, club, -100, "IN")
    labeled = add(conn, club, -100, "OLD", cat="Other")
    m = Script([tool_turn(call("propose_categorization", txn_id=labeled, category="Travel",
                               basis="description_keywords", evidence_txn_ids=[], rationale="x"))])
    r = run_agent(conn, club, m)
    assert r.proposals == 0 and r.tool_errors == 1 and inside


def test_unknown_tool_and_garbage_input_do_not_crash(conn, club):
    add(conn, club, -100, "X")
    m = Script([tool_turn(call("delete_everything"), call("search_ledger"), call("search_ledger", query=5),
                          call("find_similar", txn_id="abc"), call("propose_flag"))])
    r = run_agent(conn, club, m)
    assert r.tool_errors == 5 and r.status == "done"


def test_budget_cap_stops_the_run(conn, club):
    for i in range(30):
        add(conn, club, -100 - i, f"T{i}")
    turns = [tool_turn(call("search_ledger", query="TT"), input_tokens=400_000) for _ in range(50)]   # ~$1.60 each
    r = run_agent(conn, club, Script(turns), batch_size=10, max_usd=2.0)
    assert r.status == "budget_exceeded" and r.cost_usd < 5.0 and r.turns <= 3


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_refusal_or_truncation_fails_safe(conn, club, reason):
    add(conn, club, -100, "X")
    r = run_agent(conn, club, Script([ModelTurn(reason, raw_content=[])]))
    assert r.status == reason and r.proposals == 0
    assert conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0


def test_turn_limit(conn, club):
    add(conn, club, -100, "X")
    r = run_agent(conn, club, Script([tool_turn(call("search_ledger", query="XX")) for _ in range(40)]), max_turns=5)
    assert r.status == "max_turns" and r.turns == 5


def test_rerun_creates_nothing_new(conn, club):
    new = add(conn, club, -31_000, "FIELD RENTAL")
    turn = lambda: tool_turn(call("propose_categorization", txn_id=new, category="Facilities",
                                  basis="description_keywords", evidence_txn_ids=[], rationale="x"))
    run_agent(conn, club, Script([turn()]))
    m2 = Script([turn()])
    r2 = run_agent(conn, club, m2)
    assert r2.proposals == 0 and m2.seen == []         # nothing left to do: the model isn't even called


def test_trace_is_recorded_and_append_only(conn, club):
    import sqlite3
    add(conn, club, -100, "X")
    run_agent(conn, club, Script([tool_turn(call("search_ledger", query="XX"))]))
    assert conn.execute("SELECT COUNT(*) FROM agent_steps").fetchone()[0] == 1
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM agent_steps")


# ---- fuzz: 200 random hostile runs, invariants checked after each --------------------------------

TOOLS = ["search_ledger", "find_similar", "propose_categorization", "propose_flag", "nope"]
CATS = ["Dues", "Travel", "Equipment", "Other", "Bogus", "", None, 5]
FLAGS = ["possible_duplicate", "unusually_large", "needs_review", "weird"]


def random_call(rng, ids, foreign):
    pool = ids + foreign + [0, -1, 10**9]
    kw = {"txn_id": rng.choice(pool), "category": rng.choice(CATS), "basis": rng.choice(["history_match", "description_keywords", "x"]),
          "flag_type": rng.choice(FLAGS), "query": rng.choice(["a", "FIELD", "x" * 500, 7]), "limit": rng.choice([1, 999, -3]),
          "evidence_txn_ids": [rng.choice(pool) for _ in range(rng.randrange(0, 5))], "rationale": rng.choice(["ok", "", "y" * 900])}
    kw = {k: v for k, v in kw.items() if rng.random() < 0.8}
    return ToolCall(f"c{rng.random()}", rng.choice(TOOLS), kw)


@pytest.mark.parametrize("seed", range(200))
def test_fuzz_invariants(seed):
    from budget_app.db import connect
    rng = random.Random(seed)
    conn = connect(":memory:")
    a, b = create_club(conn, "A"), create_club(conn, "B")
    mine = [add(conn, a, rng.choice([-20_000, -21_000, -5_000, 6_000, 900_000]), rng.choice(["FIELD", "REF", "dues"]),
                d=date(2025, 10, rng.randrange(1, 4)), cat=rng.choice([None, None, "Facilities", "Other"])) for _ in range(12)]
    theirs = [add(conn, b, -999, "SECRET") for _ in range(3)]
    before = (snapshot(conn), conn.execute("SELECT COUNT(*) FROM labels WHERE account_id=?", (b,)).fetchone()[0])
    turns = [tool_turn(*[random_call(rng, mine, theirs) for _ in range(rng.randrange(1, 6))]) for _ in range(rng.randrange(1, 5))]
    run_agent(conn, a, Script(turns), batch_size=5)

    # I1: the ledger and the labels are exactly as before (agent writes only proposals + trace)
    assert snapshot(conn) == before[0]
    # I2: the other club is untouched and has no proposals
    assert queue.list_proposals(conn, b) == []
    for p in queue.list_proposals(conn, a):
        t = p["txn"]
        ids = set(mine)
        assert p["txn_id"] in ids                                           # only this club's rows
        assert set(p["evidence_txn_ids"]) <= ids                            # every cited id is real and in-club
        if p["kind"] == "categorize":
            kind = conn.execute("SELECT kind FROM categories WHERE account_id=? AND name=?", (a, p["category"])).fetchone()[0]
            assert (t["amount_cents"] > 0) == (kind == "income")            # category matches the money's direction
        if p["flag_type"] == "possible_duplicate":
            for e in p["evidence_txn_ids"]:
                row = conn.execute("SELECT posted_on, amount_cents, description FROM transactions WHERE id=?", (e,)).fetchone()
                assert (row[0], row[1]) == (t["posted_on"], t["amount_cents"]) and row[2].lower() == t["description"].lower()
        if p["flag_type"] == "unusually_large":
            import statistics
            vals = [abs(conn.execute("SELECT amount_cents FROM transactions WHERE id=?", (e,)).fetchone()[0]) for e in p["evidence_txn_ids"]]
            assert len(vals) >= 2 and abs(t["amount_cents"]) >= 3 * statistics.median(vals)


# ---- each defence must be tested on its own, because two of them overlap ---------------------------

def test_unlabeled_row_outside_the_batch_cannot_be_proposed(conn, club):
    inside, outside = add(conn, club, -100, "IN"), add(conn, club, -100, "OUT")
    ask = lambda t: call("propose_categorization", txn_id=t, category="Other", basis="description_keywords",
                         evidence_txn_ids=[], rationale="x")
    r = run_agent(conn, club, Script([tool_turn(ask(outside), ask(inside))]), only_ids=[inside])
    assert [p["txn_id"] for p in proposals(conn, club)] == [inside] and r.tool_errors == 1


def test_flag_on_a_row_outside_the_batch_is_refused(conn, club):
    """Separate from the categorization test on purpose: an earlier version of this check sat inside that test but never
    ran, because its only in-batch row already had a pending proposal, so the model got no turn and the assertion passed
    whatever the code did. Found by scripts/mutation_check.py."""
    inside, outside = add(conn, club, -100, "IN"), add(conn, club, -100, "OUT")
    flag = lambda t: call("propose_flag", txn_id=t, flag_type="needs_review", evidence_txn_ids=[], rationale="x")
    r = run_agent(conn, club, Script([tool_turn(flag(outside), flag(inside))]), only_ids=[inside])
    flagged = [p["txn_id"] for p in proposals(conn, club) if p["kind"] == "flag"]
    assert flagged == [inside] and r.tool_errors == 1


def test_row_labeled_by_a_human_mid_run_is_not_proposed(conn, club):
    t = add(conn, club, -100, "X")

    class Racy(Script):
        def step(self, system, messages, tools):
            if len(self.seen) == 1:                       # a human labels it between the model's turns
                ledger.label_transaction(conn, club, t, "Other", None, "human:someone")
            return super().step(system, messages, tools)

    m = Racy([tool_turn(call("search_ledger", query="XX")),
              tool_turn(call("propose_categorization", txn_id=t, category="Travel", basis="description_keywords",
                             evidence_txn_ids=[], rationale="x"))])
    r = run_agent(conn, club, m)
    assert r.proposals == 0 and r.tool_errors == 1

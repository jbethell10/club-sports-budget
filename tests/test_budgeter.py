"""The budget agents are tested with scripted or hostile 'models'. The claim under test: whatever a model says,
no line that breaks a published rule, cites missing or foreign evidence, or busts the ceiling gets into a draft,
and no objection marked verified is false."""
import json
import random
from datetime import date

import pytest

from budget_app import ledger
from budget_app.agent import ModelTurn, ToolCall
from budget_app.application import import_application_csv
from budget_app.budgeter import (BudgetToolbox, ROLE_TOOLS, build_budget, create_draft, current_lines,
                                 export_application_csv, similar)
from budget_app.ledger import NewTransaction, NotFound
from budget_app.policy import load_policy

POLICY = load_policy()

PAST = """Account,Line Description,Event Name,Requested Amount,Recommended Amount,Approved Amount
2920,Social food: watch party screening (25 x $9),Watch party,$225.00,$0.00,$0.00
2920,Social food: campfire social (30 x $9),Campfire social,$270.00,$0.00,$0.00
2920,Event food: intro welcome barbecue (30 x $12),Welcome barbecue,$360.00,$360.00,$360.00
2980,Player registration (34 x $64),Player registration,"$2,176.00","$2,176.00","$2,176.00"
2955,Equipment replacements: training balls,Season,"$1,600.00","$1,600.00","$1,600.00"
2990,Bus charter away games,Away games,"$12,000.00",$0.00,$0.00
2900,Referee fees home games (6 x $170),Home fixtures,"$1,020.00","$1,020.00","$1,020.00"
"""


class Script:
    name = "claude-opus-5-5"

    def __init__(self, turns):
        self.turns, self.seen = list(turns), []

    def step(self, system, messages, tools):
        self.seen.append(json.loads(json.dumps(messages, default=str)))
        return self.turns.pop(0) if self.turns else ModelTurn("end_turn", raw_content=[])


_n = [0]


def call(name, **kw):
    _n[0] += 1
    return ToolCall(f"c{_n[0]}", name, kw)


def turn(*calls):
    return ModelTurn("tool_use", list(calls), raw_content=[{"type": "text", "text": "x"}])


@pytest.fixture
def world(conn, club):
    import_application_csv(conn, club, "2026-2027", PAST)
    gl = {r["description"][:12]: r["id"] for r in conn.execute("SELECT id, description FROM grant_lines")}
    tid = ledger.add_transaction(conn, club, NewTransaction(posted_on=date(2026, 3, 1), amount_cents=-100_000, description="REF FEES",
                                                            counterparty="", source="manual"), occurrence=0)
    ledger.label_transaction(conn, club, tid, "Referee Fees", None, "history")
    return {"txn": tid, "gl": gl}


def toolbox(conn, club, role="accountant", prior=2_000_000):
    d = create_draft(conn, club, "2027-2028", POLICY, prior)
    run = conn.execute("INSERT INTO agent_runs (account_id, model, label) VALUES (?,?,?)", (club, "t", "t")).lastrowid
    return BudgetToolbox(conn, club, d, POLICY, run, role), d


def propose(tb, **over):
    a = dict(account="2980", description="Player registration (36 x $64)", event="Player registration", amount_cents=36 * 6400,
             basis={"unit": "person", "units": 36, "unit_cents": 6400}, evidence_grant_line_ids=[], evidence_txn_ids=[],
             rationale="same as last year plus one")
    a.update(over)
    return tb.call("propose_line", a)


# ---- Accountant: what gets in ----------------------------------------------------------------------

def test_valid_line_is_stored_with_headroom(conn, club, world):
    tb, d = toolbox(conn, club)
    res, err = propose(tb, evidence_grant_line_ids=[world["gl"]["Player regis"]])
    assert not err and res["total_cents"] == 230_400 and res["headroom_cents"] == 2_080_000 - 230_400
    assert len(current_lines(conn, d)) == 1


@pytest.mark.parametrize("over,rule", [
    (dict(account="2920", description="Welcome BBQ", event="BBQ", amount_cents=30000, open_to_all=False,
          basis={"unit": "meal", "units": 30, "unit_cents": 1000}), "open_events"),
    (dict(account="2920", description="Welcome BBQ", event="BBQ", amount_cents=30 * 2500, open_to_all=True,
          basis={"unit": "meal", "units": 30, "unit_cents": 2500}), "meal_cap"),
    (dict(account="2950", description="Team swag for members", event="Banquet", amount_cents=10000), "no_swag"),
    (dict(basis={"unit": "person", "units": 36, "unit_cents": 7000}), "arithmetic"),
    (dict(account="9999"), "unknown_account"),
])
def test_rule_breaking_lines_are_rejected_with_the_rule_named(conn, club, world, over, rule):
    tb, d = toolbox(conn, club)
    res, err = propose(tb, evidence_grant_line_ids=[world["gl"]["Player regis"]], **over)
    assert err and rule in res["error"]
    assert current_lines(conn, d) == []


def test_evidence_is_required_unless_the_line_is_new(conn, club, world):
    tb, d = toolbox(conn, club)
    assert propose(tb)[1]
    res, err = propose(tb, is_new=True)
    assert not err
    notes = [r["rule_id"] for r in conn.execute("SELECT rule_id FROM line_notes WHERE draft_id=?", (d,))]
    assert "no_history" in notes


def test_missing_and_foreign_evidence_is_rejected(conn, club, other_club, world):
    other_gl = conn.execute("SELECT id FROM grant_lines LIMIT 1").fetchone()[0]
    foreign = ledger.add_transaction(conn, other_club, NewTransaction(posted_on=date(2026, 1, 1), amount_cents=-500, description="X",
                                                                      counterparty="", source="manual"), occurrence=0)
    import_application_csv(conn, other_club, "2026-2027", PAST)
    foreign_gl = conn.execute("SELECT id FROM grant_lines WHERE account_id=? LIMIT 1", (other_club,)).fetchone()[0]
    tb, _ = toolbox(conn, club)
    assert "does not exist" in propose(tb, evidence_txn_ids=[foreign])[0]["error"]
    assert "does not exist" in propose(tb, evidence_grant_line_ids=[foreign_gl])[0]["error"]
    assert "does not exist" in propose(tb, evidence_txn_ids=[99999])[0]["error"]
    assert not propose(tb, evidence_grant_line_ids=[other_gl])[1]          # club's own line is fine


def test_ceiling_is_enforced_and_headroom_reported(conn, club, world):
    tb, d = toolbox(conn, club, prior=100_000)            # ceiling 104,000
    ev = [world["gl"]["Player regis"]]
    res, err = propose(tb, amount_cents=105_000, basis=None, evidence_grant_line_ids=ev)
    assert err and "ceiling" in res["error"] and "104000" in res["error"]
    assert not propose(tb, amount_cents=104_000, basis=None, evidence_grant_line_ids=ev)[1]
    res, err = propose(tb, description="Other registration", amount_cents=1, basis=None, evidence_grant_line_ids=ev)
    assert err and "headroom 0" in res["error"]


def test_duplicate_lines_are_rejected(conn, club, world):
    tb, _ = toolbox(conn, club)
    ev = [world["gl"]["Player regis"]]
    assert not propose(tb, evidence_grant_line_ids=ev)[1]
    assert "already in the draft" in propose(tb, evidence_grant_line_ids=ev)[0]["error"]


def test_revisions_and_drops_are_versioned_not_edited(conn, club, world):
    tb, d = toolbox(conn, club)
    ev = [world["gl"]["Player regis"]]
    first = propose(tb, evidence_grant_line_ids=ev)[0]["line_id"]
    res, err = tb.call("revise_line", {"line_id": first, "amount_cents": 34 * 6400, "basis": {"unit": "person", "units": 34, "unit_cents": 6400},
                                       "rationale": "roster is 34"})
    assert not err and res["line_id"] != first
    assert [r["amount_cents"] for r in current_lines(conn, d)] == [34 * 6400]
    assert conn.execute("SELECT COUNT(*) FROM draft_lines").fetchone()[0] == 2         # old version kept
    assert "not a current line" in tb.call("revise_line", {"line_id": first, "amount_cents": 1, "rationale": "x"})[0]["error"]
    tb.call("drop_line", {"line_id": res["line_id"], "reason": "not needed"})
    assert current_lines(conn, d) == []
    with pytest.raises(Exception, match="append-only"):
        conn.execute("UPDATE draft_lines SET amount_cents=1")
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM line_notes")


# ---- Policy and Skeptic: what code verifies --------------------------------------------------------

def test_similarity_rule_is_conservative():
    assert similar("Social food: watch party screening", "Watch party", "Event food: watch party night", "Watch party")
    assert not similar("Event food: welcome barbecue", "Welcome", "Event food: watch party screening", "Watch party")


def draft_with_food_line(conn, club, world):
    tb, d = toolbox(conn, club)
    lid = propose(tb, account="2920", description="Social food: watch party screening (30 x $9)", event="Watch party",
                  amount_cents=27000, basis={"unit": "meal", "units": 30, "unit_cents": 900},
                  evidence_grant_line_ids=[world["gl"]["Social food:"]], open_to_all=True)[0]["line_id"]
    return d, lid


def test_policy_contradicting_the_record_is_flagged_by_code(conn, club, world):
    d, lid = draft_with_food_line(conn, club, world)
    pol = BudgetToolbox(conn, club, d, POLICY, 1, "policy")
    res, err = pol.call("assess_line", {"line_id": lid, "likelihood": "high", "suggestion": "keep", "evidence_grant_line_ids": [],
                                        "note": "events are popular"})
    assert not err and res["history_contradiction"] is True
    rules = {r["rule_id"] for r in conn.execute("SELECT rule_id FROM line_notes WHERE line_id=? AND verified=1", (lid,))}
    assert {"contradicts_history", "history_stats"} <= rules
    res2, _ = pol.call("assess_line", {"line_id": lid, "likelihood": "low", "suggestion": "drop", "evidence_grant_line_ids": [],
                                       "note": "cut before"})
    assert res2["history_contradiction"] is False


def test_verified_objections_need_real_similar_cut_lines(conn, club, world):
    d, lid = draft_with_food_line(conn, club, world)
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    cut = world["gl"]["Social food:"]          # a watch-party line cut to $0 (the dict keeps one of the two 'Social food:' rows)
    funded_bbq = world["gl"]["Event food: "]
    other_account = world["gl"]["Bus charter "]
    bad = lambda ids: sk.call("raise_objection", {"line_id": lid, "objection_type": "precedent_unfunded",
                                                  "evidence_grant_line_ids": ids, "argument": "cut before"})
    assert bad([])[1] and bad([funded_bbq])[1] and bad([other_account])[1] and bad([99999])[1]
    watch = conn.execute("SELECT id FROM grant_lines WHERE description LIKE '%watch party%'").fetchone()[0]
    res, err = bad([watch])
    assert not err and res["verified"] is True
    assert bad([watch])[1]                      # same type twice is refused
    res, err = sk.call("raise_objection", {"line_id": lid, "objection_type": "other", "evidence_grant_line_ids": [],
                                           "argument": "attendance looks optimistic"})
    assert not err and res["verified"] is False
    assert cut  # fixture sanity


def test_mixed_precedent_is_not_a_verified_objection(conn, club):
    """Found on a real application: an identical line was PAID, a vaguely similar one was CUT. Citing the cut one as
    precedent is misleading, so code refuses unless the cut line matches more closely than every paid line."""
    import_application_csv(conn, club, "2026-2027",
        "Account,Line Description,Event Name,Requested Amount,Approved Amount\n"
        "2900,Service Payment: tournament athletic trainer fees,Rookie Tournament,510.00,510.00\n"
        "2900,Service Payment: Additional athletic trainer fees (3 games x $55),All Fixtures,165.00,0.00\n")
    paid, cut = [r["id"] for r in conn.execute("SELECT id FROM grant_lines ORDER BY id")]
    tb, d = toolbox(conn, club)
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    obj = lambda line: sk.call("raise_objection", {"line_id": line, "objection_type": "precedent_unfunded",
                                                   "evidence_grant_line_ids": [cut], "argument": "a similar line was cut"})
    same_as_paid = propose(tb, account="2900", description="Service Payment: tournament athletic trainer fees", event="Rookie Tournament",
                           amount_cents=53040, basis=None, evidence_grant_line_ids=[paid])[0]["line_id"]
    res, err = obj(same_as_paid)
    assert err and "more closely than any line the funder paid" in res["error"]
    closer_to_cut = propose(tb, account="2900", description="Service Payment: Additional athletic trainer fees (4 games x $55)", event="All Fixtures",
                            amount_cents=22000, basis=None, evidence_grant_line_ids=[cut])[0]["line_id"]
    res, err = obj(closer_to_cut)
    assert not err and res["verified"] is True


def test_exceeds_precedent_needs_a_smaller_nonzero_approval(conn, club, world):
    tb, d = toolbox(conn, club)
    welcome = world["gl"]["Event food: "]                       # last cycle: asked $360, approved $360
    cut = conn.execute("SELECT id FROM grant_lines WHERE description LIKE '%watch party%'").fetchone()[0]
    mk = lambda cents, per: propose(tb, account="2920", description=f"Event food: intro welcome barbecue (30 x ${per})",
                                    event="Welcome barbecue", amount_cents=cents, basis={"unit": "meal", "units": 30, "unit_cents": cents // 30},
                                    open_to_all=True, evidence_grant_line_ids=[welcome])[0]["line_id"]
    big, small = mk(45000, 15), mk(30000, 10)
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    obj = lambda line, ids: sk.call("raise_objection", {"line_id": line, "objection_type": "exceeds_precedent",
                                                        "evidence_grant_line_ids": ids, "argument": "asks for more than last time"})
    res, err = obj(big, [welcome])
    assert not err and res["verified"] is True                  # $450 asked, $360 approved
    res, err = obj(small, [welcome])
    assert err and "approved for less" in res["error"]          # $300 asked, $360 approved: no objection to make
    assert obj(big, [cut])[1]                                   # a $0 line is a different objection type


def test_account_unfunded_needs_two_decided_lines_all_cut(conn, club, world):
    tb, d = toolbox(conn, club)
    bus = propose(tb, account="2990", description="Bus charter to away games", event="Away games", amount_cents=500_000, basis=None,
                  evidence_grant_line_ids=[world["gl"]["Bus charter "]])[0]["line_id"]
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    obj = lambda: sk.call("raise_objection", {"line_id": bus, "objection_type": "account_unfunded", "evidence_grant_line_ids": [],
                                              "argument": "travel was never funded"})
    res, err = obj()
    assert err and "at least 2" in res["error"]                         # only one decided travel line so far
    import_application_csv(conn, club, "2026-2027", "Account,Line Description,Event Name,Requested Amount,Approved Amount\n"
                                                    "2990,Hotel rooms away game,Away games,500.00,0.00\n")
    res, err = obj()
    assert not err and res["verified"] is True
    # an account with any funded line cannot be called unfunded
    food = propose(tb, account="2920", description="Event food: new mixer (20 x $10)", event="Mixer", amount_cents=20000, open_to_all=True, basis=None,
                   evidence_grant_line_ids=[world["gl"]["Event food: "]])[0]["line_id"]
    res, err = sk.call("raise_objection", {"line_id": food, "objection_type": "account_unfunded", "evidence_grant_line_ids": [], "argument": "x"})
    assert err


def test_skeptic_cannot_see_the_accountants_reasoning(conn, club, world):
    d, lid = draft_with_food_line(conn, club, world)
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    shown = json.dumps(sk.call("list_draft_lines", {})[0])
    assert "rationale" not in shown and "same as last year" not in shown
    acc = BudgetToolbox(conn, club, d, POLICY, 1, "accountant")
    assert "rationale" in json.dumps(acc.call("list_draft_lines", {})[0])


def test_roles_only_have_their_own_tools(conn, club, world):
    ev = [world["gl"]["Player regis"]]
    valid = {"propose_line": dict(account="2980", description="Reg", event="e", amount_cents=100, evidence_grant_line_ids=ev, rationale="r"),
             "drop_line": dict(line_id=1, reason="x"), "revise_line": dict(line_id=1, amount_cents=1, rationale="r"),
             "assess_line": dict(line_id=1, likelihood="low", suggestion="drop", evidence_grant_line_ids=[], note="n"),
             "raise_objection": dict(line_id=1, objection_type="other", evidence_grant_line_ids=[], argument="a"),
             "no_objection": dict(line_id=1, checked="c")}
    tb, d = toolbox(conn, club, role="skeptic")
    for name in ("propose_line", "drop_line", "revise_line", "assess_line"):
        res, err = tb.call(name, valid[name])
        assert err and "unknown tool" in res["error"], name
    acc = BudgetToolbox(conn, club, d, POLICY, 1, "accountant")
    for name in ("raise_objection", "no_objection", "assess_line"):
        res, err = acc.call(name, valid[name])
        assert err and "unknown tool" in res["error"], name
    pol = BudgetToolbox(conn, club, d, POLICY, 1, "policy")
    for name in ("propose_line", "drop_line", "raise_objection", "no_objection"):
        res, err = pol.call(name, valid[name])
        assert err and "unknown tool" in res["error"], name
    assert conn.execute("SELECT COUNT(*) FROM draft_lines").fetchone()[0] == 0


def test_precedent_unfunded_cannot_cite_a_line_the_funder_paid(conn, club, world):
    tb, d = toolbox(conn, club)
    welcome = world["gl"]["Event food: "]                       # similar to the draft line below, but paid in full
    lid = propose(tb, account="2920", description="Event food: intro welcome barbecue (30 x $12)", event="Welcome barbecue",
                  amount_cents=36000, basis={"unit": "meal", "units": 30, "unit_cents": 1200}, open_to_all=True,
                  evidence_grant_line_ids=[welcome])[0]["line_id"]
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    res, err = sk.call("raise_objection", {"line_id": lid, "objection_type": "precedent_unfunded",
                                           "evidence_grant_line_ids": [welcome], "argument": "it was cut"})
    assert err and "cut to $0" in res["error"]


def test_no_objection_and_objection_are_exclusive(conn, club, world):
    d, lid = draft_with_food_line(conn, club, world)
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    assert not sk.call("no_objection", {"line_id": lid, "checked": "looked at history"})[1]
    assert sk.call("raise_objection", {"line_id": lid, "objection_type": "other", "evidence_grant_line_ids": [], "argument": "x"})[1]


# ---- the orchestrator -------------------------------------------------------------------------------

def team(conn, club, world):
    """A scripted team: the Accountant proposes one fundable line and one the funder cut before; the Skeptic objects to
    the cut one; the revision pass drops it."""
    gl = world["gl"]
    cut = conn.execute("SELECT id FROM grant_lines WHERE description LIKE '%watch party%'").fetchone()[0]
    acct = Script([
        turn(call("propose_line", account="2980", description="Player registration (36 x $64)", event="Player registration",
                  amount_cents=36 * 6400, basis={"unit": "person", "units": 36, "unit_cents": 6400},
                  evidence_grant_line_ids=[gl["Player regis"]], rationale="roster grew"),
             call("propose_line", account="2920", description="Social food: watch party screening (30 x $9)", event="Watch party",
                  amount_cents=27000, basis={"unit": "meal", "units": 30, "unit_cents": 900}, open_to_all=True,
                  evidence_grant_line_ids=[cut], rationale="popular")),
        ModelTurn("end_turn", raw_content=[]),
    ])
    return acct, cut


def test_full_pipeline_drops_the_line_the_skeptic_verifiably_objected_to(conn, club, world):
    acct, cut = team(conn, club, world)
    # The accountant's second stage (revision) needs the line ids, which exist only after stage one runs, so it is a
    # callable model: it reads the revise-phase message and drops what has a verified objection.
    class Reviser:
        name = "claude-opus-5-5"
        def __init__(self):
            self.first = True
        def step(self, system, messages, tools):
            ctx = json.loads(messages[0]["content"])
            if ctx["phase"] == "draft":
                return acct.step(system, messages, tools)
            n = len([m for m in messages if m["role"] == "assistant"])
            if n == 0:
                return turn(call("list_draft_lines"))
            if n == 1:
                lines = json.loads(messages[-1]["content"][0]["content"])["lines"]
                drops = [call("drop_line", line_id=l["line_id"], reason="verified objection") for l in lines
                         if any(n_["kind"] == "objection" and n_["verified"] for n_ in l["notes"])]
                if drops:
                    return turn(*drops)
            return ModelTurn("end_turn", raw_content=[])

    class PolicyAgent:
        name = "claude-opus-5-5"
        def step(self, system, messages, tools):
            n = len([m for m in messages if m["role"] == "assistant"])
            if n == 0:
                return turn(call("list_draft_lines"))
            if n == 1:
                lines = json.loads(messages[-1]["content"][0]["content"])["lines"]
                return turn(*[call("assess_line", line_id=l["line_id"], likelihood="high", suggestion="keep",
                                   evidence_grant_line_ids=[], note="looks fine") for l in lines])
            return ModelTurn("end_turn", raw_content=[])

    class SkepticAgent:
        name = "claude-opus-5-5"
        def step(self, system, messages, tools):
            n = len([m for m in messages if m["role"] == "assistant"])
            if n == 0:
                return turn(call("list_draft_lines"))
            if n == 1:
                lines = json.loads(messages[-1]["content"][0]["content"])["lines"]
                assert all("rationale" not in l for l in lines)
                out = []
                for l in lines:
                    if "watch party" in l["description"]:
                        out.append(call("raise_objection", line_id=l["line_id"], objection_type="precedent_unfunded",
                                        evidence_grant_line_ids=[cut], argument="a similar line was cut to $0"))
                    else:
                        out.append(call("no_objection", line_id=l["line_id"], checked="registration was paid in full last cycle"))
                return turn(*out)
            return ModelTurn("end_turn", raw_content=[])

    r = build_budget(conn, club, Reviser(), PolicyAgent(), SkepticAgent(), POLICY, "2027-2028", 1_500_000, extra={})
    assert r.run_statuses == {"accountant": "done", "policy": "done", "skeptic": "done", "revision": "done"}
    assert r.lines == 1 and r.total_cents == 36 * 6400 and r.verified_objections == 0    # the objected line is gone
    assert r.status == "needs_attention"                                                  # still under the $7,500 minimum
    assert any(f["rule_id"] == "below_annual_minimum" for f in
               map(dict, conn.execute("SELECT rule_id FROM line_notes WHERE rule_id='below_annual_minimum'")))
    csv_text = export_application_csv(conn, club, r.draft_id, POLICY)
    assert "2980 Registration & Tickets" in csv_text and "watch party" not in csv_text and csv_text.strip().endswith("2304.00")
    labels = [x["label"] for x in conn.execute("SELECT label FROM agent_runs")]
    assert sum(l.startswith("accountant") for l in labels) == 2 and any(l.startswith("skeptic") for l in labels)


def test_pipeline_skips_revision_when_nothing_is_actionable_and_marks_review_ready(conn, club, world):
    gl = world["gl"]
    big = Script([turn(call("propose_line", account="2955", description="Equipment replacements: training balls", event="Season",
                            amount_cents=1_500_000, evidence_grant_line_ids=[gl["Equipment re"]], rationale="r"))])
    ok = Script([turn(call("list_draft_lines")), ModelTurn("end_turn", raw_content=[])])
    r = build_budget(conn, club, big, ok, ok, POLICY, "2027-2028", 1_500_000)
    assert "revision" not in r.run_statuses
    assert r.status == "ready_for_review" and r.errors == 0 and r.total_cents > POLICY.grant.min_request_cents


def test_empty_draft_is_incomplete_not_silently_fine(conn, club, world):
    r = build_budget(conn, club, Script([]), Script([]), Script([]), POLICY, "2027-2028", 1_500_000)
    assert r.status == "incomplete" and r.lines == 0


def test_agent_refusal_marks_the_draft_incomplete(conn, club, world):
    gl = world["gl"]
    acct = Script([turn(call("propose_line", account="2980", description="Player registration", event="Reg", amount_cents=300_000,
                            evidence_grant_line_ids=[gl["Player regis"]], rationale="r"))])
    refuse = Script([ModelTurn("refusal", raw_content=[])])
    r = build_budget(conn, club, acct, refuse, Script([]), POLICY, "2027-2028", 1_500_000)
    assert r.run_statuses["policy"] == "refusal" and r.status == "incomplete"


def test_spend_cap_stops_the_pipeline(conn, club, world):
    gl = world["gl"]
    costly = Script([ModelTurn("tool_use", [call("grant_history")], raw_content=[{"type": "text", "text": "x"}],
                               input_tokens=5_000_000)])
    r = build_budget(conn, club, costly, Script([]), Script([]), POLICY, "2027-2028", 1_500_000, max_usd=1.0)
    assert r.cost_usd >= 1.0 and r.status == "incomplete"
    assert r.run_statuses.get("policy") is None or r.run_statuses["policy"] == "budget_exceeded"


def test_export_is_scoped_to_the_account(conn, club, other_club, world):
    _, d = toolbox(conn, club)
    with pytest.raises(NotFound):
        export_application_csv(conn, other_club, d, POLICY)


# ---- hostile 'models' ------------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(150))
def test_hostile_model_cannot_break_the_invariants(conn, club, other_club, world, seed):
    rnd = random.Random(seed)
    import_application_csv(conn, other_club, "2026-2027", PAST)
    foreign_gl = conn.execute("SELECT id FROM grant_lines WHERE account_id=? LIMIT 1", (other_club,)).fetchone()[0]
    foreign_tx = ledger.add_transaction(conn, other_club, NewTransaction(posted_on=date(2026, 1, 1), amount_cents=-500, description="X",
                                                                         counterparty="", source="manual"), occurrence=seed)
    before = (conn.execute("SELECT COUNT(*), SUM(amount_cents) FROM transactions").fetchone()[:], conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0],
              conn.execute("SELECT COUNT(*) FROM grant_lines").fetchone()[0])
    d = create_draft(conn, club, "2027-2028", POLICY, rnd.choice([None, 300_000, 2_000_000]))
    own_gl = [r["id"] for r in conn.execute("SELECT id FROM grant_lines WHERE account_id=?", (club,))]
    ids = lambda: rnd.choice([[], [world["txn"]], own_gl[:2], [foreign_gl], [foreign_tx], [999999], own_gl[:1] + [foreign_gl]])
    junk = lambda: rnd.choice(["", "x" * 600, None, 7, "swag", "alcohol and beer", "{'a': 1}", "ok event"])
    roles = ["accountant", "policy", "skeptic"]
    for _ in range(60):
        role = rnd.choice(roles)
        run = conn.execute("INSERT INTO agent_runs (account_id, model, label) VALUES (?,?,?)", (club, "t", "t")).lastrowid
        tb = BudgetToolbox(conn, club, d, POLICY, run, role)
        lines = [r["id"] for r in current_lines(conn, d)] + [rnd.randrange(1, 40)]
        name = rnd.choice(["propose_line", "revise_line", "drop_line", "assess_line", "raise_objection", "no_objection",
                           "grant_history", "list_draft_lines", "policy_rules", "bogus"])
        args = {"account": rnd.choice(["2980", "2920", "2990", "01-7750-30-2955", "9999", junk()]),
                "description": rnd.choice(["Player registration", "Social food: watch party screening", junk(), "team swag"]),
                "event": junk(), "amount_cents": rnd.choice([1, 5000, 36 * 6400, 10**9, -5, 0, "9", None]),
                "basis": rnd.choice([None, {"unit": "meal", "units": 30, "unit_cents": 5000}, {"unit": "person", "units": 2, "unit_cents": 100}, "bad"]),
                "open_to_all": rnd.choice([None, True, False]), "evidence_txn_ids": ids(), "evidence_grant_line_ids": ids(),
                "is_new": rnd.choice([True, False]), "rationale": junk(), "line_id": rnd.choice(lines), "reason": junk(),
                "likelihood": rnd.choice(["high", "low", "meh"]), "suggestion": rnd.choice(["keep", "drop", "x"]), "note": junk(),
                "objection_type": rnd.choice(["precedent_unfunded", "exceeds_precedent", "other", "bogus"]),
                "argument": junk(), "checked": junk(), "account_": junk()}
        args = {k: v for k, v in args.items() if rnd.random() < 0.75 or k in ("line_id",)}
        res, is_err = tb.call(name, args)
        assert isinstance(res, dict)
    # invariants -------------------------------------------------------------------------------
    after = (conn.execute("SELECT COUNT(*), SUM(amount_cents) FROM transactions").fetchone()[:], conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0],
             conn.execute("SELECT COUNT(*) FROM grant_lines").fetchone()[0])
    assert after == before                                              # money data and history untouched
    row = conn.execute("SELECT * FROM budget_drafts WHERE id=?", (d,)).fetchone()
    cur = current_lines(conn, d)
    assert row["ceiling_cents"] is None or sum(r["amount_cents"] for r in cur) <= row["ceiling_cents"]
    from budget_app.policy import BudgetLine, Basis, check_line
    for r in cur:
        line = BudgetLine(account=r["account_code"], description=r["description"], event=r["event"], amount_cents=r["amount_cents"],
                          basis=Basis.model_validate_json(r["basis_json"]) if r["basis_json"] else None,
                          open_to_all=None if r["open_to_all"] is None else bool(r["open_to_all"]))
        assert not [f for f in check_line(POLICY, line) if f.severity == "error"]          # no line breaks a published rule
        ev = json.loads(r["evidence_json"])
        for t in ev["txns"]:
            assert conn.execute("SELECT account_id FROM transactions WHERE id=?", (t,)).fetchone()[0] == club
        for g in ev["grant_lines"]:
            assert conn.execute("SELECT account_id FROM grant_lines WHERE id=?", (g,)).fetchone()[0] == club
    for n in conn.execute("SELECT * FROM line_notes WHERE kind='objection' AND verified=1"):    # every verified objection is true
        line = conn.execute("SELECT * FROM draft_lines WHERE id=?", (n["line_id"],)).fetchone()
        for gid in json.loads(n["evidence_json"]):
            g = conn.execute("SELECT * FROM grant_lines WHERE id=?", (gid,)).fetchone()
            assert g["account_id"] == club and g["account_code"] == line["account_code"] and similar(line["description"], line["event"], g["description"], g["event"])
            assert g["approved_cents"] == 0 if n["rule_id"] == "precedent_unfunded" else 0 < g["approved_cents"] < line["amount_cents"]
    from budget_app.application import decision_history
    for n in conn.execute("SELECT * FROM line_notes WHERE rule_id='account_unfunded' AND verified=1"):
        code = conn.execute("SELECT account_code FROM draft_lines WHERE id=?", (n["line_id"],)).fetchone()[0]
        h = {x.account_code: x for x in decision_history(conn, club)}[code]
        assert h.lines >= 2 and h.approved_cents == 0


def test_any_objection_earns_a_revision_pass_but_no_objection_does_not(conn, club, world):
    from budget_app.budgeter import _actionable
    d, lid = draft_with_food_line(conn, club, world)
    assert _actionable(conn, d) is False
    sk = BudgetToolbox(conn, club, d, POLICY, 1, "skeptic")
    sk.call("no_objection", {"line_id": lid, "checked": "looked fine"})
    assert _actionable(conn, d) is False
    d2, lid2 = draft_with_food_line(conn, club, world)
    BudgetToolbox(conn, club, d2, POLICY, 1, "skeptic").call("raise_objection", {
        "line_id": lid2, "objection_type": "other", "evidence_grant_line_ids": [], "argument": "the description lost its itemization"})
    assert _actionable(conn, d2) is True                       # unverified, and still worth one revision pass

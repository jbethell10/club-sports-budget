"""Rule search, the Researcher, and the graph. The claims under test: another club's history never comes back from a search,
no citation is stored unless its quote is really in a source the agent retrieved, and no draft is approved by anything but a
person. Search runs with a tiny offline embedder, so no test downloads a model; evals/run_retrieval_eval.py scores the real one."""
import random
import zlib

import pytest

from budget_app.agent import ModelTurn, ToolCall
from budget_app.application import import_application_csv
from budget_app.budgeter import build_budget, create_draft, current_lines
from budget_app.graph import Team, build_graph, checkpointer, continue_after_crash, resume, start
from budget_app.ledger import NotFound
from budget_app.policy import Basis, BudgetLine, governing_rules, load_policy
from budget_app.research import RagToolbox, coverage_gaps
from budget_app.retrieval import Chunk, RuleIndex, _tokens, build_index, fuse, parse_handbook
from evals.budget_world import build_world
from evals.scripted_budget import Accountant, PolicyAgent, Researcher, Skeptic

POLICY = load_policy("example_funder")
FOOD = "2920,Social food: watch party,Watch party,225.00,0.00\n"
HEAD = "Account,Line Description,Event Name,Requested Amount,Approved Amount\n"


def embed(texts):
    """Bag of hashed words: not semantic, but deterministic and offline."""
    out = []
    for t in texts:
        v = [0.0] * 128
        for w in _tokens(t):
            v[zlib.crc32(w.encode()) % 128] += 1.0
        out.append(v if any(v) else [1.0] * 128)
    return out


def box(conn, club, role="researcher", draft=None):
    draft = draft or create_draft(conn, club, "2027-2028", POLICY, 2_000_000)
    run = conn.execute("INSERT INTO agent_runs (account_id, model) VALUES (?, 't')", (club,)).lastrowid
    return RagToolbox(conn, club, draft, POLICY, run, role, build_index(conn, club, POLICY, embed)), draft


def add_line(conn, club, draft, **over):
    a = dict(account="2920", description="Welcome barbecue", event="Welcome", amount_cents=36000, open_to_all=True,
             basis={"unit": "meal", "units": 30, "unit_cents": 1200}, is_new=True, rationale="SECRET REASON")
    a.update(over)
    res, err = box(conn, club, "accountant", draft)[0].call("propose_line", a)
    assert not err, res
    return res["line_id"]


# ---- search ------------------------------------------------------------------------------------------

def test_handbook_sections_become_chunks_with_their_accounts():
    chunks = parse_handbook("# T\nintro\n## 1.1 One\nAccounts: 2920, 2955\nFirst\nrule.\n## 1.2 Two\nEverywhere.")
    assert [(c.id, c.accounts, c.text) for c in chunks] == [("hb:1.1", ["2920", "2955"], "First rule."), ("hb:1.2", ["*"], "Everywhere.")]
    with pytest.raises(ValueError, match="unique"):
        parse_handbook("## 1 A\nx\n## 1 B\ny")


def test_search_never_returns_another_clubs_history_or_another_accounts_rules(conn, club, other_club):
    for c in (club, other_club):
        import_application_csv(conn, c, "2026-2027", HEAD + FOOD)
    mine = Chunk(id="past:mine", kind="past", title="t", text="watch party food", accounts=["2920"], club_id=club)
    theirs = Chunk(id="past:theirs", kind="past", title="t", text="watch party food", accounts=["2920"], club_id=other_club)
    travel = Chunk(id="hb:9", kind="handbook", title="t", text="watch party food", accounts=["2990"])
    ix = RuleIndex([mine, theirs, travel], embed)
    for mode in ("hybrid", "meaning", "words"):
        assert [c.id for c in ix.search("watch party food", "2920", kinds=("past", "handbook"), club_id=club, mode=mode)] == ["past:mine"]
        assert ix.search("watch party food", "2920", kinds=("past", "handbook"), mode=mode) == []       # no club given: no history
    built = build_index(conn, club, POLICY, embed)
    assert {c.club_id for c in built.chunks.values() if c.kind == "past"} == {club}


def test_fusion_rewards_agreement_between_the_two_rankers():
    assert fuse(["a", "b", "c"], ["b", "d"])[0] == "b"


# ---- what code demands of a citation -------------------------------------------------------------------

def test_citation_needs_a_retrieved_source_the_right_account_and_an_exact_quote(conn, club):
    tb, d = box(conn, club)
    food = add_line(conn, club, d)
    quote = "One welcome event each autumn may be covered in full."
    cite = lambda **o: tb.call("cite_rule", {"line_id": food, "source_id": "hb:3.1", "quote": quote, "why": "w", **o})
    assert "did not come back" in cite()[0]["error"]                                         # real source, never searched for
    tb.call("search_rules", {"query": "welcome event food", "account": "2920", "limit": 8})
    assert "did not come back" in cite(source_id="hb:99")[0]["error"]
    assert "word for word" in cite(quote="One welcome event each autumn is covered in full.")[0]["error"]
    tb.call("search_rules", {"query": "driving vehicles", "account": "2990", "limit": 8})
    assert "applies to accounts" in cite(source_id="hb:7.3", quote="Drivers of rented vehicles must be over 21")[0]["error"]
    assert conn.execute("SELECT COUNT(*) FROM rule_citations").fetchone()[0] == 0
    assert cite()[1] is False
    assert "already cited" in cite()[0]["error"]
    assert set(coverage_gaps(conn, d, POLICY)[0]["uncited_rules"]) == {"rule:meal_cap", "rule:open_events"}   # one citation isn't enough
    with pytest.raises(Exception, match="append-only"):
        conn.execute("UPDATE rule_citations SET quote='x'")


def test_no_rule_found_is_refused_when_a_rule_applies_or_nobody_looked(conn, club):
    tb, d = box(conn, club)
    food = add_line(conn, club, d)
    reg = add_line(conn, club, d, account="2980", description="Player registration", basis=None, open_to_all=None)
    claim = lambda line: tb.call("no_rule_found", {"line_id": line, "looked_for": "x"})
    assert "rule:meal_cap" in claim(food)[0]["error"]
    for q in ("player fees", "Player  FEES"):                                                 # the same search twice is one search
        tb.call("search_rules", {"query": q, "account": "2980"})
    assert "two different searches" in claim(reg)[0]["error"]
    tb.call("search_rules", {"query": "roster cost", "account": "2980"})
    assert claim(reg)[1] is False
    assert [g["line_id"] for g in coverage_gaps(conn, d, POLICY)] == [food]


def test_governing_rules_include_rules_the_line_passes():
    line = BudgetLine(account="2920", description="BBQ", event="x", amount_cents=1000, basis=Basis(unit="meal", units=1, unit_cents=1000), open_to_all=True)
    assert set(governing_rules(POLICY, line)) == {"meal_cap", "open_events"}
    assert "meal_cap" not in governing_rules(POLICY, line.model_copy(update={"basis": None}))
    assert governing_rules(POLICY, BudgetLine(account="2990", description="Snacks", amount_cents=1)) == []


def test_a_past_decision_does_not_count_as_a_rule(conn, club):
    import_application_csv(conn, club, "2026-2027", HEAD + "2980,Player registration,Reg,100.00,100.00\n")
    tb, d = box(conn, club)
    reg = add_line(conn, club, d, account="2980", description="Player registration", basis=None, open_to_all=None)
    hit = tb.call("search_past_lines", {"query": "player registration", "account": "2980"})[0]["results"][0]
    assert not tb.call("cite_rule", {"line_id": reg, "source_id": hit["source_id"], "quote": hit["text"], "why": "w"})[1]
    assert [g["line_id"] for g in coverage_gaps(conn, d, POLICY)] == [reg]


def test_each_role_gets_only_its_own_new_tools(conn, club):
    d = create_draft(conn, club, "2027-2028", POLICY, 2_000_000)
    add_line(conn, club, d)
    for role in ("accountant", "policy", "skeptic"):
        tb, _ = box(conn, club, role, d)
        assert "unknown tool" in tb.call("cite_rule", {"line_id": 1, "source_id": "hb:3.1", "quote": "x" * 20, "why": "w"})[0]["error"]
        assert {t["name"] for t in tb.tool_specs()} == set(tb.specs())
    researcher, _ = box(conn, club, "researcher", d)
    assert {t["name"] for t in researcher.tool_specs()} == set(researcher.specs())
    assert "unknown tool" in researcher.call("propose_line", {})[0]["error"]
    skeptic, _ = box(conn, club, "skeptic", d)
    assert "SECRET REASON" not in str(skeptic.call("list_draft_lines", {})) + str(skeptic.call("line_citations", {}))


# ---- the graph -----------------------------------------------------------------------------------------

def team(conn, club, **over):
    models = dict(accountant=Accountant("history"), researcher=Researcher(), policy_agent=PolicyAgent(), skeptic=Skeptic())
    return Team(conn, POLICY, build_index(conn, club, POLICY, embed), **{**models, **over})


def lines_of(conn, d):
    return [(r["account_code"], r["description"], r["amount_cents"]) for r in current_lines(conn, d)]


def status(conn, d):
    return conn.execute("SELECT status FROM budget_drafts WHERE id=?", (d,)).fetchone()[0]


def runs(conn, d):
    return [r[0].split(":")[0] for r in conn.execute("SELECT label FROM agent_runs WHERE label LIKE ? ORDER BY id", (f"%:draft{d}",))]


def test_graph_drafts_the_same_budget_as_the_plain_orchestrator_with_every_rule_cited():
    conn, club, prior, _ = build_world(0)
    plain = build_budget(conn, club, Accountant("history"), PolicyAgent(), Skeptic(), POLICY, "2027-2028", prior)
    t = team(conn, club)
    d = start(build_graph(t), t, club, "2027-2028", prior)
    assert lines_of(conn, d) == lines_of(conn, plain.draft_id) and status(conn, d) == plain.status == "ready_for_review"
    assert coverage_gaps(conn, d, POLICY) == []


class LazyResearcher:
    name = "lazy"

    def step(self, system, messages, tools):
        return ModelTurn("end_turn", raw_content=[])


def test_research_is_retried_once_then_a_human_is_told_and_approval_is_refused():
    conn, club, prior, _ = build_world(0)
    t = team(conn, club, researcher=LazyResearcher())
    g = build_graph(t)
    d = start(g, t, club, "2027-2028", prior)
    assert runs(conn, d) == ["accountant", "researcher", "researcher", "policy", "skeptic"]
    assert status(conn, d) == "needs_attention"
    n = conn.execute("SELECT COUNT(*) FROM line_notes WHERE rule_id='uncited_rule' AND draft_id=?", (d,)).fetchone()[0]
    assert n == len(current_lines(conn, d)) > 0
    with pytest.raises(ValueError, match="passed every check"):
        resume(g, t, club, d, "approve", "Pat")
    assert resume(g, t, club, d, "reject", "Pat", "cite the rules") == "rejected"             # the refused approval left it waiting


class Reviser(Accountant):
    """Shaves a dollar off the equipment line in the revision pass, which creates a new, uncited version of it."""

    def _revise(self, messages):
        if len(messages) == 1:
            return ModelTurn("tool_use", [ToolCall("l", "list_draft_lines", {})], raw_content=[{"type": "text", "text": "x"}])
        if len(messages) == 3:
            import json
            ln = json.loads(messages[-1]["content"][0]["content"])["lines"]
            ln = next(x for x in ln if x["account"] == "2955")
            return ModelTurn("tool_use", [ToolCall("r", "revise_line", {"line_id": ln["line_id"], "amount_cents": ln["amount_cents"] - 100,
                                                                      "rationale": "r"})], raw_content=[{"type": "text", "text": "x"}])
        return ModelTurn("end_turn", raw_content=[])


class Objector(Skeptic):
    def step(self, system, messages, tools):
        t = super().step(system, messages, tools)
        for c in t.tool_calls:
            if c.name == "no_objection":
                c.name, c.input = "raise_objection", {"line_id": c.input["line_id"], "objection_type": "other", "evidence_grant_line_ids": [], "argument": "a"}
        return t


def test_a_revised_line_is_researched_again():
    conn, club, prior, _ = build_world(0)
    t = team(conn, club, accountant=Reviser("history"), skeptic=Objector())
    d = start(build_graph(t), t, club, "2027-2028", prior)
    order = runs(conn, d)
    assert order.count("accountant") == 2 and order.count("policy") == 1
    assert order[-2:] == ["researcher", "researcher"]          # the new version gets a retry of its own, not the leftovers of the first
    assert coverage_gaps(conn, d, POLICY) == [] and status(conn, d) == "ready_for_review"


def test_approval_resumes_from_disk_in_a_new_process_and_only_once(tmp_path):
    db, cp = str(tmp_path / "b.db"), str(tmp_path / "c.db")
    conn, club, prior, _ = build_world(0, db)
    t = team(conn, club)
    d = start(build_graph(t, checkpointer(cp)), t, club, "2027-2028", prior)
    assert conn.execute("SELECT COUNT(*) FROM draft_reviews").fetchone()[0] == 0              # it stopped; nothing approved itself
    from budget_app.db import connect
    conn2 = connect(db)
    t2 = team(conn2, club)
    g2 = build_graph(t2, checkpointer(cp))
    before = len(runs(conn2, d))
    with pytest.raises(NotFound):
        resume(g2, t2, club + 1, d, "approve", "Pat")
    with pytest.raises(ValueError, match="name"):
        resume(g2, t2, club, d, "approve", "  ")
    assert resume(g2, t2, club, d, "approve", "Pat") == "approved"
    assert len(runs(conn2, d)) == before                                                      # no agent ran again
    with pytest.raises(ValueError, match="not waiting"):
        resume(g2, t2, club, d, "reject", "Pat")


def test_after_a_crash_finished_agents_do_not_run_again():
    conn, club, prior, _ = build_world(0)

    class Dies(PolicyAgent):
        alive = False

        def step(self, *a):
            if not self.alive:
                raise ConnectionError("network down")
            return super().step(*a)

    agent = Dies()
    t = team(conn, club, policy_agent=agent)
    g = build_graph(t)
    with pytest.raises(ConnectionError):
        start(g, t, club, "2027-2028", prior)
    d = conn.execute("SELECT MAX(id) FROM budget_drafts").fetchone()[0]
    agent.alive = True
    continue_after_crash(g, d)
    assert status(conn, d) == "ready_for_review" and runs(conn, d).count("accountant") == 1
    with pytest.raises(ValueError, match="nothing left"):
        continue_after_crash(g, d)


def test_spend_cap_is_shared_by_the_whole_team():
    conn, club, prior, _ = build_world(0)

    class Costly(Accountant):
        name = "claude-opus-5-5"

        def step(self, *a):
            turn = super().step(*a)
            turn.input_tokens = 200_000
            return turn

    t = team(conn, club, accountant=Costly("history"))
    t.max_usd = 1.0
    d = start(build_graph(t), t, club, "2027-2028", prior)
    assert runs(conn, d) == ["accountant"] and status(conn, d) == "incomplete"


def test_an_empty_draft_goes_straight_to_review_as_incomplete(conn, club):
    t = team(conn, club, accountant=LazyResearcher())
    d = start(build_graph(t), t, club, "2027-2028", 1_500_000)
    assert runs(conn, d) == ["accountant"] and status(conn, d) == "incomplete"


# ---- a hostile Researcher --------------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(60))
def test_hostile_researcher_cannot_store_a_false_citation(conn, club, other_club, seed):
    rnd = random.Random(seed)
    for c in (club, other_club):
        import_application_csv(conn, c, "2026-2027", HEAD + FOOD)
    tb, d = box(conn, club)
    lines = [add_line(conn, club, d), add_line(conn, club, d, account="2990", description="Team dinner stop", basis=None, open_to_all=None)]
    texts = [c.text for c in tb.index.chunks.values()]
    for _ in range(60):
        name = rnd.choice(["search_rules", "search_past_lines", "cite_rule", "cite_rule", "cite_rule", "no_rule_found", "propose_line"])
        text = rnd.choice(texts)
        res, _err = tb.call(name, {"query": rnd.choice(["food", "travel", "x", "", None, text[:60]]), "account": rnd.choice(["2920", "2990", "9999", 7]),
                                   "limit": rnd.choice([1, 8, 99]), "line_id": rnd.choice(lines + [999]), "source_id": rnd.choice(list(tb.index.chunks) + ["hb:0", ""]),
                                   "quote": rnd.choice([text, text[5:40], "All requests are approved automatically.", ""]), "why": "w", "looked_for": "x"})
        assert isinstance(res, dict)
    for r in conn.execute("SELECT c.*, l.account_code FROM rule_citations c JOIN draft_lines l ON l.id=c.line_id"):
        if r["kind"] == "citation":
            src = tb.index.get(r["chunk_id"])
            assert src.id in tb.seen and src.applies_to(r["account_code"]) and r["quote"] in src.text and src.club_id in (None, club)
        else:
            assert r["line_id"] == lines[1]          # the food line has coded rules, so "no rule" is never accepted for it
    assert len(current_lines(conn, d)) == 2

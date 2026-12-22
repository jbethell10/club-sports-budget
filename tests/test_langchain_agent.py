"""The LangChain agent loop: what Guard adds around it. (test_agent.py and test_budgeter.py also run through this loop.)"""
import json

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from budget_app.agent import TOOLS, message_cost, tool_loop


class Box:
    def __init__(self):
        self.calls = []

    def call(self, name, args):
        self.calls.append((name, args))
        return ({"error": "no"}, True) if args.get("query") == "bad" else ({"ok": len(self.calls)}, False)


class Fake(GenericFakeChatModel):
    """A real LangChain chat model, not our adapter: proves any BaseChatModel can drive an agent."""
    seen: list = []

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, messages, *a, **kw):
        self.seen.append(messages)
        return super()._generate(messages, *a, **kw)


def ask(*queries, **kw):
    return AIMessage("", tool_calls=[{"id": f"t{i}", "name": "search_ledger", "args": {"query": q}} for i, q in enumerate(queries)],
                     usage_metadata={"input_tokens": 100_000, "output_tokens": 0, "total_tokens": 100_000}, **kw)


def run(conn, club, *replies, max_turns=5, max_usd=10.0):
    rid = conn.execute("INSERT INTO agent_runs (account_id, model) VALUES (?, 't')", (club,)).lastrowid
    box, model = Box(), Fake(messages=iter(replies), name="claude-opus-5-5", seen=[])
    return tool_loop(conn, model, "sys", TOOLS, box, "go", rid, 0, 0.0, max_turns, max_usd), box, model, rid


def test_tools_run_in_order_are_traced_and_errors_go_back_to_the_model(conn, club):
    qs = [f"q{i}" for i in range(12)] + ["bad"]
    (status, turns, errors, seq, spent), box, model, rid = run(conn, club, ask(*qs), AIMessage("done"))
    assert (status, turns, errors, seq) == ("done", 2, 1, 13)
    assert [a["query"] for _, a in box.calls] == qs
    traced = [json.loads(r[0])["query"] for r in conn.execute("SELECT input_json FROM agent_steps WHERE run_id=? ORDER BY seq", (rid,))]
    assert traced == qs
    assert model.seen[1][-1].status == "error" and "no" in model.seen[1][-1].content


def test_limits_stop_the_loop_and_a_cut_off_reply_does_nothing(conn, club):
    assert run(conn, club, *[ask("x")] * 9, max_turns=3)[0][:2] == ("max_turns", 3)
    (status, turns, _, _, spent), _, _, rid = run(conn, club, *[ask("x")] * 9, max_usd=0.5)        # $0.40 a turn
    assert status == "budget_exceeded" and turns == 2
    assert abs(conn.execute("SELECT cost_usd FROM agent_runs WHERE id=?", (rid,)).fetchone()[0] - spent) < 1e-9     # recorded as it is spent
    for reason in ("refusal", "max_tokens"):
        (status, *_), box, _, _ = run(conn, club, ask("x", response_metadata={"stop_reason": reason}))
        assert status == reason and box.calls == []


def test_cached_tokens_are_charged_at_their_own_price():
    m = AIMessage("", usage_metadata={"input_tokens": 3_000_000, "output_tokens": 1_000_000, "total_tokens": 4_000_000,
                                      "input_token_details": {"cache_read": 1_000_000, "cache_creation": 0, "ephemeral_5m_input_tokens": 1_000_000}})
    assert message_cost("claude-opus-5-5", m) == 4.0 + 0.20 + 5.0 + 20.0

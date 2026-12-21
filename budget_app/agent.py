"""The categorization agent: a tool-use loop where the model reads the ledger through read-only
tools and can only *propose*. Every proposal is checked by code before it reaches the approval queue.

Trust boundary (what to say in an interview):
  - The model never writes money data. Its only write tools add rows to `proposals`.
  - Every claim it can make is either verified in code (ids exist, category matches the sign,
    "history match" really has a matching labeled row, duplicate/outlier claims are recomputed)
    or is shown to humans as unverified free text.
  - A bad tool call gets an error message back so the model can retry; it never gets through.
  - The loop has hard limits: turns per batch and a dollar cap per run.
"""
import json
import statistics
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol

from pydantic import BaseModel, Field, ValidationError

from . import queue
from .ledger import CURRENT_LABELS, NotFound

PROMPT_VERSION = "v1"

SYSTEM_PROMPT = """You help a college club sports treasurer categorize bank and Venmo transactions.
You never change any records. You only read the ledger with tools and submit proposals that three
humans must approve.

For each transaction in the batch:
1. Use search_ledger / find_similar to look at how this club labeled similar transactions before.
2. Call propose_categorization with a category from the list. Use basis "history_match" only when you
   cite at least one already-labeled transaction (by id) with the same category; otherwise use
   "description_keywords". Income categories are for money in, expense categories for money out.
3. If a transaction looks like a duplicate of another, or is far larger than comparable ones, ALSO call
   propose_flag and cite the transaction ids you compared. Your claim is recomputed by code and rejected
   if the numbers don't support it.
4. If you cannot tell what a transaction is, call propose_flag with needs_review instead of guessing.

Never state dollar figures from memory; cite transaction ids. Stop when every transaction in the batch
has a proposal."""

TOOLS = [
    {"name": "search_ledger",
     "description": "Search this club's transactions by words in the description or counterparty. Returns ids, "
                    "dates, amounts in cents (negative = money out), descriptions and current category.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "find_similar",
     "description": "For one transaction id, return other transactions with a similar description, the same "
                    "amount, or the same date. Use it to check for duplicates and to find comparables.",
     "input_schema": {"type": "object", "properties": {"txn_id": {"type": "integer"}}, "required": ["txn_id"]}},
    {"name": "propose_categorization",
     "description": "Propose a category for one transaction in the batch. Goes to the approval queue.",
     "input_schema": {"type": "object", "properties": {
         "txn_id": {"type": "integer"}, "category": {"type": "string"},
         "basis": {"type": "string", "enum": ["history_match", "description_keywords"]},
         "evidence_txn_ids": {"type": "array", "items": {"type": "integer"}},
         "rationale": {"type": "string"}},
         "required": ["txn_id", "category", "basis", "evidence_txn_ids", "rationale"]}},
    {"name": "propose_flag",
     "description": "Flag a transaction for human attention. possible_duplicate and unusually_large are verified "
                    "by code against your evidence ids; needs_review makes no numeric claim.",
     "input_schema": {"type": "object", "properties": {
         "txn_id": {"type": "integer"},
         "flag_type": {"type": "string", "enum": ["possible_duplicate", "unusually_large", "needs_review"]},
         "evidence_txn_ids": {"type": "array", "items": {"type": "integer"}},
         "rationale": {"type": "string"}},
         "required": ["txn_id", "flag_type", "evidence_txn_ids", "rationale"]}},
]


class SearchIn(BaseModel):
    query: str = Field(min_length=2, max_length=100)
    limit: int = Field(default=8, ge=1, le=20)


class SimilarIn(BaseModel):
    txn_id: int


class CategorizeIn(BaseModel):
    txn_id: int
    category: str
    basis: Literal["history_match", "description_keywords"]
    evidence_txn_ids: list[int] = Field(default_factory=list, max_length=10)
    rationale: str = Field(min_length=1, max_length=500)


class FlagIn(BaseModel):
    txn_id: int
    flag_type: Literal["possible_duplicate", "unusually_large", "needs_review"]
    evidence_txn_ids: list[int] = Field(default_factory=list, max_length=10)
    rationale: str = Field(min_length=1, max_length=500)


class ToolError(Exception):
    """Returned to the model as an error result so it can correct itself."""


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


class Toolbox:
    """Everything the model can touch. Scoped to one account and one batch of transaction ids."""

    def __init__(self, conn, account_id: int, batch_ids: list[int], run_id: int):
        self.conn, self.account_id, self.batch, self.run_id = conn, account_id, set(batch_ids), run_id

    # -- reads ---------------------------------------------------------------------------
    def _rows(self, where: str, args: list, limit: int) -> list[dict]:
        q = (f"SELECT t.id, t.posted_on, t.amount_cents, t.description, t.counterparty, c.name AS category "
             f"FROM transactions t LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id=t.id "
             f"LEFT JOIN categories c ON c.id=cl.category_id WHERE t.account_id=? AND ({where}) "
             f"ORDER BY t.posted_on DESC, t.id LIMIT ?")
        return [dict(r) for r in self.conn.execute(q, [self.account_id, *args, limit])]

    def search_ledger(self, a: SearchIn) -> dict:
        like = f"%{a.query.lower()}%"
        return {"results": self._rows("lower(t.description) LIKE ? OR lower(t.counterparty) LIKE ?",
                                      [like, like], a.limit)}

    def find_similar(self, a: SimilarIn) -> dict:
        t = self._txn(a.txn_id)
        words = [w for w in _norm(t["description"]).split() if len(w) > 3][:3]
        clauses, args = ["(t.posted_on = ? AND t.amount_cents = ?)"], [t["posted_on"], t["amount_cents"]]
        for w in words:
            clauses.append("lower(t.description) LIKE ?"); args.append(f"%{w}%")
        rows = [r for r in self._rows(" OR ".join(clauses), args, 25) if r["id"] != a.txn_id]
        return {"results": rows[:15]}

    # -- proposals (the only writes, and they only touch the queue) -------------------
    def _txn(self, txn_id: int) -> dict:
        r = self.conn.execute("SELECT * FROM transactions WHERE id=? AND account_id=?",
                              (txn_id, self.account_id)).fetchone()
        if not r:
            raise ToolError(f"transaction {txn_id} does not exist")
        return dict(r)

    def _evidence(self, ids: list[int]) -> list[dict]:
        return [self._txn(i) for i in dict.fromkeys(ids)]

    def _label_of(self, txn_id: int) -> Optional[str]:
        r = self.conn.execute(
            f"SELECT c.name FROM ({CURRENT_LABELS}) cl JOIN categories c ON c.id=cl.category_id WHERE cl.txn_id=?",
            (txn_id,)).fetchone()
        return r["name"] if r else None

    def propose_categorization(self, a: CategorizeIn) -> dict:
        if a.txn_id not in self.batch:
            raise ToolError(f"transaction {a.txn_id} is not in this batch")
        t = self._txn(a.txn_id)
        if self._label_of(a.txn_id):
            raise ToolError("that transaction already has a category")
        cat = self.conn.execute("SELECT id, kind FROM categories WHERE account_id=? AND name=?",
                                (self.account_id, a.category)).fetchone()
        if not cat:
            names = [r["name"] for r in self.conn.execute("SELECT name FROM categories WHERE account_id=?", (self.account_id,))]
            raise ToolError(f"unknown category {a.category!r}; valid: {names}")
        if (t["amount_cents"] > 0) != (cat["kind"] == "income"):
            raise ToolError(f"{a.category} is an {cat['kind']} category but the amount is "
                            f"{'money in' if t['amount_cents'] > 0 else 'money out'}")
        evidence = self._evidence(a.evidence_txn_ids)
        if a.basis == "history_match" and not any(self._label_of(e["id"]) == a.category for e in evidence):
            raise ToolError("basis history_match needs at least one cited transaction already labeled "
                            f"{a.category!r}; cite one or use description_keywords")
        pid = queue.create_proposal(self.conn, self.account_id, "categorize", a.txn_id, a.rationale,
                                    category_id=cat["id"], evidence=[e["id"] for e in evidence], run_id=self.run_id)
        return {"proposal_id": pid, "status": "queued for human approval"}

    def propose_flag(self, a: FlagIn) -> dict:
        if a.txn_id not in self.batch:
            raise ToolError(f"transaction {a.txn_id} is not in this batch")
        t = self._txn(a.txn_id)
        evidence = [e for e in self._evidence(a.evidence_txn_ids) if e["id"] != a.txn_id]
        if a.flag_type == "possible_duplicate":
            same = [e for e in evidence if e["posted_on"] == t["posted_on"] and e["amount_cents"] == t["amount_cents"]
                    and _norm(e["description"]) == _norm(t["description"]) and e["counterparty"] == t["counterparty"]]
            if not same:
                raise ToolError("no cited transaction has the same date, amount, description and counterparty")
            evidence = same
        elif a.flag_type == "unusually_large":
            peers = [e for e in evidence if (e["amount_cents"] > 0) == (t["amount_cents"] > 0)]
            if len(peers) < 2:
                raise ToolError("cite at least 2 comparable transactions of the same direction")
            median = statistics.median(abs(e["amount_cents"]) for e in peers)
            if abs(t["amount_cents"]) < 3 * median:
                raise ToolError(f"not unusual: {abs(t['amount_cents'])} cents is under 3x the median "
                                f"({int(median)} cents) of the cited transactions")
            evidence = peers
        pid = queue.create_proposal(self.conn, self.account_id, "flag", a.txn_id, a.rationale,
                                    flag_type=a.flag_type, evidence=[e["id"] for e in evidence], run_id=self.run_id)
        return {"proposal_id": pid, "status": "queued for human approval"}

    def specs(self) -> dict:
        """tool name -> (pydantic input model, method). The skeptic overrides this with its own tools."""
        return {"search_ledger": (SearchIn, self.search_ledger), "find_similar": (SimilarIn, self.find_similar),
                "propose_categorization": (CategorizeIn, self.propose_categorization),
                "propose_flag": (FlagIn, self.propose_flag)}

    def call(self, name: str, raw_input: Any) -> tuple[dict, bool]:
        """Validate, run, and return (result, is_error). Never raises: errors go back to the model."""
        spec = self.specs()
        if name not in spec:
            return {"error": f"unknown tool {name!r}"}, True
        model, fn = spec[name]
        try:
            return fn(model.model_validate(raw_input)), False
        except ValidationError as e:
            return {"error": "invalid input: " + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())}, True
        except (ToolError, NotFound) as e:
            return {"error": str(e)}, True


# ---- model adapters ------------------------------------------------------------------------

@dataclass
class ToolCall:
    id: str
    name: str
    input: Any


@dataclass
class ModelTurn:
    stop_reason: str                      # end_turn | tool_use | max_tokens | refusal
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_content: Any = None               # exactly what to send back as the assistant message
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class Model(Protocol):
    name: str
    def step(self, system: str, messages: list, tools: list) -> ModelTurn: ...


# $ per million tokens: (input, output, cache read, cache write). From the Claude API pricing table.
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20, 5.0), "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
          "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125)}


def cost_usd(model: str, t: ModelTurn) -> float:
    i, o, cr, cw = PRICES.get(model, PRICES["claude-opus-5-5"])
    return (t.input_tokens * i + t.output_tokens * o + t.cache_read_tokens * cr + t.cache_write_tokens * cw) / 1e6


class AnthropicModel:
    """The real thing. Credentials come from the environment or `ant auth login`; nothing is read here."""

    def __init__(self, name: str = "claude-opus-5-5", effort: str = "medium"):
        import anthropic  # imported lazily so tests and $0 runs never need credentials
        self.client, self.name, self.effort = anthropic.Anthropic(), name, effort

    def step(self, system, messages, tools) -> ModelTurn:
        r = self.client.messages.create(
            model=self.name, max_tokens=16000, system=system, tools=tools, messages=messages,
            thinking={"type": "adaptive"}, output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"})
        calls = [ToolCall(b.id, b.name, b.input) for b in r.content if b.type == "tool_use"]
        u = r.usage
        return ModelTurn(r.stop_reason, calls, r.content, u.input_tokens, u.output_tokens,
                         getattr(u, "cache_read_input_tokens", 0) or 0, getattr(u, "cache_creation_input_tokens", 0) or 0)


# ---- the loop ------------------------------------------------------------------------------

class RunResult(BaseModel):
    run_id: int
    status: str
    turns: int
    cost_usd: float
    proposals: int
    tool_errors: int


def _batch_message(conn, account_id: int, batch: list[dict]) -> str:
    cats = [dict(r) for r in conn.execute("SELECT name, kind FROM categories WHERE account_id=? ORDER BY kind DESC, name", (account_id,))]
    return ("Categories (name, kind):\n" + json.dumps(cats) + "\n\nTransactions to handle (JSON; amounts in cents, "
            "negative = money out):\n```json\n" + json.dumps(batch) + "\n```")


def run_agent(conn, account_id: int, model: Model, batch_size: int = 10, max_turns: int = 14,
              max_usd: float = 2.0, label: str = "", only_ids: Optional[list[int]] = None) -> RunResult:
    """Propose categories for every uncategorized transaction that has no pending proposal."""
    run_id = conn.execute("INSERT INTO agent_runs (account_id, model, label) VALUES (?,?,?)",
                          (account_id, model.name, label)).lastrowid
    conn.commit()
    q = (f"SELECT t.id, t.posted_on, t.amount_cents, t.description, t.counterparty FROM transactions t "
         f"LEFT JOIN ({CURRENT_LABELS}) cl ON cl.txn_id=t.id WHERE t.account_id=? AND cl.txn_id IS NULL "
         f"AND NOT EXISTS (SELECT 1 FROM proposals p WHERE p.txn_id=t.id AND p.kind='categorize' AND p.status='pending') "
         f"ORDER BY t.posted_on, t.id")
    todo = [dict(r) for r in conn.execute(q, (account_id,))]
    if only_ids is not None:
        todo = [t for t in todo if t["id"] in set(only_ids)]
    spent, turns, errors, seq, status = 0.0, 0, 0, 0, "done"
    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        tools = Toolbox(conn, account_id, [t["id"] for t in batch], run_id)
        st, n_turns, n_err, seq, spent = tool_loop(conn, model, SYSTEM_PROMPT, TOOLS, tools,
                                                   _batch_message(conn, account_id, batch), run_id, seq, spent,
                                                   max_turns, max_usd)
        turns += n_turns; errors += n_err
        if st != "done":
            status = st
        if st in ("budget_exceeded", "refusal"):
            break
    n = conn.execute("SELECT COUNT(*) FROM proposals WHERE run_id=?", (run_id,)).fetchone()[0]
    conn.execute("UPDATE agent_runs SET status=?, turns=?, cost_usd=? WHERE id=?", (status, turns, round(spent, 4), run_id))
    conn.commit()
    return RunResult(run_id=run_id, status=status, turns=turns, cost_usd=round(spent, 4), proposals=n, tool_errors=errors)


def tool_loop(conn, model: Model, system: str, tool_specs: list, toolbox, first_message: str, run_id: int,
              seq: int, spent: float, max_turns: int, max_usd: float):
    """One conversation with the model: it calls tools, code answers, repeat until it stops or a limit hits.
    Shared by the categorizer and the skeptic. Returns (status, turns, tool_errors, seq, spent)."""
    messages: list = [{"role": "user", "content": first_message}]
    status, turns, errors = "done", 0, 0
    for _ in range(max_turns):
        if spent >= max_usd:
            status = "budget_exceeded"; break
        turn = model.step(system, messages, tool_specs)
        turns += 1
        spent += cost_usd(model.name, turn)
        if turn.stop_reason != "tool_use":
            if turn.stop_reason in ("refusal", "max_tokens"):
                status = turn.stop_reason  # safe failure: nothing more gets proposed
            break
        messages.append({"role": "assistant", "content": turn.raw_content})
        results = []
        for c in turn.tool_calls:
            res, is_err = toolbox.call(c.name, c.input)
            errors += is_err
            seq += 1
            conn.execute("INSERT INTO agent_steps (run_id, seq, tool, input_json, result_json, is_error) VALUES (?,?,?,?,?,?)",
                         (run_id, seq, c.name, json.dumps(c.input, default=str), json.dumps(res), int(is_err)))
            results.append({"type": "tool_result", "tool_use_id": c.id, "content": json.dumps(res), "is_error": is_err})
        conn.commit()
        messages.append({"role": "user", "content": results})  # all results in ONE message
    else:
        status = "max_turns"
    return status, turns, errors, seq, spent

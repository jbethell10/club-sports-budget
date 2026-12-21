"""Scripted stand-ins for the model, so the whole loop (tools, verification, queue, scoring) runs for $0.

They are NOT the LLM and say nothing about how well the LLM will do. They exist to (1) prove the harness
and the code-side verification work, (2) set a floor the real model has to beat, and (3) let us practice the
measure -> change -> re-measure loop, including reverting changes that hurt.

Each baseline talks to the agent through the same tool-call protocol the real model uses.
"""
import json
import re
import statistics

from budget_app.agent import ModelTurn, ToolCall

KW_V1 = [("dues", "Dues"), ("allocation", "University Allocation"), ("donation", "Fundraising"),
         ("insurance", "Insurance"), ("referee", "Referee Fees"), ("rental", "Facilities"),
         ("airlines", "Travel"), ("hotel", "Travel"), ("registration", "Registration Fees")]

# Added in v4 after reading DEV failures only (see evals/LOG.md).
KW_V4 = [("van rental", "Travel"), ("gas", "Travel"), ("uber", "Travel"), ("amtrak", "Travel"),
         ("dinner", "Travel"), ("jersey", "Equipment"), ("tackle", "Equipment"), ("gear", "Equipment"),
         ("ice packs", "Equipment"), ("fundrais", "Fundraising"), ("sponsor", "Fundraising"),
         ("entry fee", "Registration Fees"), ("banquet", "Other"), ("trophy", "Other"),
         ("lights", "Facilities")]


def _batch(messages) -> list[dict]:
    m = re.search(r"```json\n(.*)\n```", messages[0]["content"], re.S)
    return json.loads(m.group(1))


def _results(messages) -> dict:
    """tool_use_id -> parsed result, from the last user message."""
    out = {}
    last = messages[-1]["content"]
    if isinstance(last, list):
        for r in last:
            if r.get("type") == "tool_result":
                out[r["tool_use_id"]] = json.loads(r["content"])
    return out


class Baseline:
    def __init__(self, version: str):
        self.version, self.name = version, f"baseline-{version}"
        self.history = version in ("v2", "v2b", "v3", "v4")
        self.flags = version in ("v3", "v4")
        self.keywords = KW_V1 + (KW_V4 if version == "v4" else [])

    def _kw(self, text: str):
        t = text.lower()
        for needle, cat in self.keywords:
            if needle in t:
                return cat
        return None

    def step(self, system, messages, tools) -> ModelTurn:
        batch = _batch(messages)
        stage = sum(1 for m in messages if m["role"] == "assistant")
        n = ModelTurn("tool_use", raw_content=[{"type": "text", "text": "..."}], input_tokens=0, output_tokens=0)
        if self.history and stage == 0:
            for t in batch:
                q = t["description"].lower()
                if self.version == "v2b":          # the change that hurt: match on first word only
                    q = q.split()[0]
                n.tool_calls.append(ToolCall(f"s{t['id']}", "search_ledger", {"query": q[:60], "limit": 20}))
                if self.flags:
                    n.tool_calls.append(ToolCall(f"f{t['id']}", "find_similar", {"txn_id": t["id"]}))
            return n
        if stage == (1 if self.history else 0):
            res = _results(messages) if self.history else {}
            for t in batch:
                self._propose(n, t, res.get(f"s{t['id']}", {}).get("results", []), res.get(f"f{t['id']}", {}).get("results", []))
            return n
        return ModelTurn("end_turn", raw_content=[{"type": "text", "text": "done"}])

    def _propose(self, n: ModelTurn, t: dict, found: list, similar: list) -> None:
        cat, basis, evidence = None, "description_keywords", []
        labeled = [r for r in found if r["category"] and r["id"] != t["id"]]
        if self.history and labeled:
            if self.version == "v2b":
                pool = labeled
            else:
                pool = [r for r in labeled if r["description"].lower() == t["description"].lower()]
            if pool:
                votes = {}
                for r in pool:
                    votes[r["category"]] = votes.get(r["category"], 0) + 1
                cat = max(votes, key=votes.get)
                basis, evidence = "history_match", [r["id"] for r in pool if r["category"] == cat][:3]
        if cat is None:
            cat = self._kw(t["description"] + " " + t["counterparty"])
        if cat:
            n.tool_calls.append(ToolCall(f"p{t['id']}", "propose_categorization", {
                "txn_id": t["id"], "category": cat, "basis": basis, "evidence_txn_ids": evidence,
                "rationale": f"{basis} for '{t['description']}'"}))
        else:
            n.tool_calls.append(ToolCall(f"n{t['id']}", "propose_flag", {
                "txn_id": t["id"], "flag_type": "needs_review", "evidence_txn_ids": [],
                "rationale": "no rule or history match"}))
        if not self.flags:
            return
        dups = [r["id"] for r in similar if r["id"] < t["id"] and r["posted_on"] == t["posted_on"]
                and r["amount_cents"] == t["amount_cents"] and r["description"].lower() == t["description"].lower()]
        if dups:
            n.tool_calls.append(ToolCall(f"d{t['id']}", "propose_flag", {
                "txn_id": t["id"], "flag_type": "possible_duplicate", "evidence_txn_ids": dups,
                "rationale": "same date, amount and description as an earlier row"}))
        peers = [r for r in found if r["category"] and r["id"] != t["id"] and r["description"].lower() == t["description"].lower()
                 and (r["amount_cents"] > 0) == (t["amount_cents"] > 0)]
        if len(peers) >= 2 and abs(t["amount_cents"]) >= 3 * statistics.median(abs(r["amount_cents"]) for r in peers):
            n.tool_calls.append(ToolCall(f"o{t['id']}", "propose_flag", {
                "txn_id": t["id"], "flag_type": "unusually_large", "evidence_txn_ids": [r["id"] for r in peers],
                "rationale": "at least 3x the median of comparable rows"}))

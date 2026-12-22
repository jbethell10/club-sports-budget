"""Scripted stand-ins for the budget agents, so the whole pipeline (tools, verification, orchestrator, scoring)
runs for $0. They are NOT the LLM and say nothing about how well it will do; they exist to prove the harness works
and to give the real models a floor to beat. Each talks to the toolbox through the same tool-call protocol.
"""
import json

from budget_app.agent import ModelTurn, ToolCall
from budget_app.budgeter import similar
from evals.budget_world import ACCOUNT_OF_CATEGORY


def _turn(*calls):
    return ModelTurn("tool_use", list(calls), raw_content=[{"type": "text", "text": "..."}])


def _end():
    return ModelTurn("end_turn", raw_content=[{"type": "text", "text": "done"}])


def _stage(messages) -> int:
    return sum(1 for m in messages if m["role"] == "assistant")


def _last(messages) -> dict:
    """tool_use_id -> parsed result, for the most recent tool results."""
    out = {}
    for r in messages[-1]["content"]:
        out[r["tool_use_id"]] = json.loads(r["content"])
    return out


class Accountant:
    """v1 'greedy': a line per spending category at what was spent, biggest first; v2 'history': only accounts the
    funder paid for before, at last year's approved amount plus 4%."""

    def __init__(self, version: str):
        self.version, self.name = version, f"accountant-{version}"

    def step(self, system, messages, tools):
        ctx = json.loads(messages[0]["content"])
        if ctx["phase"] == "revise":
            return self._revise(messages)
        n = _stage(messages)
        if n == 0:
            return _turn(ToolCall("h", "grant_history", {}), ToolCall("s", "spending_summary", {}))
        if n == 1:
            res = _last(messages)
            hist, spend = res["h"], res["s"]["categories"]
            share = {h["account_code"]: h["funded_share"] for h in hist["by_account"]}
            calls = []
            if self.version == "greedy":
                for c in sorted((c for c in spend if c["category"] in ACCOUNT_OF_CATEGORY and c["total_cents"] < 0), key=lambda c: c["total_cents"]):
                    acct = ACCOUNT_OF_CATEGORY[c["category"]]
                    near = [l for l in hist["lines"] if l["account_code"] == acct]
                    calls.append(ToolCall(f"p{acct}", "propose_line", {
                        "account": acct, "description": f"{c['category']} costs for the season", "event": "Full season",
                        "amount_cents": -c["total_cents"], "evidence_txn_ids": c["example_txn_ids"][:3],
                        "evidence_grant_line_ids": [l["id"] for l in near][:2], "rationale": "what we spent last year"}))
            else:
                for l in hist["lines"]:
                    if l["approved_cents"] and share.get(l["account_code"], 0) > 0:
                        calls.append(ToolCall(f"p{l['id']}", "propose_line", {
                            "account": l["account_code"], "description": l["description"], "event": l["event"],
                            "amount_cents": int(l["approved_cents"] * 1.04), "evidence_grant_line_ids": [l["id"]],
                            "rationale": "paid last year, +4%"}))
            return _turn(*calls)
        return _end()

    def _revise(self, messages):
        n = _stage(messages)
        if n == 0:
            return _turn(ToolCall("l", "list_draft_lines", {}))
        if n == 1:
            lines = _last(messages)["l"]["lines"]
            drops = [ToolCall(f"d{l['line_id']}", "drop_line", {"line_id": l["line_id"], "reason": "verified objection"})
                     for l in lines if any(x["kind"] == "objection" and x["verified"] for x in l["notes"])]
            return _turn(*drops) if drops else _end()
        return _end()


class PolicyAgent:
    name = "policy-scripted"

    def step(self, system, messages, tools):
        n = _stage(messages)
        if n == 0:
            return _turn(ToolCall("l", "list_draft_lines", {}), ToolCall("h", "grant_history", {}))
        if n == 1:
            res = _last(messages)
            share = {h["account_code"]: h["funded_share"] for h in res["h"]["by_account"]}
            out = []
            for l in res["l"]["lines"]:
                s = share.get(l["account"], 0)
                lk = "high" if s >= 0.8 else "medium" if s > 0 else "low"
                out.append(ToolCall(f"a{l['line_id']}", "assess_line", {
                    "line_id": l["line_id"], "likelihood": lk, "suggestion": "keep" if lk != "low" else "move_to_other_funding",
                    "evidence_grant_line_ids": [], "note": f"funder paid {s:.0%} of this account's requests last cycle"}))
            return _turn(*out)
        return _end()


class Skeptic:
    """version 1 only objects to lines similar to a specific cut line; version 2 also objects to accounts the funder
    has cut to $0 every time (added after v1 found nothing on generically worded lines; see evals/BUDGET_LOG.md)."""

    def __init__(self, version: int = 2):
        self.version, self.name = version, f"skeptic-scripted-v{version}"

    def step(self, system, messages, tools):
        n = _stage(messages)
        if n == 0:
            return _turn(ToolCall("l", "list_draft_lines", {}), ToolCall("h", "grant_history", {}))
        if n == 1:
            res = _last(messages)
            past = res["h"]["lines"]
            out = []
            for l in res["l"]["lines"]:
                cut = [p["id"] for p in past if p["account_code"] == l["account"] and p["approved_cents"] == 0
                       and similar(l["description"], l["event"], p["description"], p["event"])]
                acct = [h for h in res["h"]["by_account"] if h["account_code"] == l["account"]]
                dead = bool(acct) and acct[0]["lines"] >= 2 and acct[0]["approved_cents"] == 0
                if cut:
                    out.append(ToolCall(f"o{l['line_id']}", "raise_objection", {
                        "line_id": l["line_id"], "objection_type": "precedent_unfunded", "evidence_grant_line_ids": cut,
                        "argument": "a similar line was cut to $0 last cycle"}))
                elif self.version >= 2 and dead:
                    out.append(ToolCall(f"o{l['line_id']}", "raise_objection", {
                        "line_id": l["line_id"], "objection_type": "account_unfunded", "evidence_grant_line_ids": [],
                        "argument": "every past line in this account was cut to $0"}))
                else:
                    out.append(ToolCall(f"o{l['line_id']}", "no_objection", {"line_id": l["line_id"], "checked": "no similar cut lines in history"}))
            return _turn(*out)
        return _end()


class Researcher:
    """Searches with the line's own words and cites the top rule plus every coded rule it was told is missing. It takes the
    first result on trust, which is exactly the judgement a real model is supposed to add."""
    name = "researcher-scripted"

    def step(self, system, messages, tools):
        ctx = json.loads(messages[0]["content"])
        n = _stage(messages)
        if n == 0:
            return _turn(ToolCall("l", "list_draft_lines", {}))
        if n == 1:
            wanted = set(ctx["lines_to_research"])
            self.lines = [l for l in _last(messages)["l"]["lines"] if l["line_id"] in wanted]
            self.gaps = {g["line_id"]: g["uncited_rules"] for g in ctx.get("gaps", [])}
            return _turn(*[ToolCall(f"s{l['line_id']}", "search_rules", {
                "query": " ".join([l["description"]] + [r.split(":")[1].replace("_", " ") for r in self.gaps.get(l["line_id"], [])])[:200],
                "account": l["account"], "limit": 8 if self.gaps else 5}) for l in self.lines])
        if n == 2:
            res, out = _last(messages), []
            for l in self.lines:
                hits = res[f"s{l['line_id']}"]["results"]
                gaps = self.gaps.get(l["line_id"])
                for h in ([x for x in hits if x["source_id"] in gaps] if gaps else hits[:1]):
                    out.append(ToolCall(f"c{l['line_id']}-{h['source_id']}", "cite_rule", {
                        "line_id": l["line_id"], "source_id": h["source_id"], "quote": h["text"][:400], "why": "best match for this line's wording"}))
            return _turn(*out) if out else _end()
        return _end()

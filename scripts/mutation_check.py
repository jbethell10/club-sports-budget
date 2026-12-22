"""Mutation check: break a safety check on purpose and confirm the tests notice.

  .venv/bin/python scripts/mutation_check.py              # all targets
  .venv/bin/python scripts/mutation_check.py policy       # one target

Passing tests prove little unless they would FAIL when the code is wrong. For each mutation we change one line of one
module (flip a comparison, delete a check, drop an account filter), run that module's tests, and expect a failure.
  CAUGHT  the tests failed: the check is protected
  MISSED  the tests still passed: either a real gap or an equivalent mutant (flagged below)
  STALE   the line being mutated no longer exists exactly once: update this table

Safety: refuses to run if the target file has uncommitted changes (so `git checkout -- <file>` always undoes a
crash), and always restores the original in a `finally`.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (name, text to replace, replacement[, expected_to_survive_because])
CATEGORIZER = [
    ("income category accepted for money out", 'if (t["amount_cents"] > 0) != (cat["kind"] == "income"):', "if False:"),
    ("no account scoping on txn lookup", '"SELECT * FROM transactions WHERE id=? AND account_id=?",\n                              (txn_id, self.account_id)',
     '"SELECT * FROM transactions WHERE id=? AND ?=?",\n                              (txn_id, self.account_id, self.account_id)'),
    ("outlier threshold removed", 'if abs(t["amount_cents"]) < 3 * median:', "if False:"),
    ("history_match not verified", 'if a.basis == "history_match" and not any(', "if False and not any("),
    ("duplicate check removed", "if not same:", "if False:"),
    ("batch restriction removed (categorizations)",
     'if a.txn_id not in self.batch:\n            raise ToolError(f"transaction {a.txn_id} is not in this batch")\n        t = self._txn(a.txn_id)\n        if self._label_of(a.txn_id):',
     'if False:\n            raise ToolError(f"transaction {a.txn_id} is not in this batch")\n        t = self._txn(a.txn_id)\n        if self._label_of(a.txn_id):'),
    ("batch restriction removed (flags)",
     'if a.txn_id not in self.batch:\n            raise ToolError(f"transaction {a.txn_id} is not in this batch")\n        t = self._txn(a.txn_id)\n        evidence = [e for e in',
     'if False:\n            raise ToolError(f"transaction {a.txn_id} is not in this batch")\n        t = self._txn(a.txn_id)\n        evidence = [e for e in'),
    ("spend cap ignored", "if self.spent >= self.max_usd:", "if False:"),
    ("turn limit ignored", "if self.turns >= self.max_turns:", "if False:"),
    ("cut-off reply still acts", 'if reason in ("refusal", "max_tokens"):', "if False:"),
    ("cached tokens charged at full price", 'u.get("input_tokens", 0) - read - write', 'u.get("input_tokens", 0)'),
    ("already-labeled check removed", "if self._label_of(a.txn_id):", "if False:"),
]
POLICY = [
    ("cap off-by-one", "b.unit_cents > (r.max_cents or 0)", "b.unit_cents >= (r.max_cents or 0)"),
    ("minimum off-by-one", "total <= g.min_request_cents", "total < g.min_request_cents"),
    ("ceiling off-by-one", "if total > ceiling:", "if total >= ceiling:"),
    ("arithmetic check inverted", "b.units * b.unit_cents != line.amount_cents", "b.units * b.unit_cents == line.amount_cents"),
    ("member-only check inverted", "line.open_to_all is False", "line.open_to_all is True"),
    ("unknown account allowed", "if code not in policy.accounts:", "if False:"),
    ("growth cap ignored", "prior_award_cents * (100 + pct) // 100", "prior_award_cents * 100 // 100"),
    ("yearly maximum ignored", "if g.max_request_cents is not None and total > g.max_request_cents:", "if False:"),
    ("justification ignored", "if increase_justification.strip():", "if False:"),
    ("document threshold ignored", "if r.min_amount_cents is not None and line.amount_cents < r.min_amount_cents:\n                continue\n            if r.pattern",
     "if False:\n                continue\n            if r.pattern"),
    ("text rules ignore the description", 'text = f"{line.description} {line.event}".lower()', "text = ''"),
]
BUDGETER = [
    ("no evidence required", "if not (txns or gls) and not a.is_new:", "if False:"),
    ("foreign ledger rows allowed", '"SELECT 1 FROM transactions WHERE id=? AND account_id=?", (i, self.account_id)', '"SELECT 1 FROM transactions WHERE id=? AND 1=1", (i,)'),
    ("foreign past lines allowed", '"SELECT * FROM grant_lines WHERE id=? AND account_id=?", (i, self.account_id)', '"SELECT * FROM grant_lines WHERE id=? AND 1=1", (i,)'),
    ("ceiling ignored", "if self.ceiling is not None and total > self.ceiling:", "if False:"),
    ("duplicates allowed", "        if dup:\n", "        if False:\n"),
    ("rule errors ignored", "        if errors:\n            raise ToolError", "        if False:\n            raise ToolError"),
    ("skeptic sees the Accountant's rationale", 'if self.role != "skeptic":                          # the Skeptic', 'if True:                          # the Skeptic'),
    ("closest-match rule removed", '\n                        and overlap(ln["description"], ln["event"], g["description"], g["event"]) > paid]', "]"),
    ("cut-to-zero check removed", 'good = [g for g in good if g["approved_cents"] == 0\n', "good = [g for g in good if True\n",
     "equivalent mutant: the closest-match rule already refuses any paid line, so this older check is redundant (kept as a second guard)"),
    ("exceeds_precedent ignores the amount", '0 < g["approved_cents"] < ln["amount_cents"]]', '0 < g["approved_cents"]]'),
    ("similarity threshold zero", ">= 2\n\n\nCURRENT", ">= 0\n\n\nCURRENT"),
    ("account_unfunded unchecked", "if not h or h.lines < 2 or h.approved_cents > 0:", "if False:"),
    ("roles share every tool", "return {n: every[n] for n in ROLE_TOOLS[self.role]}", "return every"),
    ("history contradiction not flagged", 'contradiction = (a.likelihood == "high" and sim and funded == 0) or',
     'contradiction = False and (a.likelihood == "high" and sim and funded == 0) or'),
    ("incomplete runs reported as fine", 'complete = all(s == "done" for s in statuses.values()) and "policy" in statuses and "skeptic" in statuses', "complete = True"),
    ("replaced lines still current", "(SELECT replaces_id FROM draft_lines WHERE draft_id=? AND replaces_id IS NOT NULL)",
     "(SELECT replaces_id FROM draft_lines WHERE draft_id=? AND 0)"),
    ("export not scoped to the account", '"SELECT justification FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)',
     '"SELECT justification FROM budget_drafts WHERE id=? AND 1=1", (draft_id,)'),
]
ANONYMIZER = [
    ("notes not scrubbed", 'return name_re.sub("[name]", note) if name_re else note', "return note"),
    ("emails and phones not scrubbed", 'note = PHONE.sub("[contact]", EMAIL.sub("[contact]", note))', "pass"),
    ("names not pseudonymized", 'return mapping.setdefault(name, f"Person {len(mapping) + 1:02d}")', "return name"),
    ("extra columns kept", "cols = [c for c in KEEP if rows and c in rows[0]]", "cols = list(rows[0].keys())"),
    ("git-ignore guard removed", "if not _git_ignored(p):", "if False:"),
    ("overwrite allowed", "if p.exists():", "if False:"),
    ("names learned after scrubbing",
     '    for r in rows:                                   # first pass: learn every name before scrubbing any note\n        pseudo(r.get("From", "")); pseudo(r.get("To", ""))\n', ""),
]
RETRIEVAL = [
    ("another club's history can be returned", "and (c.club_id is None or c.club_id == club_id)}", "}"),
    ("account filter removed", "if c.kind in kinds and c.applies_to(account)", "if c.kind in kinds"),
    ("duplicate section numbers accepted", "if len(set(ids)) != len(ids):", "if False:"),
]
RESEARCH = [
    ("cite without searching", "if chunk is None or a.source_id not in self.seen:", "if chunk is None:"),
    ("quote not checked", "if _flat(a.quote) not in _flat(chunk.text):", "if False:"),
    ("source from another account accepted", 'if not chunk.applies_to(ln["account_code"]):', "if False:"),
    ("no-rule claim accepted when a rule applies", "        if known:\n", "        if False:\n"),
    ("no-rule claim accepted without looking", 'if len(self.queries.get(ln["account_code"], ())) < 2:', "if False:"),
    ("past decision counts as a rule", 'any(c.split(":")[0] in ("rule", "hb") for c in cited)', "bool(cited)"),
    ("uncited coded rules ignored", "if uncited or not settled:", "if not settled:"),
    ("history searched without a club", 'kinds=("past",), club_id=self.account_id', 'kinds=("past",), club_id=None'),
]
GRAPH = [
    ("research never retried", 'if state["research_rounds"] < MAX_RESEARCH_ROUNDS and', "if False and"),
    ("no research retry after a revision", '"revised": True, "research_rounds": 0}', '"revised": True, "research_rounds": 9}'),
    ("uncited draft still marked ready", 'if gaps and res.status == "ready_for_review":', "if False:"),
    ("failed draft can be approved", 'if decision == "approve" and status != "ready_for_review":', "if False:"),
    ("anonymous approval", "if not reviewer.strip():", "if False:"),
    ("another club can approve", '"SELECT 1 FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)', '"SELECT 1 FROM budget_drafts WHERE id=? AND 1=1", (draft_id,)'),
    ("spend cap not shared", 'if state["spent"] >= team.max_usd:', "if False:",),
    ("reviewed twice", 'if graph.get_state(_config(draft_id)).next != ("human_review",):', "if False:"),
]
DRAFTING = [
    ("another club can see a draft", '"SELECT * FROM budget_drafts WHERE id=? AND account_id=?", (draft_id, account_id)', '"SELECT * FROM budget_drafts WHERE id=? AND 1=1", (draft_id,)'),
    ("two runs at once", "        if busy:\n", "        if False:\n"),
    ("review while agents are working", "    if (db_path, draft_id) in _active:\n        raise NotNow(f\"draft {draft_id} is still being written\")\n    # Only", "    # Only"),
    ("edits while agents are working", "        if (db_path, draft_id) in _active:\n            raise NotNow(f\"draft {draft_id} is still being written\")\n        try:", "        try:"),
    ("finished draft can be continued", 'or row["status"] != "building"', ""),
    ("raw error shown to the officer", 'return "Something unexpected went wrong. The window the app runs in has the details."', "return str(e)"),
    ("draft started from nothing", "if not past and not conn.execute(", "if False and not conn.execute("),
]
CLUBS = [
    ("setup can be repeated", "        if not needs_setup(conn):\n", "        if False:\n"),
    ("unknown rules pack accepted at setup", "    load_policy_id(policy_id)                       # an unknown pack fails before anything is written\n", ""),
    ("old funder's document kept", "old if old.policy_id == policy_id else ClubSettings(policy_id=policy_id)", "old.model_copy(update={'policy_id': policy_id})"),
    ("officer can remove themselves", "if user_id == by_user_id:", "if False:"),
]
EDITS = [
    ("finished drafts can be changed", 'if d["status"] not in EDITABLE:', "if False:"),
    ("rules not attached to a person's line", "for rid in governing_rules(self.policy, line):", "for rid in []:"),
    ("citations kept when the account changes or lost when it doesn't", 'if old and old["account_code"] == line.account:', "if False:"),
    ("unconfirmed lines pass", "whole_check(conn, draft_id, policy).ok and not unsettled(conn, draft_id, policy)", "whole_check(conn, draft_id, policy).ok"),
    ("whole-request problems ignored", "good = ids and whole_check(conn, draft_id, policy).ok and", "good = ids and"),
    ("unfinished run approved after one confirmation", "if was == \"incomplete\" and not (ids and ids <= set(confirmed(conn, draft_id))):", "if was == \"incomplete\" and not (ids and confirmed(conn, draft_id)):"),
]
PRIVACY = [
    ("names reach the agents", 'r["counterparty"] = self.alias.get(r["counterparty"], self.text(r["counterparty"])) if venmo else self.text(r["counterparty"])', "pass"),
    ("first names left in notes", "self._parts if venmo else None", "None"),
    ("first names blanked everywhere", "self._parts if venmo else None", "self._parts"),
    ("contacts left in", 's = _PHONE.sub("[contact]", _EMAIL.sub("[contact]", scrub_names(s)[0]))', "pass"),
]
IMPORTER = [
    ("bank transfers counted as spending", 'in ("standard transfer", "instant transfer"):', "in ():"),
    ("pending payments counted", 'if status.lower() != "complete":', "if False:"),
    ("spending sign lost", "cents = -cents if c.amount_means_spending else cents", "pass"),
    ("bracketed amounts read as positive", 'cleaned = "-" + cleaned[1:-1]', "cleaned = cleaned[1:-1]"),
]
GUIDELINES = [
    ("scans accepted", "if len(text.split()) < 50:", "if False:"),
    ("sign-in page saved as guidelines", 'if "text/html" in r.headers.get("content-type", ""):', "if False:"),
]
TARGETS = {
    "categorizer": ("budget_app/agent.py", "tests/test_agent.py tests/test_langchain_agent.py", CATEGORIZER),
    "policy": ("budget_app/policy.py", "tests/test_policy.py tests/test_real_club.py", POLICY),
    "budgeter": ("budget_app/budgeter.py", "tests/test_budgeter.py", BUDGETER),
    "drafting": ("budget_app/drafting.py", "tests/test_drafts_api.py tests/test_real_club.py", DRAFTING),
    "retrieval": ("budget_app/retrieval.py", "tests/test_rag.py", RETRIEVAL),
    "research": ("budget_app/research.py", "tests/test_rag.py", RESEARCH),
    "graph": ("budget_app/graph.py", "tests/test_rag.py", GRAPH),
    "clubs": ("budget_app/clubs.py", "tests/test_real_club.py", CLUBS),
    "edits": ("budget_app/edits.py", "tests/test_real_club.py", EDITS),
    "privacy": ("budget_app/privacy.py", "tests/test_real_club.py", PRIVACY),
    "importer": ("budget_app/importer.py", "tests/test_importer.py tests/test_real_club.py", IMPORTER),
    "guidelines": ("budget_app/guidelines.py", "tests/test_real_club.py", GUIDELINES),
    "anonymizer": ("scripts/anonymize_venmo.py", "tests/test_anonymize.py", ANONYMIZER),
}


def clean_in_git(rel: str) -> bool:
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=ROOT, capture_output=True).returncode == 0
    return tracked and subprocess.run(["git", "diff", "--quiet", "--", rel], cwd=ROOT).returncode == 0


def run_target(name: str) -> tuple[int, int, int, int]:
    rel, tests, mutations = TARGETS[name]
    path = ROOT / rel
    if not clean_in_git(rel):
        sys.exit(f"{rel} has uncommitted changes or is untracked; commit or stash first so a crash can always be undone with git checkout")
    original = path.read_text()
    caught = missed = stale = expected = 0
    print(f"\n== {name}: {rel} against {tests} ({len(mutations)} mutations)")
    try:
        for m in mutations:
            label, old, new = m[0], m[1], m[2]
            why = m[3] if len(m) > 3 else None
            if original.count(old) != 1:
                stale += 1; print(f"STALE   {label} (found {original.count(old)} times)"); continue
            path.write_text(original.replace(old, new, 1))
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests.split()], cwd=ROOT, capture_output=True, text=True)
            if r.returncode != 0:
                caught += 1; print(f"CAUGHT  {label}")
            elif why:
                expected += 1; print(f"MISSED  {label}  [expected: {why}]")
            else:
                missed += 1; print(f"MISSED  {label}")
    finally:
        path.write_text(original)
    return caught, missed, stale, expected


if __name__ == "__main__":
    names = sys.argv[1:] or list(TARGETS)
    bad = [n for n in names if n not in TARGETS]
    if bad:
        sys.exit(f"unknown target(s) {bad}; choose from {list(TARGETS)}")
    tot = [0, 0, 0, 0]
    for n in names:
        for i, v in enumerate(run_target(n)):
            tot[i] += v
    total = sum(tot)
    print(f"\n{tot[0]} of {total} caught; {tot[3]} equivalent mutant(s) expected to survive; {tot[1]} unexpected miss(es); {tot[2]} stale")
    sys.exit(1 if tot[1] or tot[2] else 0)

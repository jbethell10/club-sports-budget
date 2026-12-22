"""Run the budget pipeline on a real past application and write a readable HTML report.

  .venv/bin/python scripts/run_real.py private/assu_2026_2027_lines.csv --cycle 2026-2027
  .venv/bin/python scripts/run_real.py <csv> --live --confirm-spend      # real models: costs money

The input CSV has the application's line table (Account, Line Description, Event Name, Requested, Recommended,
Approved). Keep it in the git-ignored private/ folder. By default the agents are the scripted stand-ins from
evals/, so nothing leaves this machine and nothing is spent. The database is in memory; the report and the
GrantEd-style CSV are written next to the input.
"""
import argparse
import html
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import csv  # noqa: E402
import io  # noqa: E402

from budget_app.application import decision_history, import_application_csv  # noqa: E402
from budget_app.importer import import_csv  # noqa: E402
from budget_app.spend import label_by_keywords, scrub_names, spend_by_season  # noqa: E402
from budget_app.budgeter import build_budget, current_lines, export_application_csv  # noqa: E402
from budget_app.db import connect  # noqa: E402
from budget_app.policy import BudgetLine, check_line, load_policy  # noqa: E402
from budget_app.seed import create_club  # noqa: E402

e = html.escape
usd = lambda c: f"${c / 100:,.2f}"


def models(live: bool):
    if live:
        from budget_app.agent import anthropic_chat_model
        return anthropic_chat_model(), anthropic_chat_model(), anthropic_chat_model()
    from evals.scripted_budget import Accountant, PolicyAgent, Skeptic
    return Accountant("history"), PolicyAgent(), Skeptic()


def notes(conn, line_id):
    return [dict(r) for r in conn.execute("SELECT * FROM line_notes WHERE line_id=? ORDER BY id", (line_id,))]


def load_transfers(path: Path) -> tuple[str, int]:
    """Read the transfers report, scrub person names from every description, and return clean CSV text."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    scrubbed = 0
    for r in rows:
        r["Description"], n = scrub_names(r["Description"])
        scrubbed += n
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
    w.writeheader(); w.writerows(rows)
    return out.getvalue(), scrubbed


def spend_section(conn, club, policy, cycle) -> str:
    seasons = spend_by_season(conn, club)
    approved = {h.account_code: h.approved_cents for h in decision_history(conn, club, cycle)}
    cols = [x for x in ("2024-2025", "2025-2026", "2026-2027") if x in seasons]
    accts = sorted({a for s in seasons.values() for a in s} | set(approved))
    body, unc = [], 0
    for a in accts:
        cells = "".join(f"<td class='num'>{usd(seasons[c].get(a, 0)) if seasons[c].get(a) else '-'}</td>" for c in cols)
        spent = seasons.get("2025-2026", {}).get(a, 0)
        gap = max(0, spent - approved.get(a, 0)); unc += gap
        nm = policy.accounts.get(a, a)
        body.append(f"<tr><td>{e(a)} {e(nm if a != nm else '')}</td>{cells}<td class='num'>{usd(approved[a]) if approved.get(a) else '-'}</td>"
                    f"<td class='num'>{usd(gap) if gap else '-'}</td></tr>")
    flagged = []
    for r in conn.execute("SELECT t.id, t.posted_on, t.amount_cents, t.description, c.name AS cat FROM transactions t JOIN categories c "
                          "ON c.id=(SELECT category_id FROM labels WHERE txn_id=t.id ORDER BY id DESC LIMIT 1) WHERE t.account_id=? AND t.amount_cents<0", (club,)):
        from budget_app.spend import CATEGORY_ACCOUNT
        acct = CATEGORY_ACCOUNT.get(r["cat"])
        if not acct:
            continue
        fl = [f for f in check_line(policy, BudgetLine(account=acct, description=r["description"][:240], event="x", amount_cents=-r["amount_cents"]))
              if f.severity in ("error", "warning") and f.rule_id not in ("food_basis",)]
        if fl:
            chips = "".join('<span class="chip warn" title="%s">%s</span>' % (e(f.message), e(f.rule_id)) for f in fl)
            flagged.append(f"<tr><td>{e(r['posted_on'])}</td><td>{e(r['description'][:110])}</td><td class='num'>{usd(-r['amount_cents'])}</td><td>{chips}</td></tr>")
    head = "".join(f"<th>{e(c)}</th>" for c in cols)
    return (f"<h2>What you actually spent (university transfers) vs what ASSU approved</h2>"
            f"<p class=sub>Source: your transfers report: approved, non-returned, non-zero transfers only. Seasons run 1 Aug to 31 Jul, so a July transfer belongs to the season before. "
            f"These are reimbursements out of the club's university account, so they miss anything paid another way, and they are dated when the transfer ran, not when the cost was incurred. "
            f"Categories were assigned by simple keyword rules (editable), not by a model.</p>"
            f"<table><tr><th>ASSU account</th>{head}<th>ASSU approved {e(cycle)}</th><th>2025-26 spend not covered</th></tr>{''.join(body)}</table>"
            f"<p><b>If 2025-26 costs repeat, about {usd(unc)} of them have no ASSU approval behind them.</b></p>"
            + (f"<h3>Past spending the ASSU rules would question</h3><table><tr><th>Date</th><th>Transfer</th><th>Amount</th><th>Rule</th></tr>{''.join(flagged)}</table>" if flagged else ""))


def build_report(conn, club, res, policy, cycle, next_cycle, prior, live, headcounts, extra_html="", fee_cents=0) -> str:
    hist = {h.account_code: h for h in decision_history(conn, club, cycle)}
    asked = sum(h.requested_cents for h in hist.values())
    lines = current_lines(conn, res.draft_id)
    ceiling = res.ceiling_cents
    sev_cls = {"error": "bad", "warning": "warn", "document": "doc"}

    rows = []
    for ln in lines:
        ns = notes(conn, ln["id"])
        chips = []
        for n in ns:
            if n["author"] == "code" and n["rule_id"] not in ("history_stats",):
                chips.append(f'<span class="chip {sev_cls.get(n["severity"], "")}" title="{e(n["text"])}">{e(n["rule_id"])}</span>')
        like = next((json_get(n["data_json"], "likelihood") for n in ns if n["kind"] == "assessment"), "")
        hs = next((n for n in ns if n["rule_id"] == "history_stats"), None)
        hs_txt = e(hs["text"].split(" (computed")[0]) if hs else ""
        obj = [n for n in ns if n["kind"] == "objection"]
        rows.append(f"<tr><td>{e(ln['account_code'])} {e(policy.accounts.get(ln['account_code'], ''))}</td><td>{e(ln['description'])}"
                    f"<div class='sub'>{e(ln['event'])}</div></td><td class='num'>{usd(ln['amount_cents'])}</td>"
                    f"<td>{e(like)}</td><td class='sub'>{hs_txt}</td><td>{''.join(chips) or '<span class=ok>clean</span>'}"
                    f"{''.join('<span class=chip bad>objection</span>' for _ in obj)}</td></tr>")

    cut = conn.execute("SELECT * FROM grant_lines WHERE account_id=? AND cycle=? AND approved_cents < requested_cents "
                       "ORDER BY (requested_cents-approved_cents) DESC", (club, cycle)).fetchall()
    cut_rows, gap = [], 0
    for r in cut:
        gap += r["requested_cents"] - r["approved_cents"]
        fl = check_line(policy, BudgetLine(account=r["account_code"], description=r["description"], event=r["event"],
                                           amount_cents=r["requested_cents"]))
        chips = "".join(f'<span class="chip {sev_cls[f.severity]}" title="{e(f.message)}">{e(f.rule_id)}</span>' for f in fl)
        status = "cut to $0" if r["approved_cents"] == 0 else f"cut to {usd(r['approved_cents'])}"
        cut_rows.append(f"<tr><td>{e(r['account_code'])} {e(policy.accounts.get(r['account_code'], ''))}</td><td>{e(r['description'][:150])}"
                        f"</td><td class='num'>{usd(r['requested_cents'])}</td><td>{status}</td><td>{chips}</td></tr>")

    acct_rows = "".join(f"<tr><td>{e(h.account_code)} {e(policy.accounts.get(h.account_code, ''))}</td><td class='num'>{usd(h.requested_cents)}</td>"
                        f"<td class='num'>{usd(h.approved_cents)}</td><td class='num'>{h.funded_share:.0%}</td>"
                        f"<td>{h.lines_unfunded} of {h.lines} lines cut to $0</td></tr>" for h in hist.values())

    scen = ""
    if headcounts:
        reg = next((ln for ln in lines if ln["account_code"] == "2980" and "player" in ln["description"].lower()), None)
        base = reg["amount_cents"] if reg else 0
        head = (ceiling or 0) - res.total_cents
        out = []
        for label, n in headcounts:
            amt = n * fee_cents
            delta = amt - base
            out.append(f"<tr><td>{e(label)}</td><td class='num'>{n}</td><td class='num'>{usd(amt)}</td><td class='num'>{'+' if delta >= 0 else '-'}{usd(abs(delta))}</td>"
                       f"<td>{'fits under the ceiling' if delta <= head else 'does <b>not</b> fit: other lines must shrink by ' + usd(delta - head)}</td></tr>")
        scen = ("<h2>Numbers to confirm: player registration</h2><p class='sub'>The draft holds the player registration line "
                f"at {usd(base)}. Headroom left under the ceiling: <b>{usd(head)}</b>. The scenarios price each registration at {usd(fee_cents)}. "
                "Counts are ones you supplied; no names or contact details are used.</p>"
                "<table><tr><th>If you register</th><th>Players</th><th>Cost at the fee</th><th>Change</th><th>Against the ceiling</th></tr>" + "".join(out) + "</table>")

    say = []
    for ln in lines:
        for n in notes(conn, ln["id"]):
            if n["author"] in ("policy", "skeptic", "accountant") and n["rule_id"] != "history_stats":
                tag = {"assessment": "Policy agent", "objection": "Skeptic objection" + (" (verified by code)" if n["verified"] else " (unverified)"),
                       "no_objection": "Skeptic: no objection", "revision": "Accountant revision"}.get(n["kind"], n["author"])
                say.append(f"<tr><td class='sub'>{e(ln['description'][:60])}</td><td>{e(tag)}</td><td class='sub'>{e(n['text'])}</td></tr>")
    dropped = conn.execute("SELECT d.rationale, o.description, o.amount_cents FROM draft_lines d JOIN draft_lines o ON o.id=d.replaces_id "
                           "WHERE d.draft_id=? AND d.status='dropped'", (res.draft_id,)).fetchall()
    drop_html = "".join(f"<tr><td>{e(r['description'][:90])}</td><td class='num'>{usd(r['amount_cents'])}</td><td class='sub'>{e(r['rationale'])}</td></tr>" for r in dropped)
    runs = "".join(f"<tr><td>{e(r['label'].split(':')[0])}</td><td>{r['turns']}</td><td class='num'>${r['cost_usd']:.2f}</td><td>{e(r['status'])}</td></tr>"
                   for r in conn.execute("SELECT * FROM agent_runs ORDER BY id"))
    n_err = conn.execute("SELECT COUNT(*) FROM agent_steps WHERE is_error=1").fetchone()[0]
    agents_html = ("<h2>What the agents said (their words are unverified unless marked)</h2><table><tr><th>Line</th><th>Who</th><th>Said</th></tr>"
                   + "".join(say) + "</table>"
                   + (f"<h3>Lines dropped during revision</h3><table><tr><th>Line</th><th>Amount</th><th>Reason</th></tr>{drop_html}</table>" if dropped else "")
                   + f"<h3>Runs</h3><table><tr><th>Agent</th><th>Turns</th><th>Cost</th><th>Status</th></tr>{runs}</table>"
                   f"<p class=sub>{n_err} tool call(s) were rejected by code and fed back to the model.</p>") if say or dropped else ""

    status_txt = {"ready_for_review": "Ready for human review", "needs_attention": "Needs attention", "incomplete": "Incomplete"}[res.status]
    bar = int(100 * res.total_cents / ceiling) if ceiling else 0
    return f"""<!doctype html><meta charset=utf-8><title>Draft funding request {e(next_cycle)}</title>
<style>body{{font:15px/1.45 -apple-system,system-ui,sans-serif;max-width:1100px;margin:28px auto;padding:0 18px;color:#1d1d1f}}
h1{{font-size:24px;margin:0}}h2{{font-size:17px;margin:30px 0 8px}}.sub{{color:#6e6e73;font-size:13px}}
.banner{{background:#fff4e5;border:1px solid #f0c36d;border-radius:8px;padding:10px 14px;margin:14px 0}}
.kpis{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}.kpi{{flex:1;min-width:150px;border:1px solid #e3e3e6;border-radius:10px;padding:10px 14px}}
.kpi b{{display:block;font-size:21px}}table{{border-collapse:collapse;width:100%;font-size:13.5px}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #ececef;vertical-align:top}}
th{{color:#6e6e73;font-weight:600}}.num{{text-align:right;white-space:nowrap}}.chip{{display:inline-block;border-radius:10px;padding:1px 8px;margin:1px 3px 1px 0;font-size:12px;background:#eee}}
.bad{{background:#fde2e1}}.warn{{background:#fff0c9}}.doc{{background:#e2edfd}}.ok{{color:#2e7d32}}
.meter{{height:10px;background:#eee;border-radius:6px;overflow:hidden;margin-top:6px}}.meter i{{display:block;height:100%;background:#4a7bd0;width:{bar}%}}</style>
<h1>Draft funding request for {e(next_cycle)}</h1>
<div class=sub>Built from the {e(cycle)} application and the funder's published rules. Pipeline: Accountant, Policy agent, Skeptic, code orchestrator.</div>
<div class=banner><b>Draft for human review, not a submission.</b> {"Real models ran." if live else "The agents here are <b>scripted stand-ins</b> (no model call, nothing left this machine): the Accountant re-asks for lines ASSU paid, at last year's approved amount +4%. That is the baseline a real model has to improve on."}
The ASSU rules are transcribed by hand and not confirmed with ASSU. The funder decides, not this tool.</div>
<div class=kpis>
<div class=kpi>Last year requested<b>{usd(asked)}</b></div>
<div class=kpi>Last year approved<b>{usd(prior)}</b><span class=sub>{prior / asked:.0%} of the request</span></div>
<div class=kpi>Ceiling (+4%)<b>{usd(ceiling)}</b></div>
<div class=kpi>This draft<b>{usd(res.total_cents)}</b><div class=meter><i></i></div></div>
<div class=kpi>Rule errors<b>{res.errors}</b><span class=sub>{status_txt}</span></div></div>
<h2>The draft ({len(lines)} lines)</h2>
<table><tr><th>Account</th><th>Line</th><th>Amount</th><th>Likelihood</th><th>History (computed by code)</th><th>Checks</th></tr>{''.join(rows)}</table>
<p class=sub>Chips: <span class="chip bad">error</span> breaks a published rule <span class="chip warn">warning</span> discretion or precedent <span class="chip doc">document</span> paperwork needed. Hover a chip for the rule.
Likelihood is the Policy agent's opinion; the history column is what code computed from last year's decisions.</p>
<h2>How ASSU treated each account last year</h2><table><tr><th>Account</th><th>Asked</th><th>Approved</th><th>Share</th><th>Cuts</th></tr>{acct_rows}</table>
<h2>Asked for last year and not fully funded: {usd(gap)} that must come from elsewhere</h2>
<p class=sub>The draft above only re-asks for what ASSU paid, so these costs need your other sources (dues, TSF, alumni funds) or a better case. Chips show rule issues in the original wording, not why ASSU cut them: the application records no reasons except on two lines.</p>
<table><tr><th>Account</th><th>Line</th><th>Asked</th><th>Outcome</th><th>Rule flags</th></tr>{''.join(cut_rows)}</table>
{scen}
{extra_html}
{agents_html}
<h2>What this report does not tell you</h2><ul class=sub>
<li>No live model has seen your data. A real Accountant might propose new needs, and the Skeptic is meant to challenge them; neither is exercised here.</li>
<li>One cycle of history is a small sample. ASSU's rules and budget change, and the {e(next_cycle)} guidelines may differ.</li>
<li>Membership counts in the application must be accurate. Compare them with your roster before submitting.</li></ul>"""


def json_get(s, k):
    import json
    return json.loads(s).get(k, "")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--cycle", default="2026-2027")
    ap.add_argument("--next-cycle", default="2027-2028")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--confirm-spend", action="store_true")
    ap.add_argument("--cap", type=float, default=3.0)
    ap.add_argument("--transfers", default="", help="the university transfers report CSV (names are scrubbed locally before import)")
    ap.add_argument("--keep-db", default="", help="keep the database (full trace) at this new path, e.g. private/live.db")
    ap.add_argument("--fee-cents", type=int, default=0, help="per-player registration fee in cents; needed for --players scenarios")
    ap.add_argument("--players", action="append", default=[], metavar="LABEL=N", help="registration scenarios, e.g. 'on the roster=52'")
    a = ap.parse_args()
    if a.live and not a.confirm_spend:
        raise SystemExit("Refusing to call the API without --confirm-spend.")
    src = Path(a.csv)
    if a.keep_db and Path(a.keep_db).exists():
        raise SystemExit(f"{a.keep_db} exists; pick a new path so an old trace is never overwritten")
    conn = connect(a.keep_db or ":memory:")
    club = create_club(conn, "My Club")
    imp = import_application_csv(conn, club, a.cycle, src.read_text())
    extra, tinfo = "", ""
    if a.transfers:
        tcsv, scrubbed = load_transfers(Path(a.transfers))
        ti = import_csv(conn, club, tcsv, "university_transfers")
        labels = label_by_keywords(conn, club)
        tinfo = f"; transfers: {ti.added} imported, {ti.skipped} skipped (pending/returned/$0), {len(ti.errors)} errors, {scrubbed} name(s) scrubbed, labels {labels}"
    prior = sum(h.approved_cents for h in decision_history(conn, club, a.cycle))
    policy = load_policy()
    res = build_budget(conn, club, *models(a.live), policy, a.next_cycle, prior, max_usd=a.cap)
    if a.players and not a.fee_cents:
        raise SystemExit("--players scenarios need --fee-cents (the per-player registration fee, in cents)")
    counts = [(s.rsplit("=", 1)[0], int(s.rsplit("=", 1)[1])) for s in a.players]
    out = src.with_name(f"report_{'live' if a.live else 'scripted'}.html")
    if a.transfers:
        extra = spend_section(conn, club, policy, a.cycle)
    out.write_text(build_report(conn, club, res, policy, a.cycle, a.next_cycle, prior, a.live, counts, extra, a.fee_cents))
    src.with_name(f"grant_draft_{'live' if a.live else 'scripted'}.csv").write_text(export_application_csv(conn, club, res.draft_id, policy))
    print(f"imported {imp.added} lines ({len(imp.errors)} errors); draft {res.status}: {res.lines} lines, total {usd(res.total_cents)} "
          f"of ceiling {usd(res.ceiling_cents)}, rule errors {res.errors}, cost ${res.cost_usd:.2f}{tinfo}\nreport: {out}")

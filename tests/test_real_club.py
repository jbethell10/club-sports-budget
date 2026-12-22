"""What a real club needs: setting up, importing its own files, its funder's document, and changing a draft by hand."""
import base64
import io
import re

import pytest
from fastapi.testclient import TestClient

from budget_app import __main__ as launcher
from budget_app import clubs, drafting, guidelines
from budget_app.agent import SearchIn, Toolbox
from budget_app.api import app, team_mode
from budget_app.application import import_application_csv
from budget_app.db import connect
from budget_app.importer import Columns, import_csv, inspect
from budget_app.policy import account_code, available_packs, load_policy_id
from budget_app.privacy import Masker
from budget_app.spend import label_by_keywords
from tests.test_drafts_api import wait
from tests.test_rag import embed

ASSU = "assu-undergraduate-2026-27"
HISTORY = """Annual grant application 2026-2027

Account,Line Description,Event Name,Requested Amount,Recommended Amount,Approved Amount
2900 Honoraria,Certified referees for ten home games at $200 per game,Home season,"$2,000.00","$2,000.00","$2,000.00"
2980 Registration & Tickets,League registration fee for the varsity side,League season,"$4,000.00","$4,000.00","$4,000.00"
2990 Travel,Charter bus to the conference championship,Conference championship,"$6,000.00","$6,000.00","$6,000.00"
TOTAL,,,"$12,000.00","$12,000.00","$12,000.00"
"""


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A new copy of the app, with nobody in it."""
    monkeypatch.setenv("BUDGET_DB", str(tmp_path / "club.db"))
    for k in ("AGENT_ENABLED", "BUDGET_POLICY", "BUDGET_HANDBOOK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(drafting, "_embedder", embed)
    client = TestClient(app)

    def call(method, url, code="", **body):
        r = client.request(method, "/api" + url, headers={"Authorization": f"Bearer {code}"} if code else {}, json=body or None)
        return r.status_code, r.json()
    yield call
    app.dependency_overrides.clear()


def start_club(call, name="Rowing Club"):
    code, body = call("POST", "/setup", club=name, person="Robin", role="financial_officer", policy_id=ASSU)
    assert code == 201
    return body["code"]


@pytest.fixture
def club_draft(fresh):
    """A real club's finished draft, written by the scripted agents posing as live models."""
    me = start_club(fresh)
    assert fresh("POST", "/applications/import", me, cycle="2026-2027", csv_text=HISTORY)[1]["added"] == 3
    app.dependency_overrides[team_mode] = lambda: {"live": True, "model": "test", "make": drafting.practice_models}
    draft = fresh("POST", "/drafts", me)[1]["id"]
    wait(lambda m, u: fresh(m, u, me), draft)

    def call(method, url="", **body):
        return fresh(method, f"/drafts/{draft}{url}", me, **body)
    return call


# ---- setup and people ------------------------------------------------------------------------------------

def test_setup_works_once_and_only_offers_real_funders(fresh):
    s = fresh("GET", "/setup")[1]
    assert s["needed"] and ASSU in [p["id"] for p in s["packs"]] and "example-funder" not in [p["id"] for p in s["packs"]]
    assert fresh("POST", "/setup", club="X Club", person="Al", role="president", policy_id="../secrets")[0] == 422
    assert fresh("GET", "/setup")[1]["needed"]                                                  # a bad try leaves nothing behind
    me = start_club(fresh)
    assert fresh("GET", "/me", me)[1]["account_name"] == "Rowing Club"
    assert fresh("GET", "/club", me)[1]["funder"]["id"] == ASSU
    assert not fresh("GET", "/setup")[1]["needed"]
    assert fresh("POST", "/setup", club="Taken Over", person="Mallory", role="president", policy_id=ASSU)[0] == 409


def test_a_brand_new_club_can_open_every_page(fresh):
    me = start_club(fresh)
    semester = fresh("GET", "/meta", me)[1]["semesters"][-1]
    for url in (f"/summary?semester={semester}", "/transactions", "/drafts", "/proposals", "/events-summary", "/club"):
        assert fresh("GET", url, me)[0] == 200, url


def test_officers_add_and_remove_people_and_viewers_cannot(fresh):
    me = start_club(fresh)
    viewer = fresh("POST", "/club/people", me, name="Vic", role="advisor")[1]["code"]
    people = {p["name"]: p["id"] for p in fresh("GET", "/club", viewer)[1]["people"]}
    assert set(people) == {"Robin", "Vic"}
    for method, url, body in [("POST", "/club/people", {"name": "Eve", "role": "president"}), ("DELETE", f"/club/people/{people['Robin']}", {}),
                              ("PUT", "/club/funder", {"policy_id": ASSU}), ("DELETE", "/club/guidelines", {}), ("POST", "/club/guidelines/download", {})]:
        assert fresh(method, url, viewer, **body)[0] == 403, url
    assert fresh("DELETE", f"/club/people/{people['Robin']}", me)[0] == 409                      # never the last officer
    assert fresh("DELETE", f"/club/people/{people['Vic']}", me)[0] == 200
    assert fresh("GET", "/me", viewer)[0] == 401
    assert fresh("DELETE", "/club/people/999", me)[0] == 404


def test_an_unknown_rules_pack_creates_nothing(conn):
    with pytest.raises(ValueError):
        clubs.first_setup(conn, "Club", "Robin", "president", "no-such-funder")
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_a_lost_code_can_be_replaced(conn):
    old = clubs.first_setup(conn, "Club", "Robin", "president", ASSU)
    (name, club, new), = clubs.new_code(conn, "robin")
    from budget_app.auth import user_for_token
    assert (name, club) == ("Robin", "Club") and user_for_token(conn, new) and user_for_token(conn, old) is None
    assert clubs.new_code(conn, "nobody") == []


def test_other_host_names_are_refused():
    assert TestClient(app, base_url="http://evil.example").get("/api/setup").status_code == 400


# ---- imports ---------------------------------------------------------------------------------------------

VENMO = """Account Statement - (@some-club) ,,,,,,,,
Account Activity,,,,,,,,
,ID,Datetime,Type,Status,Note,From,To,Amount (total)
,,,,,,,,"$1,000.00"
,1,2026-10-01T10:00:00,Payment,Complete,"dues, from Priya",Priya Raman,Some Club,+ $60.00
,2,2026-10-02T10:00:00,Payment,Complete,pizza for team,Some Club,Grant Okoro,- $45.50
,3,2026-10-03T10:00:00,Standard Transfer,Complete,,,,"- $500.00"
,4,2026-10-04T10:00:00,Charge,Pending,dues,Lee Wong,Some Club,+ $60.00
,,,,,,,,,"In case of errors, contact us"
"""


def test_a_real_shaped_venmo_statement(conn, club):
    assert inspect(VENMO)["format"] == "venmo"
    r = import_csv(conn, club, VENMO, "venmo")
    assert (r.added, r.skipped, r.errors) == (2, 2, [])                                         # not the bank transfer, not the pending row
    assert import_csv(conn, club, VENMO, "venmo").duplicates == 2


def test_agents_see_numbers_instead_of_venmo_names(conn, club):
    import_csv(conn, club, VENMO, "venmo")
    import_csv(conn, club, "Date,Description,Debit,Credit,Reference\n10/05/2026,ANNUAL GRANT for club,,100.00,G1\n", "grant_stanford")
    tb = Toolbox(conn, club, [], 1)
    seen = str(tb.search_ledger(SearchIn(query="dues", limit=20))) + str(tb.search_ledger(SearchIn(query="pizza", limit=20)))
    assert "Person 1" in seen and "Person 2" in seen and not re.search("Priya|Raman|Okoro", seen)
    assert tb.search_ledger(SearchIn(query="okoro", limit=20))["results"] == []                 # searching can't confirm a name either
    assert "GRANT" in str(tb.search_ledger(SearchIn(query="annual", limit=20)))                 # a member called Grant doesn't hide the grant
    assert Masker(conn, club).text("ask Priya Raman at p@x.edu or 650-555-0199") == "ask [name] at [contact] or [contact]"


def test_any_other_csv_once_a_person_names_the_columns(conn, club):
    bank = "My Bank,,,\nPosted,Memo,Out,In\n1/5/2027,Bus deposit,\"1,200.00\",\nJan 6, 2027,x,,\n01/07/27,Dues batch,,300\n,Subtotal,1200,300\n"
    info = inspect(bank)
    assert info["format"] is None and info["columns"] == ["Posted", "Memo", "Out", "In"]
    r = import_csv(conn, club, bank, "custom", Columns(date="Posted", description="Memo", money_out="Out", money_in="In"))
    rows = [(t["posted_on"], t["amount_cents"]) for t in conn.execute("SELECT * FROM transactions ORDER BY id")]
    assert r.added == 2 and rows == [("2027-01-05", -120_000), ("2027-01-07", 30_000)]
    card = "Date,What,Cost\n2027-02-01,Balls,80.00\n2027-02-02,Refund,(20.00)\nsoon,Bad date,5\n"
    r = import_csv(conn, club, card, "custom", Columns(date="Date", description="What", amount="Cost", amount_means_spending=True))
    assert r.added == 2 and len(r.errors) == 1 and "soon" in r.errors[0]
    assert [t[0] for t in conn.execute("SELECT amount_cents FROM transactions ORDER BY id")][2:] == [-8_000, 2_000]     # a bracketed refund is money back
    with pytest.raises(ValueError):
        import_csv(conn, club, card, "custom", Columns(date="Date", description="What", amount="Cost", money_out="Cost"))


def test_importing_sorts_the_obvious_rows_and_leaves_the_rest_to_a_person(fresh):
    me = start_club(fresh)
    r = fresh("POST", "/import", me, format="venmo", csv_text=VENMO)[1]
    assert (r["added"], r["labeled"]) == (2, 2)
    fresh("POST", "/import", me, format="grant_stanford", csv_text="Date,Description,Debit,Credit,Reference\n10/05/2026,ZZZ MISC,5.00,,G1\n")
    cats = {t["description"]: t["category"] for t in fresh("GET", "/transactions", me)[1]}
    assert cats["dues, from Priya"] == "Dues" and cats["pizza for team"] == "Food" and cats["ZZZ MISC"] is None


def test_reversed_rows_are_not_labeled_twice(conn, club):
    from budget_app.ledger import reverse_transaction
    import_csv(conn, club, VENMO, "venmo")
    reverse_transaction(conn, club, 2, "wrong")
    assert label_by_keywords(conn, club, unmatched=None) == {"Dues": 1, "Food": 1}


def test_an_application_with_a_title_a_total_and_named_accounts(conn, club):
    r = import_application_csv(conn, club, "2026-2027", HISTORY)
    assert (r.added, r.errors) == (3, [])
    assert [x[0] for x in conn.execute("SELECT account_code FROM grant_lines ORDER BY id")] == ["2900", "2980", "2990"]
    assert account_code("01-7750-30-2980") == account_code("2980 Registration & Tickets") == account_code("2980 (Registration)") == "2980"


# ---- the funder's document -------------------------------------------------------------------------------

DOC = """Undergraduate Funding Policies

2990 Travel
Lodging is funded up to $50 per student per night. Lodging is only for competitions.
Groups must book the cheapest option available.

General
Every group must submit receipts within 30 days of an event."""


def test_a_document_becomes_quotable_pieces_that_no_account_filter_can_hide():
    pieces = guidelines.split(DOC * 5, "Funder", load_policy_id(ASSU).accounts)
    assert all(len(p.text) <= guidelines.TARGET + 100 and p.applies_to("2900") for p in pieces)
    lodging = next(p for p in pieces if "Lodging is funded" in p.text)
    assert lodging.title == "2990 Travel" and "$50 per student per night. Lodging is only for competitions." in lodging.text
    assert "".join(DOC.replace("2990 Travel", "").split()) in "".join("".join(p.text.split()) for p in pieces).replace("2990Travel", "")   # nothing is lost


def test_upload_text_and_reject_what_cannot_be_read(fresh):
    me = start_club(fresh)

    def upload(name, data):
        return fresh("POST", "/club/guidelines", me, filename=name, data_base64=base64.b64encode(data).decode())
    assert upload("rules.txt", DOC.encode())[0] == 200
    assert fresh("GET", "/club", me)[1]["guidelines"]["name"] == "rules.txt"
    for name, data in [("rules.docx", b"PK.."), ("empty.txt", b"  "), ("broken.pdf", b"%PDF-1.4 nope")]:
        assert upload(name, data)[0] == 422, name
    assert fresh("GET", "/club", me)[1]["guidelines"]["name"] == "rules.txt"                     # a failed upload changes nothing
    fresh("PUT", "/club/funder", me, policy_id=ASSU)
    assert fresh("GET", "/club", me)[1]["guidelines"]
    other = next(p.id for p in available_packs() if p.id != ASSU)
    fresh("PUT", "/club/funder", me, policy_id=other)
    assert fresh("GET", "/club", me)[1]["guidelines"] is None                                    # the old funder's document goes with it


def test_a_scanned_pdf_is_refused_with_a_reason():
    from pypdf import PdfWriter
    w, buf = PdfWriter(), io.BytesIO()
    w.add_blank_page(200, 200)
    w.write(buf)
    with pytest.raises(ValueError, match="scan"):
        guidelines.extract_text("scan.pdf", buf.getvalue())


def test_download_uses_the_packs_address_and_explains_failures(monkeypatch):
    import httpx
    asked = []

    def fake(url, **kw):
        asked.append(url)
        return httpx.Response(200, text=DOC, headers={"content-type": "text/plain"}, request=httpx.Request("GET", url))
    monkeypatch.setattr(guidelines.httpx, "get", fake)
    assert "Lodging" in guidelines.download(load_policy_id(ASSU))[1]
    assert asked[0].startswith("https://docs.google.com/document/d/") and asked[0].endswith("export?format=txt")
    monkeypatch.setattr(guidelines.httpx, "get", lambda url, **kw: httpx.Response(200, text="<html>", headers={"content-type": "text/html"}, request=httpx.Request("GET", url)))
    with pytest.raises(ValueError, match="sign-in"):
        guidelines.download(load_policy_id(ASSU))


def test_the_uploaded_document_is_what_the_agents_search(fresh, monkeypatch):
    me, seen = start_club(fresh), {}
    fresh("POST", "/club/guidelines", me, filename="rules.txt", data_base64=base64.b64encode(DOC.encode()).decode())
    fresh("POST", "/applications/import", me, cycle="2026-2027", csv_text=HISTORY)
    real = drafting.build_index
    monkeypatch.setattr(drafting, "build_index", lambda *a: seen.setdefault("index", real(*a)))
    app.dependency_overrides[team_mode] = lambda: {"live": True, "model": "test", "make": drafting.practice_models}
    wait(lambda m, u: fresh(m, u, me), fresh("POST", "/drafts", me)[1]["id"])
    assert "cheapest option" in " ".join(c.text for c in seen["index"].chunks.values() if c.kind == "handbook")


# ---- starting a draft ------------------------------------------------------------------------------------

def test_a_real_club_never_gets_scripted_agents(fresh):
    me = start_club(fresh)
    fresh("POST", "/applications/import", me, cycle="2026-2027", csv_text=HISTORY)
    assert fresh("GET", "/drafts", me)[1]["needs_key"] is True
    code, body = fresh("POST", "/drafts", me)
    assert code == 409 and "API key" in body["detail"]


def test_spending_alone_is_enough_to_start(fresh):
    me = start_club(fresh)
    app.dependency_overrides[team_mode] = lambda: {"live": True, "model": "test", "make": drafting.practice_models}
    assert fresh("POST", "/drafts", me)[0] == 409                                               # nothing to go on yet
    fresh("POST", "/import", me, format="venmo", csv_text=VENMO)
    d = fresh("POST", "/drafts", me, prior_award_cents=1_000_000)[1]["id"]
    view = wait(lambda m, u: fresh(m, u, me), d)
    assert view["ceiling_cents"] == 1_040_000 and re.fullmatch(r"\d{4}-\d{4}", view["cycle"])


def test_why_a_run_stopped_is_told_without_the_raw_error():
    class AuthenticationError(Exception):
        pass
    assert "API key" in drafting._in_plain_words(AuthenticationError("sk-secret"))
    assert "credit" in drafting._in_plain_words(Exception("Your credit balance is too low"))
    assert "sk-secret" not in drafting._in_plain_words(Exception("sk-secret"))


# ---- changing a draft by hand ------------------------------------------------------------------------------

BUS = {"account": "2990", "description": "Charter bus to the conference championship", "event": "Conference championship", "amount_cents": 610_000}


def line(view, words):
    return next(x for x in view["lines"] if words in x["description"])


def test_change_add_and_remove_lines(club_draft):
    d = club_draft("GET")[1]
    bus = line(d, "bus")
    code, after = club_draft("PUT", f"/lines/{bus['id']}", **BUS)
    new = line(after, "bus")
    assert code == 200 and new["amount_cents"] == 610_000 and new["edited_by"] == "Robin" and new["id"] != bus["id"]
    assert after["total_cents"] == d["total_cents"] - bus["amount_cents"] + 610_000
    assert {c["source_id"] for c in bus["citations"]} <= {c["source_id"] for c in new["citations"]}  # its rules came along
    assert club_draft("PUT", f"/lines/{bus['id']}", **BUS)[0] == 409                             # the replaced version can't be edited again
    after = club_draft("DELETE", f"/lines/{new['id']}")[1]
    assert after["dropped"][-1]["dropped_by"] == "Robin" and not any("bus" in x["description"] for x in after["lines"])


def test_a_persons_line_meets_the_same_rules(club_draft):
    before = club_draft("GET")[1]
    ref = {"account": "2900", "description": "Referees for the spring games", "event": "Spring season"}
    code, body = club_draft("POST", "/lines", **ref, amount_cents=75_000, basis={"unit": "game", "units": 3, "unit_cents": 25_000})
    assert code == 409 and "$200" in body["detail"]
    code, body = club_draft("POST", "/lines", **ref, amount_cents=99_999, basis={"unit": "game", "units": 1, "unit_cents": 10_000})
    assert code == 409 and "count times" in body["detail"]
    assert club_draft("GET")[1]["lines"] == before["lines"]
    after = club_draft("POST", "/lines", **ref, amount_cents=20_000, basis={"unit": "game", "units": 1, "unit_cents": 20_000})[1]
    assert "rule:referee_cap" in [c["source_id"] for c in line(after, "spring games")["citations"]]   # attached by code


def test_going_over_the_ceiling_needs_a_written_reason(club_draft):
    big = {"account": "2990", "description": "Coach travel to the national final", "event": "Nationals", "amount_cents": 500_000}
    d = club_draft("POST", "/lines", **big)[1]
    assert d["state"] == "needs_attention" and "ceiling" in d["problems"][0]["message"]
    d = club_draft("PUT", "/justification", text="We qualified for nationals for the first time.")[1]
    assert d["total_cents"] > d["ceiling_cents"] and [p["severity"] for p in d["problems"]] == ["warning"]
    assert "qualified for nationals" in club_draft("GET", "/export")[1]["csv"]
    d = club_draft("PUT", "/justification", text=" ")[1]
    assert d["state"] == "needs_attention" and [p["severity"] for p in d["problems"]] == ["error"]   # taking the reason back blocks approval
    assert club_draft("POST", "/review", decision="approve")[0] == 409


def test_a_line_without_a_known_rule_waits_for_a_persons_name(club_draft, monkeypatch):
    from budget_app import edits, research
    for m in (edits, research):
        monkeypatch.setattr(m, "governing_rules", lambda policy, ln: [])
    for x in club_draft("GET")[1]["lines"]:
        if x["needs_confirmation"]:
            club_draft("POST", f"/lines/{x['id']}/confirm")
    club_draft("PUT", "/justification", text="New pads for safety.")                              # so that only the missing rule stands in the way
    d = club_draft("POST", "/lines", account="2955", description="Two sets of goal post pads", event="Home season", amount_cents=30_000)[1]
    pads = line(d, "pads")
    assert pads["needs_confirmation"] and d["state"] == "needs_attention"
    d = club_draft("POST", f"/lines/{pads['id']}/confirm")[1]
    assert line(d, "pads")["confirmed_by"] == "Robin" and d["state"] == "ready_for_review"


def test_too_small_a_request_is_a_live_problem(club_draft):
    d = club_draft("GET")[1]
    for x in d["lines"][1:]:
        d = club_draft("DELETE", f"/lines/{x['id']}")[1]
    assert d["state"] == "needs_attention" and "$7,500" in d["problems"][0]["message"]


def test_an_unfinished_run_needs_every_line_confirmed(club_draft, tmp_path):
    conn = connect(str(tmp_path / "club.db"))
    conn.execute("UPDATE budget_drafts SET status='incomplete'")
    conn.commit()
    d = club_draft("GET")[1]
    assert all(x["needs_confirmation"] for x in d["lines"])
    for i, x in enumerate(d["lines"], 1):
        after = club_draft("POST", f"/lines/{x['id']}/confirm")[1]
        assert after["state"] == ("ready_for_review" if i == len(d["lines"]) else "incomplete")
    assert club_draft("POST", "/review", decision="approve")[1] == {"status": "approved"}


def test_an_approved_draft_is_final_and_other_people_cannot_edit(club_draft, fresh):
    d = club_draft("GET")[1]
    for x in d["lines"]:
        d = club_draft("POST", f"/lines/{x['id']}/confirm")[1]
    assert club_draft("POST", "/review", decision="approve")[0] == 200
    target = f"/lines/{d['lines'][0]['id']}"
    for method, url, body in [("POST", "/lines", BUS), ("PUT", target, BUS), ("DELETE", target, {}), ("POST", target + "/confirm", {}), ("PUT", "/justification", {"text": "x"})]:
        assert club_draft(method, url, **body)[0] == 409, (method, url)


def test_viewers_and_other_clubs_cannot_change_a_draft(club_draft, fresh, tmp_path):
    from budget_app.auth import create_user
    from budget_app.seed import create_club
    conn = connect(str(tmp_path / "club.db"))
    d = club_draft("GET")[1]
    viewer, stranger = create_user(conn, 1, "Vic", "advisor"), create_user(conn, create_club(conn, "B"), "Bo", "president")
    for who, want in ((viewer, 403), (stranger, 404)):
        for method, url, body in [("POST", "/lines", BUS), ("PUT", f"/lines/{d['lines'][0]['id']}", BUS), ("DELETE", f"/lines/{d['lines'][0]['id']}", {}),
                                  ("POST", f"/lines/{d['lines'][0]['id']}/confirm", {}), ("PUT", "/justification", {"text": "x"})]:
            assert fresh(method, f"/drafts/{d['id']}{url}", who, **body)[0] == want


# ---- the launcher ------------------------------------------------------------------------------------------

def test_env_file_and_key_prompt(tmp_path, monkeypatch):
    monkeypatch.delenv(launcher.KEY, raising=False)
    monkeypatch.setenv("SET_ALREADY", "mine")
    env = tmp_path / ".env"
    env.write_text("# note\nexport OTHER_SETTING='x y'\nSET_ALREADY=theirs")
    monkeypatch.setenv("OTHER_SETTING", "gone")
    monkeypatch.delenv("OTHER_SETTING")
    launcher.load_env(env)
    import os
    assert os.environ["OTHER_SETTING"] == "x y" and os.environ["SET_ALREADY"] == "mine"
    typed = iter(["bad", "good"])
    monkeypatch.setattr(launcher.getpass, "getpass", lambda _: next(typed))
    monkeypatch.setattr(launcher, "key_problem", lambda k: "no" if k == "bad" else "")
    launcher.ask_for_key(env)
    assert env.read_text().endswith("SET_ALREADY=theirs\nANTHROPIC_API_KEY=good\n") and env.stat().st_mode & 0o077 == 0
    monkeypatch.delenv(launcher.KEY)


# ---- the rules packs -----------------------------------------------------------------------------------------

def test_every_stanford_group_has_a_pack_and_every_rule_in_it_can_run():
    packs = {p.id: p for p in available_packs()}
    assert set(packs) == {ASSU, "gsc-graduate-2026-27", "other-funder"}
    for p in packs.values():
        assert not p.verified and p.note and len({r.id for r in p.rules}) == len(p.rules)
        for r in p.rules:
            assert set(r.accounts) <= {"*", *p.accounts} and (not r.pattern or re.compile(r.pattern)) and (r.type != "unit_cap" or (r.unit and r.max_cents)), r.id


def test_graduate_limits():
    from budget_app.policy import Basis, BudgetLine, check_budget, check_line
    gsc = load_policy_id("gsc-graduate-2026-27")
    kit = dict(account="2940", description="Match jerseys", event="Season", basis=Basis(unit="player", units=10, unit_cents=5000), amount_cents=50_000)
    assert "uniform_cap" in [f.rule_id for f in check_line(gsc, BudgetLine(**kit)) if f.severity == "error"]
    fly = BudgetLine(account="2990", description="Flights to nationals", event="Nationals", amount_cents=10_000)
    assert "no_flights" in [f.rule_id for f in check_line(gsc, fly) if f.severity == "error"]
    big = [BudgetLine(account="2955", description="Goal posts", event="Season", amount_cents=n) for n in (700_000, 700_001)]
    assert [[f.rule_id for f in check_budget(gsc, [x]).errors] for x in big] == [[], ["above_annual_maximum"]]


def test_a_funder_without_known_limits_sets_no_ceiling(conn, club):
    from budget_app.budgeter import create_draft
    from budget_app.policy import BudgetLine, check_budget
    other = load_policy_id("other-funder")
    d = create_draft(conn, club, "2027-2028", other, 1_000_000)
    assert conn.execute("SELECT ceiling_cents FROM budget_drafts WHERE id=?", (d,)).fetchone()[0] is None
    assert check_budget(other, [BudgetLine(account="2955", description="Boats", event="Season", amount_cents=9_000_000)], 1_000_000).ok

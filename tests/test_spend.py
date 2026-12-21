from datetime import date

from budget_app import ledger
from budget_app.importer import import_csv
from budget_app.ledger import NewTransaction
from budget_app.policy import BudgetLine, check_line, load_policy
from budget_app.spend import label_by_keywords, scrub_names, season_of, spend_by_season

POLICY = load_policy()


def add(conn, club, cents, desc, d=date(2026, 3, 1)):
    return ledger.add_transaction(conn, club, NewTransaction(posted_on=d, amount_cents=cents, description=desc, counterparty="", source="t"), occurrence=0)


def test_season_boundary_is_august():
    assert season_of(date(2026, 7, 31)) == "2025-2026" and season_of(date(2026, 8, 1)) == "2026-2027"
    assert season_of(date(2027, 1, 5)) == "2026-2027"


def test_scrub_names_removes_person_names_but_not_organizations():
    t, n = scrub_names("Payment to Zelda Quimby (Fake Fitness LLC) set-piece coaching; payment to FAKEORG account for kit; stuff \u00bf more")
    assert "Zelda" not in t and "[person]" in t and n == 1
    assert "FAKEORG account" in t and "\u00bf" not in t
    for phrase in ("Payment to Ann Lee for", "payment to Ann Lee for", "Reimbursement to Ann Lee for", "PAYMENT TO Ann Lee for"):
        assert "Ann" not in scrub_names(phrase)[0], phrase         # the verb may be any case; the name is what matters


def test_keyword_labels_cover_the_common_cases_and_mark_who_decided(conn, club):
    ids = {d: add(conn, club, -10000, d) for d in
           ["Charter bus to an away match", "Referee society fees", "USA Rugby player registration", "Set-piece coaching delivered",
            "Team hoodies and tees", "Weighted rugby balls and rucking pads", "Something unrelated"]}
    counts = label_by_keywords(conn, club)
    want = {"Charter bus to an away match": "Travel", "Referee society fees": "Referee Fees", "USA Rugby player registration": "Registration Fees",
            "Set-piece coaching delivered": "Coaching", "Team hoodies and tees": "Uniforms & Kit",
            "Weighted rugby balls and rucking pads": "Equipment", "Something unrelated": "Other"}
    for desc, cat in want.items():
        row = conn.execute("SELECT c.name, l.decided_by FROM labels l JOIN categories c ON c.id=l.category_id WHERE l.txn_id=?", (ids[desc],)).fetchone()
        assert (row["name"], row["decided_by"]) == (cat, "keyword-rule"), desc
    assert sum(counts.values()) == 7
    assert label_by_keywords(conn, club) == {}                      # idempotent: nothing left to label


def test_labeling_never_overrides_a_human_label(conn, club):
    t = add(conn, club, -5000, "Charter bus")
    ledger.label_transaction(conn, club, t, "Facilities", None, "human")
    label_by_keywords(conn, club)
    assert conn.execute("SELECT decided_by FROM labels WHERE txn_id=?", (t,)).fetchone()[0] == "human"


def test_spend_by_season_groups_by_funder_account(conn, club):
    add(conn, club, -100000, "Charter bus", date(2026, 7, 10))
    add(conn, club, -25000, "Charter bus", date(2026, 11, 1))
    add(conn, club, -7000, "Referee fees", date(2026, 7, 11))
    add(conn, club, +50000, "Dues", date(2026, 7, 12))             # income is ignored
    label_by_keywords(conn, club)
    assert spend_by_season(conn, club) == {"2025-2026": {"2990": 100000, "2900": 7000}, "2026-2027": {"2990": 25000}}


def test_spend_is_scoped_to_the_account(conn, club, other_club):
    add(conn, club, -100000, "Charter bus")
    label_by_keywords(conn, club)
    assert spend_by_season(conn, other_club) == {}


def test_apparel_rule_warns_but_does_not_block():
    f = check_line(POLICY, BudgetLine(account="2940", description="Team hoodies and tees", event="Season", amount_cents=100000))
    assert {x.rule_id for x in f if x.severity == "warning"} == {"apparel_not_uniform"} and not [x for x in f if x.severity == "error"]
    ok = check_line(POLICY, BudgetLine(account="2940", description="Match jerseys, reusable", event="Season", amount_cents=100000))
    assert "apparel_not_uniform" not in {x.rule_id for x in ok}

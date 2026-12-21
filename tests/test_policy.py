"""The funding rules are enforced in code. Each test names the published rule it protects."""
import pytest
from pydantic import ValidationError

from budget_app.application import decision_history, import_application_csv
from budget_app.policy import Basis, BudgetLine, account_code, check_budget, check_line, load_policy

P = load_policy()


def line(account="2920", desc="Welcome BBQ", event="Welcome BBQ", cents=24000, basis=None, open_to_all=True):
    return BudgetLine(account=account, description=desc, event=event, amount_cents=cents, basis=basis, open_to_all=open_to_all)


def ids(findings, sev=None):
    return {f.rule_id for f in findings if sev is None or f.severity == sev}


def test_pack_loads_and_every_rule_names_a_real_account():
    assert len(P.accounts) == 12 and P.grant.min_request_cents == 750000
    for r in P.rules:
        assert all(a == "*" or a in P.accounts for a in r.accounts), r.id
    assert P.verified is False            # honesty flag: transcribed by hand, not confirmed with the funder


def test_full_grantEd_account_strings_normalize():
    assert account_code("01-7750-30-2980 (Annual Grants - Registration & Tickets - VSO)") == "2980"
    assert account_code("2920") == "2920"


def test_clean_food_line_passes():
    f = check_line(P, line(cents=30 * 1200, basis=Basis(unit="meal", units=30, unit_cents=1200)))
    assert not ids(f, "error") and not ids(f, "warning")


@pytest.mark.parametrize("unit,price,rule", [("meal", 2500, "meal_cap"), ("snack", 900, "snack_cap"),
                                            ("mile", 80, "mileage_cap")])
def test_per_unit_caps(unit, price, rule):
    acct = "2990" if unit == "mile" else "2920"
    f = check_line(P, line(account=acct, desc="x", event="e", cents=10 * price, basis=Basis(unit=unit, units=10, unit_cents=price)))
    assert rule in ids(f, "error")


def test_price_exactly_at_the_cap_is_allowed():
    f = check_line(P, line(cents=10 * 2000, basis=Basis(unit="meal", units=10, unit_cents=2000)))
    assert "meal_cap" not in ids(f)


def test_member_only_event_food_is_an_error_and_unknown_is_a_document_request():
    assert "open_events" in ids(check_line(P, line(open_to_all=False)), "error")
    unknown = check_line(P, line(open_to_all=None))
    assert "open_events" in ids(unknown, "document") and "open_events" not in ids(unknown, "error")


def test_arithmetic_must_add_up():
    f = check_line(P, line(cents=30000, basis=Basis(unit="meal", units=30, unit_cents=1200)))   # 30*1200 = 36000
    assert "arithmetic" in ids(f, "error")


@pytest.mark.parametrize("text,rule", [("Team swag bags for members", "no_swag"), ("beer for the social", "alcohol_undergrad")])
def test_forbidden_items(text, rule):
    assert rule in ids(check_line(P, line(desc=text)), "error")


def test_text_rules_use_word_boundaries():
    assert "no_swag" not in ids(check_line(P, line(desc="swagger-free event food")))   # not the word 'swag'


def test_coaching_is_a_warning_not_an_error():
    f = check_line(P, line(account="2900", desc="Strength coaching", cents=100000, open_to_all=None))
    assert "athletic_coaching" in ids(f, "warning") and not ids(f, "error")


def test_documents_requested_by_account_and_amount():
    assert "docs_food_quote" in ids(check_line(P, line(cents=60000)), "document")
    assert "docs_food_quote" not in ids(check_line(P, line(cents=40000)))
    assert "docs_travel_quote" in ids(check_line(P, line(account="2990", desc="Bus charter to away game", cents=500000, open_to_all=None)), "document")
    assert "docs_competition" in ids(check_line(P, line(account="2980", desc="League registration", cents=100000, open_to_all=None)), "document")


def test_unknown_account_and_long_description():
    assert ids(check_line(P, line(account="9999")), "error") == {"unknown_account"}
    assert "description_too_long" in ids(check_line(P, line(desc="x" * 241)), "error")


def test_nonpositive_or_huge_amounts_are_rejected_before_any_rule_runs():
    with pytest.raises(ValidationError):
        line(cents=0)
    with pytest.raises(ValidationError):
        Basis(unit="meal", units=0, unit_cents=100)


def test_year_over_year_cap():
    lines = [line(account="2955", desc="Equipment", cents=1_600_000, open_to_all=None)]
    over = check_budget(P, lines, prior_award_cents=1_500_000)           # ceiling = 1,560,000
    assert over.ceiling_cents == 1_560_000 and "yoy_cap" in ids(over.findings, "error") and not over.ok
    justified = check_budget(P, lines, prior_award_cents=1_500_000, increase_justification="funding changes elsewhere")
    assert "yoy_cap_justified" in ids(justified.findings, "warning") and justified.ok
    at_cap = check_budget(P, [line(account="2955", desc="Equipment", cents=1_560_000, open_to_all=None)], prior_award_cents=1_500_000)
    assert "yoy_cap" not in ids(at_cap.findings)


def test_annual_grant_minimum():
    small = check_budget(P, [line(account="2955", desc="Equipment", cents=750_000, open_to_all=None)])
    assert "below_annual_minimum" in ids(small.findings, "error")      # exactly $7,500 is "or less": returned
    big = check_budget(P, [line(account="2955", desc="Equipment", cents=750_001, open_to_all=None)])
    assert "below_annual_minimum" not in ids(big.findings)


# ---- application history ----------------------------------------------------------------------

CSV = """Account,Line Description,Event Name,Requested Amount,Recommended Amount,Approved Amount
01-7750-30-2920 (Event Food),Social food (30 x $9),Campfire,"$270.00",$0.00,$0.00
01-7750-30-2920 (Event Food),Welcome BBQ (30 x $12),Welcome BBQ,$270.00,$270.00,$270.00
01-7750-30-2980 (Registration),Player registration,Registration,"$2,176.00","$2,176.00","$2,176.00"
01-7750-30-2990 (Travel),Bus charter,Away games,"$12,000.00",$0.00,$0.00
,,,,,
01-7750-30-2955 (Equipment),Balls,Season,$abc,$0.00,$0.00
"""


def test_import_and_decision_history(conn, club):
    r = import_application_csv(conn, club, "2026-2027", CSV)
    assert r.added == 4 and len(r.errors) == 1 and "row 7" in r.errors[0]
    again = import_application_csv(conn, club, "2026-2027", CSV)
    assert again.added == 0 and again.duplicates == 4                   # re-import is safe
    h = {x.account_code: x for x in decision_history(conn, club)}
    assert h["2920"].requested_cents == 54000 and h["2920"].approved_cents == 27000 and h["2920"].funded_share == 0.5
    assert h["2920"].lines_unfunded == 1 and h["2920"].lines_fully_funded == 1
    assert h["2990"].funded_share == 0.0 and h["2980"].funded_share == 1.0


def test_history_is_scoped_to_the_account(conn, club, other_club):
    import_application_csv(conn, club, "2026-2027", CSV)
    assert decision_history(conn, other_club) == []


def test_history_is_append_only(conn, club):
    import_application_csv(conn, club, "2026-2027", CSV)
    with pytest.raises(Exception, match="append-only"):
        conn.execute("UPDATE grant_lines SET approved_cents=999999")
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM grant_lines")


def test_import_rejects_a_file_without_the_needed_columns(conn, club):
    with pytest.raises(ValueError, match="missing a column"):
        import_application_csv(conn, club, "2026-2027", "Name,Phone\nA,1\n")


def test_personal_columns_are_never_stored(conn, club):
    text = CSV.replace("Account,", "Phone,Account,", 1).replace("\n01-", "\n555-0100,01-")
    import_application_csv(conn, club, "2026-2027", text)
    stored = " ".join(str(v) for row in conn.execute("SELECT * FROM grant_lines") for v in tuple(row))
    assert "555-0100" not in stored


@pytest.mark.parametrize("text", ["Stored in club's secured storage", "itemized quote to be attached", "Reusable across seasons",
                                  "Open to all Stanford students", "receipts attached", "Quotes will be attached"])
def test_unverifiable_claims_in_descriptions_are_flagged_for_a_human(text):
    f = check_line(P, line(account="2955", desc=f"Critical equipment. {text}", event="Season", cents=100000, open_to_all=None))
    assert "unverified_claim" in ids(f, "document") and not ids(f, "error")


def test_plain_descriptions_are_not_flagged_as_claims():
    f = check_line(P, line(account="2955", desc="Critical equipment: 25 training balls and 5 tackle suits", event="Season", cents=100000, open_to_all=None))
    assert "unverified_claim" not in ids(f)

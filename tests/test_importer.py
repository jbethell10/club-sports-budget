import pytest

from budget_app import ledger
from budget_app.importer import import_csv, to_cents

GS = """Date,Description,Debit,Credit,Reference
09/15/2025,GRANT,,"20,000.00",GS1
10/04/2025,FIELD RENTAL,350.25,,GS2
"""

VENMO = """Datetime,Type,Note,From,To,Amount (total)
2025-09-26T10:00:00,Payment,dues,Member 01,Demo Club,+ $60.00
2025-11-09T19:00:00,Payment,gas,Demo Club,Member 07,- $114.50
"""


@pytest.mark.parametrize("text,cents", [("$1,234.50", 123450), ("0.10", 10), ("20", 2000), ("", 0)])
def test_to_cents_exact(text, cents):
    assert to_cents(text) == cents


def test_to_cents_rejects_garbage():
    with pytest.raises(ValueError):
        to_cents("twelve")


def test_grant_stanford_signs(conn, club):
    r = import_csv(conn, club, GS, "grant_stanford")
    assert (r.added, r.errors) == (2, [])
    assert [t["amount_cents"] for t in ledger.list_transactions(conn, club)] == [2_000_000, -35025]


def test_venmo_signs_and_counterparty(conn, club):
    import_csv(conn, club, VENMO, "venmo")
    rows = ledger.list_transactions(conn, club)
    assert [(r["amount_cents"], r["counterparty"]) for r in rows] == [(6000, "Member 01"), (-11450, "Member 07")]


def test_reimport_adds_nothing(conn, club):
    import_csv(conn, club, GS, "grant_stanford")
    r = import_csv(conn, club, GS, "grant_stanford")
    assert (r.added, r.duplicates) == (0, 2)


def test_identical_rows_in_one_file_both_kept(conn, club):
    text = GS + "10/04/2025,FIELD RENTAL,350.25,,GS3\n"
    r = import_csv(conn, club, text, "grant_stanford")
    assert r.added == 3
    assert import_csv(conn, club, text, "grant_stanford").added == 0


def test_bad_rows_reported_good_rows_kept(conn, club):
    text = ("Date,Description,Debit,Credit,Reference\n"
            "13/45/2025,BAD DATE,10.00,,X\n"
            "10/04/2025,BOTH,10.00,10.00,X\n"
            "10/05/2025,OK,10.00,,X\n")
    r = import_csv(conn, club, text, "grant_stanford")
    assert r.added == 1 and len(r.errors) == 2
    assert r.errors[0].startswith("line 2")


def test_missing_column_is_an_error_not_a_crash(conn, club):
    r = import_csv(conn, club, "Date,Description\n10/05/2025,OK\n", "grant_stanford")
    assert r.added == 0 and len(r.errors) == 1


def test_unknown_format(conn, club):
    with pytest.raises(ValueError):
        import_csv(conn, club, GS, "quickbooks")

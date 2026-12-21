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


# Shape informed by public descriptions of real Venmo exports: extra columns, shuffled order, unsettled rows.
VENMO_REAL_SHAPE = """ID,Datetime,Type,Status,Note,From,To,Amount (total),Amount (fee),Funding Source,Destination
111,2025-09-26T10:00:00,Payment,Complete,dues,Member 01,Demo Club,+ $60.00,,Venmo balance,
112,2025-09-27T10:00:00,Payment,Pending,dues,Member 02,Demo Club,+ $60.00,,Venmo balance,
113,2025-09-28T10:00:00,Payment,Cancelled,dues,Member 03,Demo Club,+ $60.00,,Venmo balance,
114,2025-11-09T19:00:00,Payment,Complete,gas,Demo Club,Member 07,- $114.50,,Venmo balance,
"""


def test_venmo_extra_columns_and_unsettled_rows(conn, club):
    r = import_csv(conn, club, VENMO_REAL_SHAPE, "venmo")
    assert (r.added, r.skipped, r.errors) == (2, 2, [])
    assert [t["amount_cents"] for t in ledger.list_transactions(conn, club)] == [6000, -11450]


def test_venmo_column_order_does_not_matter(conn, club):
    shuffled = "Amount (total),To,From,Note,Type,Datetime\n- $20.00,Member 07,Demo Club,gas,Payment,2025-11-09T19:00:00\n"
    assert import_csv(conn, club, shuffled, "venmo").added == 1


# ---- university transfers report (shape taken from a real export; every value here is invented) ------------

TRANSFERS = """Actions,Returned,Transfer Number,Type,ASSU Number,Organization Name,To Organization,Description,Requested Amount,Last Activity Date,Status,Assignment Group,Assigned To
,No,UT-1,University Transfer,1,Fake RFC,,Charter bus to an away match,"$2,118.00",20-JUL-2025,Open,Approved,System
,No,UT-2,University Transfer,1,Fake RFC,,Waiting on the accountant,$900.00,26-MAR-2025,Open,Accountant,
,Yes,UT-3,University Transfer,1,Fake RFC,,Returned for fixes,$1620.00,18-APR-2025,Open,Accountant,
,No,UT-4,University Transfer,1,Fake RFC,,Zero dollar placeholder,$0.00,05-JUN-2025,Open,Approved,System
,No,UT-5,University Transfer,1,Fake RFC,,Referee fees,$640.00,05-JUN-2025,Open,Approved,
,No,UT-6,University Transfer,1,Fake RFC,,Bad date row,$10.00,31-FEB-2025,Open,Approved,
"""


def test_university_transfers_count_only_approved_unreturned_nonzero(conn, club):
    r = import_csv(conn, club, TRANSFERS, "university_transfers")
    assert r.added == 2 and r.skipped == 3 and len(r.errors) == 1 and "line 7" in r.errors[0]
    rows = [(x["posted_on"], x["amount_cents"], x["description"]) for x in conn.execute("SELECT * FROM transactions ORDER BY id")]
    assert rows[0] == ("2025-07-20", -211800, "UT-1: Charter bus to an away match")      # money out, date parsed, number kept
    assert rows[1][1] == -64000


def test_university_transfers_reimport_is_idempotent(conn, club):
    import_csv(conn, club, TRANSFERS, "university_transfers")
    again = import_csv(conn, club, TRANSFERS, "university_transfers")
    assert again.added == 0 and again.duplicates == 2

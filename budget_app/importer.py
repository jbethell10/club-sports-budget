"""CSV import. Two fake-but-realistic formats; real exports will differ and need their own parser.

Every row is validated with pydantic. A bad row is reported with its line number and skipped;
it never stops the good rows and is never silently guessed at.

grant_stanford:  Date,Description,Debit,Credit,Reference      (dates MM/DD/YYYY)
venmo:           Datetime,Type,Note,From,To,Amount (total)    (amount like '- $20.00' / '+ $50.00'); extra columns
                 such as ID, Status, Amount (fee) are tolerated and read by header name, not position
university_transfers: the university's "transfers report" (seen on a real export): Transfer Number, Description,
                 Requested Amount, Last Activity Date (DD-MON-YYYY), Assignment Group, Returned. Each row is money
                 leaving the club's university account. Only transfers that are Approved, not Returned and non-zero
                 count; pending, returned and $0.00 rows are skipped, not guessed at.
"""
import csv
import io
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ValidationError

from .ledger import NewTransaction, add_transaction


class ImportResult(BaseModel):
    added: int = 0
    duplicates: int = 0
    skipped: int = 0          # rows that are not settled money (e.g. Venmo Status other than Complete)
    errors: list[str] = []


def to_cents(text: str) -> int:
    """'$1,234.50' -> 123450. Decimal, never float, so cents never drift."""
    cleaned = re.sub(r"[,$\s]", "", text)
    if not cleaned:
        return 0
    try:
        return int((Decimal(cleaned) * 100).to_integral_exact())
    except InvalidOperation:
        raise ValueError(f"not a money amount: {text!r}")


def _grant_stanford(row: dict) -> NewTransaction:
    debit, credit = to_cents(row["Debit"]), to_cents(row["Credit"])
    if (debit == 0) == (credit == 0):
        raise ValueError("exactly one of Debit/Credit must be filled")
    return NewTransaction(
        posted_on=datetime.strptime(row["Date"].strip(), "%m/%d/%Y").date(),
        amount_cents=credit - debit,
        description=row["Description"].strip(),
        counterparty="",
        source="grant_stanford")


def _venmo(row: dict):
    # Real Venmo exports carry extra columns (ID, Status, Amount (fee), Funding Source, Destination) and
    # the column order is not fixed, so we read by header name. Only settled payments belong in a ledger.
    status = (row.get("Status") or "Complete").strip()
    if status.lower() != "complete":
        return None
    raw = row["Amount (total)"].strip()
    sign = -1 if raw.startswith("-") else 1
    cents = to_cents(raw.lstrip("+-"))
    other = row["To"] if sign < 0 else row["From"]
    return NewTransaction(
        posted_on=datetime.fromisoformat(row["Datetime"].strip()).date(),
        amount_cents=sign * cents,
        description=row["Note"].strip(),
        counterparty=other.strip(),
        source="venmo")


def _university_transfer(row: dict):
    if (row.get("Assignment Group") or "").strip().lower() != "approved" or (row.get("Returned") or "").strip().lower() == "yes":
        return None
    cents = to_cents(row["Requested Amount"])
    if cents == 0:
        return None
    return NewTransaction(
        posted_on=datetime.strptime(row["Last Activity Date"].strip().title(), "%d-%b-%Y").date(),
        amount_cents=-cents,
        description=f'{row["Transfer Number"].strip()}: {row["Description"].strip()}',
        counterparty="",
        source="university_transfer")


PARSERS = {"grant_stanford": _grant_stanford, "venmo": _venmo, "university_transfers": _university_transfer}


def import_csv(conn, account_id: int, text: str, fmt: str) -> ImportResult:
    if fmt not in PARSERS:
        raise ValueError(f"unknown format {fmt!r}; choose from {sorted(PARSERS)}")
    result = ImportResult()
    seen: Counter = Counter()
    for line_no, row in enumerate(csv.DictReader(io.StringIO(text)), start=2):
        try:
            txn = PARSERS[fmt](row)
        except (ValueError, KeyError, ValidationError) as e:
            result.errors.append(f"line {line_no}: {e}")
            continue
        if txn is None:
            result.skipped += 1
            continue
        key = (txn.posted_on, txn.amount_cents, txn.description, txn.counterparty)
        occurrence = seen[key]
        seen[key] += 1
        if add_transaction(conn, account_id, txn, occurrence) is None:
            result.duplicates += 1
        else:
            result.added += 1
    return result

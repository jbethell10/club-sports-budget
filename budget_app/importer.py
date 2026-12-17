"""CSV import. Two fake-but-realistic formats; real exports will differ and need their own parser.

Every row is validated with pydantic. A bad row is reported with its line number and skipped;
it never stops the good rows and is never silently guessed at.

grant_stanford:  Date,Description,Debit,Credit,Reference      (dates MM/DD/YYYY)
venmo:           Datetime,Type,Note,From,To,Amount (total)    (amount like '- $20.00' / '+ $50.00')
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


def _venmo(row: dict) -> NewTransaction:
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


PARSERS = {"grant_stanford": _grant_stanford, "venmo": _venmo}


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
        key = (txn.posted_on, txn.amount_cents, txn.description, txn.counterparty)
        occurrence = seen[key]
        seen[key] += 1
        if add_transaction(conn, account_id, txn, occurrence) is None:
            result.duplicates += 1
        else:
            result.added += 1
    return result

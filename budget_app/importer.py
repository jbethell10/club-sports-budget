"""CSV import. Three known formats, plus any other CSV once a person says which column is which.

Every row is validated with pydantic. A bad row is reported with its line number and skipped;
it never stops the good rows and is never silently guessed at.

grant_stanford:  Date,Description,Debit,Credit,Reference      (dates MM/DD/YYYY)
venmo:           Datetime,Type,Note,From,To,Amount (total)    (amount like '- $20.00' / '+ $50.00'); extra columns
                 such as ID, Status, Amount (fee) are tolerated and read by header name, not position
university_transfers: the university's "transfers report" (seen on a real export): Transfer Number, Description,
                 Requested Amount, Last Activity Date (DD-MON-YYYY), Assignment Group, Returned. Each row is money
                 leaving the club's university account. Only transfers that are Approved, not Returned and non-zero
                 count; pending, returned and $0.00 rows are skipped, not guessed at.
custom:          any other export (a bank, a card, a spreadsheet). The person picks the columns; see `Columns`.

Exports often start with a title or an account summary, so the header is the first row that holds a format's column names.
"""
import csv
import io
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from pydantic import BaseModel, ValidationError

from .ledger import NewTransaction, add_transaction


class ImportResult(BaseModel):
    added: int = 0
    duplicates: int = 0
    skipped: int = 0          # rows that are not settled money (e.g. Venmo Status other than Complete)
    errors: list[str] = []
    labeled: int = 0          # rows the keyword rules could sort (set by the API, which does that after an import)


def to_cents(text: str) -> int:
    """'$1,234.50' -> 123450. Decimal, never float, so cents never drift."""
    cleaned = re.sub(r"[,$\s]", "", text)
    if cleaned.startswith("(") and cleaned.endswith(")"):       # accountants write -5.00 as (5.00)
        cleaned = "-" + cleaned[1:-1]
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
    if (row.get("Type") or "").strip().lower() in ("standard transfer", "instant transfer"):
        return None                               # the club moving its own balance to its bank: not income, not spending
    raw = row["Amount (total)"].strip()
    sign = -1 if raw.startswith("-") else 1
    cents = to_cents(raw.lstrip("+-"))
    other = row["To"] if sign < 0 else row["From"]
    return NewTransaction(
        posted_on=datetime.fromisoformat(row["Datetime"].strip()).date(),
        amount_cents=sign * cents,
        description=(row["Note"] or "").strip() or "(no note)",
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
HEADERS = {"grant_stanford": {"Date", "Description", "Debit", "Credit"}, "venmo": {"Datetime", "Note", "From", "To", "Amount (total)"},
           "university_transfers": {"Transfer Number", "Description", "Requested Amount", "Last Activity Date", "Assignment Group"}}
DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d-%b-%Y", "%d-%b-%y", "%b %d, %Y", "%B %d, %Y")


class Columns(BaseModel):
    """Which column is which in a file we have no parser for. Give either one signed amount column, or money out and/or money in."""
    date: str
    description: str
    amount: Optional[str] = None
    amount_means_spending: bool = False      # the amount column has no minus signs: every row is money out
    money_out: Optional[str] = None
    money_in: Optional[str] = None


def to_date(text: str) -> date:
    s = re.sub(r"[T ]\d{1,2}:\d{2}.*$", "", text.strip())
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s.title() if "%b" in f else s, f).date()
        except ValueError:
            continue
    raise ValueError(f"not a date this app can read: {text!r}")


def _custom(c: Columns):
    if bool(c.amount) == bool(c.money_out or c.money_in):
        raise ValueError("choose one amount column, or a money-out and money-in column, not both")

    def parse(row: dict):
        if not (row[c.date] or "").strip():
            return None                              # subtotal and blank rows have no date
        if c.amount:
            cents = to_cents(row[c.amount])
            cents = -cents if c.amount_means_spending else cents         # so a refund, written as (5.00), is money back
        else:
            cents = (abs(to_cents(row[c.money_in])) if c.money_in else 0) - (abs(to_cents(row[c.money_out])) if c.money_out else 0)
        if cents == 0:
            return None
        return NewTransaction(posted_on=to_date(row[c.date]), amount_cents=cents, description=row[c.description].strip(), source="custom")
    return parse


def read_rows(text: str, needed: Optional[set[str]] = None) -> tuple[list[str], list[tuple[int, dict]]]:
    """(column names, [(line number, row)]). Without `needed`, the header is the first row with at least three filled cells."""
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    rows = [(reader.line_num, [c.strip() for c in r]) for r in reader]
    fits = (lambda r: needed <= set(r)) if needed else (lambda r: sum(map(bool, r)) >= 3)
    at = next((i for i, (_, r) in enumerate(rows[:40]) if fits(r)), None)
    if at is None:
        return [], []
    header = rows[at][1]
    return header, [(n, dict(zip(header, r + [""] * (len(header) - len(r))))) for n, r in rows[at + 1:] if any(r)]


def inspect(text: str) -> dict:
    """What a chosen file looks like: a format we know, or its columns and first rows so a person can say which is which."""
    for fmt, needed in HEADERS.items():
        header, rows = read_rows(text, needed)
        if header:
            return {"format": fmt, "columns": header, "rows": len(rows), "sample": []}
    header, rows = read_rows(text)
    if not header:
        raise ValueError("no table found in that file; it needs a row of column names and must be saved as CSV")
    return {"format": None, "columns": [h for h in header if h], "rows": len(rows), "sample": [r for _, r in rows[:3]]}


def import_csv(conn, account_id: int, text: str, fmt: str, columns: Optional[Columns] = None) -> ImportResult:
    if fmt == "custom" and columns:
        parse, needed = _custom(columns), {c for c in (columns.date, columns.description, columns.amount, columns.money_out, columns.money_in) if c}
    elif fmt in PARSERS:
        parse, needed = PARSERS[fmt], HEADERS[fmt]
    else:
        raise ValueError(f"unknown format {fmt!r}; choose from {sorted(PARSERS)}, or custom with columns")
    header, rows = read_rows(text, needed)
    result = ImportResult()
    if not header:
        result.errors.append(f"no row with the columns {', '.join(sorted(needed))}")
    seen: Counter = Counter()
    for line_no, row in rows:
        if fmt == "venmo" and not row["Datetime"]:
            continue                                 # opening balance, closing balance and disclaimer rows
        try:
            txn = parse(row)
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

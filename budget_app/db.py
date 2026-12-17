"""SQLite schema. The ledger is append-only: triggers reject UPDATE and DELETE on it.

Money is stored as integer cents. Income is positive, expenses are negative.
"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

-- Role decides what a person may do. The account always comes from the user row, never from the request.
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name       TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('president', 'financial_officer', 'advisor', 'member')),
    token_hash TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS categories (
    id         INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
    UNIQUE (account_id, name)
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name       TEXT NOT NULL,
    UNIQUE (account_id, name)
);

-- One planned amount per (account, semester, category).
CREATE TABLE IF NOT EXISTS budgets (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES accounts(id),
    semester     TEXT NOT NULL,
    category_id  INTEGER NOT NULL REFERENCES categories(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    UNIQUE (account_id, semester, category_id)
);

-- The ledger. Never updated, never deleted. A mistake is fixed by a reversing row.
CREATE TABLE IF NOT EXISTS transactions (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES accounts(id),
    posted_on    TEXT NOT NULL,              -- ISO date
    amount_cents INTEGER NOT NULL,           -- income > 0, expense < 0
    description  TEXT NOT NULL,
    counterparty TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL,              -- grant_stanford | venmo | manual | reversal
    dedupe_hash  TEXT NOT NULL,
    reverses_id  INTEGER REFERENCES transactions(id),
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (account_id, dedupe_hash)
);
CREATE INDEX IF NOT EXISTS idx_txn_account_date ON transactions (account_id, posted_on);

CREATE TRIGGER IF NOT EXISTS txn_no_update BEFORE UPDATE ON transactions
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS txn_no_delete BEFORE DELETE ON transactions
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

-- Which category/event a transaction belongs to. Append-only too: the newest row wins,
-- and older rows stay as the history of who decided what.
CREATE TABLE IF NOT EXISTS labels (
    id          INTEGER PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    txn_id      INTEGER NOT NULL REFERENCES transactions(id),
    category_id INTEGER REFERENCES categories(id),
    event_id    INTEGER REFERENCES events(id),
    decided_by  TEXT NOT NULL,               -- 'import', 'human:<name>', later 'agent+approved'
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_label_txn ON labels (txn_id, id);

CREATE TRIGGER IF NOT EXISTS label_no_update BEFORE UPDATE ON labels
BEGIN SELECT RAISE(ABORT, 'labels are append-only'); END;
CREATE TRIGGER IF NOT EXISTS label_no_delete BEFORE DELETE ON labels
BEGIN SELECT RAISE(ABORT, 'labels are append-only'); END;
"""


def connect(path: str = "budget.db") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn

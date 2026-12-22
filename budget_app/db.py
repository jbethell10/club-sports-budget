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

-- Which funder's rules a club uses, and the funder's own document if someone uploaded it (kept here, never in the repo).
CREATE TABLE IF NOT EXISTS club_settings (
    account_id      INTEGER PRIMARY KEY REFERENCES accounts(id),
    policy_id       TEXT NOT NULL,
    guidelines_name TEXT NOT NULL DEFAULT '',
    guidelines_text TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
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

-- One row per agent run: what model, what it cost, how it ended.
CREATE TABLE IF NOT EXISTS agent_runs (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES accounts(id),
    model         TEXT NOT NULL,
    label         TEXT NOT NULL DEFAULT '',
    started_at    TEXT NOT NULL DEFAULT (datetime('now')),
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    turns         INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'running'
);

-- The trace: every tool call the agent made and what code answered. Append-only.
CREATE TABLE IF NOT EXISTS agent_steps (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER NOT NULL REFERENCES agent_runs(id),
    seq         INTEGER NOT NULL,
    tool        TEXT NOT NULL,
    input_json  TEXT NOT NULL,
    result_json TEXT NOT NULL,
    is_error    INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS step_no_update BEFORE UPDATE ON agent_steps
BEGIN SELECT RAISE(ABORT, 'trace is append-only'); END;
CREATE TRIGGER IF NOT EXISTS step_no_delete BEFORE DELETE ON agent_steps
BEGIN SELECT RAISE(ABORT, 'trace is append-only'); END;

-- What the agent suggests. Nothing here changes money data until three people approve.
CREATE TABLE IF NOT EXISTS proposals (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES accounts(id),
    kind          TEXT NOT NULL CHECK (kind IN ('categorize', 'flag')),
    txn_id        INTEGER NOT NULL REFERENCES transactions(id),
    category_id   INTEGER REFERENCES categories(id),
    flag_type     TEXT CHECK (flag_type IN ('possible_duplicate', 'unusually_large', 'needs_review')),
    rationale     TEXT NOT NULL,             -- the agent's words: shown, never trusted
    evidence_json TEXT NOT NULL DEFAULT '[]',-- transaction ids that code verified exist
    status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'applied', 'rejected')),
    run_id        INTEGER REFERENCES agent_runs(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_prop_account ON proposals (account_id, status);

-- Sign-offs, in order: president (step 1), financial officer (2), advisor (3). Append-only.
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id),
    step        INTEGER NOT NULL CHECK (step BETWEEN 1 AND 3),
    role        TEXT NOT NULL,
    user_name   TEXT NOT NULL,
    decision    TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (proposal_id, step)
);
CREATE TRIGGER IF NOT EXISTS appr_no_update BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
CREATE TRIGGER IF NOT EXISTS appr_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;

-- Lines from a past funding application and what the funder decided. Real history is the best signal of what
-- a funder will actually pay for. Append-only. Amounts in cents; recommended/approved are NULL until decided.
CREATE TABLE IF NOT EXISTS grant_lines (
    id                INTEGER PRIMARY KEY,
    account_id        INTEGER NOT NULL REFERENCES accounts(id),
    cycle             TEXT NOT NULL,             -- e.g. '2026-2027'
    account_code      TEXT NOT NULL,             -- the funder's account, e.g. '2920'
    description       TEXT NOT NULL,
    event             TEXT NOT NULL DEFAULT '',
    requested_cents   INTEGER NOT NULL,
    recommended_cents INTEGER,
    approved_cents    INTEGER,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (account_id, cycle, account_code, description, event, requested_cents)
);
CREATE TRIGGER IF NOT EXISTS gl_no_update BEFORE UPDATE ON grant_lines
BEGIN SELECT RAISE(ABORT, 'grant history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS gl_no_delete BEFORE DELETE ON grant_lines
BEGIN SELECT RAISE(ABORT, 'grant history is append-only'); END;

-- A draft funding request. Never applied to the budgets table automatically: humans review it.
CREATE TABLE IF NOT EXISTS budget_drafts (
    id                INTEGER PRIMARY KEY,
    account_id        INTEGER NOT NULL REFERENCES accounts(id),
    cycle             TEXT NOT NULL,
    policy_id         TEXT NOT NULL,
    prior_award_cents INTEGER,
    ceiling_cents     INTEGER,
    justification     TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'building',
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Lines are versioned, never edited: a revision or a drop is a new row that points at the row it replaces.
CREATE TABLE IF NOT EXISTS draft_lines (
    id            INTEGER PRIMARY KEY,
    draft_id      INTEGER NOT NULL REFERENCES budget_drafts(id),
    account_code  TEXT NOT NULL,
    description   TEXT NOT NULL,
    event         TEXT NOT NULL DEFAULT '',
    amount_cents  INTEGER NOT NULL,
    basis_json    TEXT,
    open_to_all   INTEGER,
    evidence_json TEXT NOT NULL DEFAULT '{"txns": [], "grant_lines": []}',
    rationale     TEXT NOT NULL DEFAULT '',     -- the Accountant's words: shown, never trusted
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'dropped')),
    replaces_id   INTEGER REFERENCES draft_lines(id),
    run_id        INTEGER REFERENCES agent_runs(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Everything said about a line: code findings, the Policy agent's assessment, the Skeptic's objections.
-- verified = 1 means code recomputed the claim from ledger or application rows.
CREATE TABLE IF NOT EXISTS line_notes (
    id            INTEGER PRIMARY KEY,
    draft_id      INTEGER NOT NULL REFERENCES budget_drafts(id),
    line_id       INTEGER NOT NULL REFERENCES draft_lines(id),
    author        TEXT NOT NULL CHECK (author IN ('code', 'accountant', 'policy', 'skeptic')),
    kind          TEXT NOT NULL CHECK (kind IN ('finding', 'assessment', 'objection', 'no_objection', 'revision', 'history_check')),
    severity      TEXT CHECK (severity IN ('error', 'warning', 'document')),
    rule_id       TEXT NOT NULL DEFAULT '',
    verified      INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    data_json     TEXT NOT NULL DEFAULT '{}',
    text          TEXT NOT NULL,
    run_id        INTEGER REFERENCES agent_runs(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_notes_line ON line_notes (line_id);
-- The rule behind a line: which piece of the funder's text, and the exact words. Code checks the quote before it is stored.
-- kind 'no_rule' records that a search found nothing that covers the line, so a human knows to ask the funder.
CREATE TABLE IF NOT EXISTS rule_citations (
    id         INTEGER PRIMARY KEY,
    draft_id   INTEGER NOT NULL REFERENCES budget_drafts(id),
    line_id    INTEGER NOT NULL REFERENCES draft_lines(id),
    kind       TEXT NOT NULL CHECK (kind IN ('citation', 'no_rule')),
    chunk_id   TEXT,                          -- e.g. rule:meal_cap, hb:3.1, past:12
    source     TEXT NOT NULL DEFAULT '',
    quote      TEXT NOT NULL DEFAULT '',      -- verbatim, checked by code
    why        TEXT NOT NULL,                 -- the Researcher's words: shown, never trusted
    run_id     INTEGER REFERENCES agent_runs(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (line_id, chunk_id)
);
-- A person looked at a line whose rule the agents could not find, and takes responsibility for it.
CREATE TABLE IF NOT EXISTS line_confirmations (
    line_id    INTEGER PRIMARY KEY REFERENCES draft_lines(id),
    person     TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Lines a person changed, added or dropped, as opposed to an agent. Lines without a row here are the agents' work.
CREATE TABLE IF NOT EXISTS line_edits (
    line_id    INTEGER PRIMARY KEY REFERENCES draft_lines(id),
    person     TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('added', 'changed', 'dropped')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- The human decision on a finished draft. Approving marks it approved; nothing is submitted or paid.
CREATE TABLE IF NOT EXISTS draft_reviews (
    id         INTEGER PRIMARY KEY,
    draft_id   INTEGER NOT NULL UNIQUE REFERENCES budget_drafts(id),
    decision   TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    reviewer   TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TRIGGER IF NOT EXISTS rc_no_update BEFORE UPDATE ON rule_citations
BEGIN SELECT RAISE(ABORT, 'citations are append-only'); END;
CREATE TRIGGER IF NOT EXISTS rc_no_delete BEFORE DELETE ON rule_citations
BEGIN SELECT RAISE(ABORT, 'citations are append-only'); END;
CREATE TRIGGER IF NOT EXISTS dr_no_update BEFORE UPDATE ON draft_reviews
BEGIN SELECT RAISE(ABORT, 'reviews are append-only'); END;
CREATE TRIGGER IF NOT EXISTS dr_no_delete BEFORE DELETE ON draft_reviews
BEGIN SELECT RAISE(ABORT, 'reviews are append-only'); END;
CREATE TRIGGER IF NOT EXISTS dl_no_update BEFORE UPDATE ON draft_lines
BEGIN SELECT RAISE(ABORT, 'draft lines are append-only'); END;
CREATE TRIGGER IF NOT EXISTS dl_no_delete BEFORE DELETE ON draft_lines
BEGIN SELECT RAISE(ABORT, 'draft lines are append-only'); END;
CREATE TRIGGER IF NOT EXISTS ln_no_update BEFORE UPDATE ON line_notes
BEGIN SELECT RAISE(ABORT, 'notes are append-only'); END;
CREATE TRIGGER IF NOT EXISTS ln_no_delete BEFORE DELETE ON line_notes
BEGIN SELECT RAISE(ABORT, 'notes are append-only'); END;
"""


def connect(path: str = "budget.db") -> sqlite3.Connection:
    # FastAPI may open the connection on one worker thread and use it on another. Each request gets its
    # own connection and never shares it concurrently, so allowing cross-thread use is safe.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn

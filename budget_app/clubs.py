"""Setting up a club, and the choices that make the app theirs: whose rules apply, the funder's document, and who may sign in.

Each club runs its own copy with its own database. The first person to open a fresh copy names the club and becomes its first
officer; after that, setup is closed and people are added from the Club settings tab.
"""
import os
import threading
from typing import Optional

from pydantic import BaseModel

from .auth import create_user
from .ledger import NotFound
from .policy import Policy, load_policy, load_policy_id
from .seed import create_club

_lock = threading.Lock()


class SetupClosed(Exception):
    pass


class ClubSettings(BaseModel):
    policy_id: str
    guidelines_name: str = ""
    guidelines_text: str = ""


def needs_setup(conn) -> bool:
    return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None


def first_setup(conn, club: str, person: str, role: str, policy_id: str) -> str:
    """Create the club and its first officer. Returns their sign-in code, which is not stored and can't be shown again."""
    load_policy_id(policy_id)                       # an unknown pack fails before anything is written
    with _lock:
        if not needs_setup(conn):
            raise SetupClosed("this copy is already set up; ask an officer to add you under Club settings")
        account = create_club(conn, club.strip(), events=[])
        save_policy(conn, account, policy_id)
        return create_user(conn, account, person.strip(), role)


def settings(conn, account_id: int) -> ClubSettings:
    r = conn.execute("SELECT policy_id, guidelines_name, guidelines_text FROM club_settings WHERE account_id=?", (account_id,)).fetchone()
    if r:
        return ClubSettings(**dict(r))
    return ClubSettings(policy_id=load_policy(os.environ.get("BUDGET_POLICY", "example_funder")).id)     # demo and test clubs


def policy_for(conn, account_id: int) -> Policy:
    return load_policy_id(settings(conn, account_id).policy_id)


def _save(conn, account_id: int, s: ClubSettings) -> None:
    conn.execute("INSERT INTO club_settings (account_id, policy_id, guidelines_name, guidelines_text) VALUES (?,?,?,?) ON CONFLICT (account_id) DO UPDATE "
                 "SET policy_id=excluded.policy_id, guidelines_name=excluded.guidelines_name, guidelines_text=excluded.guidelines_text, "
                 "updated_at=datetime('now')", (account_id, s.policy_id, s.guidelines_name, s.guidelines_text))
    conn.commit()


def save_policy(conn, account_id: int, policy_id: str) -> None:
    """Changing funder also clears the document: it belonged to the old one."""
    load_policy_id(policy_id)
    old = settings(conn, account_id)
    _save(conn, account_id, old if old.policy_id == policy_id else ClubSettings(policy_id=policy_id))


def save_guidelines(conn, account_id: int, name: str, text: str) -> None:
    _save(conn, account_id, ClubSettings(policy_id=settings(conn, account_id).policy_id, guidelines_name=name[:200], guidelines_text=text))


# ---- people ------------------------------------------------------------------------------------------

def people(conn, account_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name, role FROM users WHERE account_id=? ORDER BY id", (account_id,))]


def remove_person(conn, account_id: int, user_id: int, by_user_id: int) -> None:
    """Their name stays on what they already approved or changed. Nobody can remove themselves, so an officer always remains."""
    if user_id == by_user_id:
        raise ValueError("you can't remove yourself; ask another officer to do it")
    if not conn.execute("DELETE FROM users WHERE id=? AND account_id=?", (user_id, account_id)).rowcount:
        raise NotFound(f"person {user_id}")
    conn.commit()


def new_code(conn, name: Optional[str] = None) -> list[tuple[str, str, str]]:
    """For someone who lost their code. Run from the terminal of the computer that holds the database: (person, club, new code)."""
    from .auth import _hash
    import secrets
    out = []
    for r in conn.execute("SELECT u.id, u.name, a.name AS club FROM users u JOIN accounts a ON a.id=u.account_id").fetchall():
        if name is None or r["name"].lower() == name.strip().lower():
            code = secrets.token_urlsafe(24)
            conn.execute("UPDATE users SET token_hash=? WHERE id=?", (_hash(code), r["id"]))
            out.append((r["name"], r["club"], code))
    conn.commit()
    return out

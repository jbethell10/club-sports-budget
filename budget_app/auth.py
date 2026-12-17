"""Dev-grade token auth. Tokens are random, stored only as SHA-256 hashes, and shown once.
This is NOT production auth (no expiry, no rotation, no SSO); the README says so.
"""
import hashlib
import secrets
from typing import Optional

from pydantic import BaseModel

# Who may change money data directly. The advisor reviews; members only look.
WRITE_ROLES = {"president", "financial_officer"}


class User(BaseModel):
    id: int
    account_id: int
    name: str
    role: str

    @property
    def can_write(self) -> bool:
        return self.role in WRITE_ROLES


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_user(conn, account_id: int, name: str, role: str) -> str:
    """Returns the plaintext token. This is the only time it exists."""
    token = secrets.token_urlsafe(24)
    conn.execute("INSERT INTO users (account_id, name, role, token_hash) VALUES (?,?,?,?)",
                 (account_id, name, role, _hash(token)))
    conn.commit()
    return token


def user_for_token(conn, token: str) -> Optional[User]:
    row = conn.execute("SELECT id, account_id, name, role FROM users WHERE token_hash=?",
                       (_hash(token),)).fetchone()
    return User(**dict(row)) if row else None

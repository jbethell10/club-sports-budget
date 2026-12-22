"""Keeps members' names out of what the AI models see.

Venmo rows name real people. The officer's own page shows them, but an agent gets "Person 12" instead: enough to notice that
the same person paid twice, not enough to know who it is. The number is the id of that person's first row, so it never changes.

What this can NOT catch: a name typed into a bank or university description, unless it follows "payment to" (see spend.scrub_names)
or belongs to someone who also appears on Venmo.
"""
import re

from .spend import scrub_names

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)(?:\+?\d[\s().-]?){9,}\d")
_WORD = re.compile(r"[^\W\d_][\w'’-]{2,}")


def _any_of(words) -> re.Pattern | None:
    words = sorted((w for w in words if w), key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\b", re.I) if words else None


class Masker:
    def __init__(self, conn, account_id: int):
        rows = conn.execute("SELECT counterparty, MIN(id) AS first FROM transactions WHERE account_id=? AND source='venmo' AND counterparty<>'' "
                            "GROUP BY counterparty", (account_id,)).fetchall()
        self.alias = {r["counterparty"]: f"Person {r['first']}" for r in rows}
        self._full = _any_of(self.alias)
        self._parts = _any_of({w for name in self.alias for w in _WORD.findall(name)})

    def text(self, s: str, venmo: bool = False) -> str:
        """First names are only removed from Venmo notes: elsewhere a member called Grant would blank out every grant."""
        s = _PHONE.sub("[contact]", _EMAIL.sub("[contact]", scrub_names(s)[0]))
        for pattern in (self._full, self._parts if venmo else None):
            s = pattern.sub("[name]", s) if pattern else s
        return s

    def row(self, r: dict) -> dict:
        """A copy of a transaction that is safe to send. Expects a 'source' key and removes it: agents don't need it."""
        r = dict(r)
        venmo = r.pop("source") == "venmo"
        r["description"] = self.text(r["description"], venmo)
        r["counterparty"] = self.alias.get(r["counterparty"], self.text(r["counterparty"])) if venmo else self.text(r["counterparty"])
        return r

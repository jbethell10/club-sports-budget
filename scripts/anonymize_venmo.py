"""Anonymize a Venmo export before it goes anywhere near the agents or the API.

  .venv/bin/python scripts/anonymize_venmo.py private/venmo_raw.csv private/venmo_anon.csv --club-name "Your Club Venmo Name"

What it does, all locally:
  - skips any preamble rows above the real header (real exports start with account-statement lines)
  - keeps only the columns the importer reads: Datetime, Type, Status, Note, From, To, Amount (total)
  - replaces every person in From/To with a stable pseudonym ("Person 01"), the same person always the same id
  - scrubs those people's names, plus emails and phone numbers, out of the free-text Note
  - writes a mapping file (real name -> pseudonym) next to the output so YOU can read results back

It refuses to overwrite a file and refuses to write anywhere git does not ignore, so the mapping (which holds real
names) cannot be committed by accident. It cannot catch a name it has never seen in From/To: skim the Note column, and
pass --extra-word for anything it missed.
"""
import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

KEEP = ["Datetime", "Type", "Status", "Note", "From", "To", "Amount (total)"]
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"(?<!\d)(?:\+?\d[\s().-]?){7,}\d")


def anonymize(text: str, club_names: list[str], extra_words: list[str] = ()) -> tuple[str, dict]:
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if "Datetime" in ln and "Amount (total)" in ln), None)
    if start is None:
        raise ValueError("no header row containing 'Datetime' and 'Amount (total)' found")
    rows = list(csv.DictReader(io.StringIO("\n".join(lines[start:]))))
    club = {c.strip().lower() for c in club_names if c.strip()}
    mapping: dict[str, str] = {}

    def pseudo(name: str) -> str:
        name = name.strip()
        if not name:
            return ""
        if name.lower() in club:
            return "Club"
        return mapping.setdefault(name, f"Person {len(mapping) + 1:02d}")

    for r in rows:                                   # first pass: learn every name before scrubbing any note
        pseudo(r.get("From", "")); pseudo(r.get("To", ""))
    tokens = {t for n in mapping for t in re.findall(r"[A-Za-z][A-Za-z'’-]{2,}", n)} | {w.strip() for w in extra_words if w.strip()}
    name_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)) + r")\b", re.I) if tokens else None

    def scrub(note: str) -> str:
        note = PHONE.sub("[contact]", EMAIL.sub("[contact]", note))
        return name_re.sub("[name]", note) if name_re else note

    out = io.StringIO()
    cols = [c for c in KEEP if rows and c in rows[0]]
    w = csv.DictWriter(out, fieldnames=cols, lineterminator="\n")
    w.writeheader()
    for r in rows:
        clean = {c: (r.get(c) or "") for c in cols}
        clean["From"], clean["To"] = pseudo(clean.get("From", "")), pseudo(clean.get("To", ""))
        clean["Note"] = scrub(clean.get("Note", ""))
        if clean.get("Datetime", "").strip():
            w.writerow(clean)
    return out.getvalue(), mapping


def _git_ignored(path: Path) -> bool:
    try:
        return subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=path.parent, capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--club-name", action="append", default=[], help="the club's own Venmo display name (repeatable)")
    ap.add_argument("--extra-word", action="append", default=[], help="another word to scrub from notes (repeatable)")
    a = ap.parse_args()
    dst, mp = Path(a.dst), Path(a.dst + ".map.json")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for p in (dst, mp):
        if p.exists():
            sys.exit(f"{p} exists; refusing to overwrite")
        if not _git_ignored(p):
            sys.exit(f"{p} is not git-ignored; write it under private/ so real names cannot be committed")
    text, mapping = anonymize(Path(a.src).read_text(), a.club_name, a.extra_word)
    dst.write_text(text)
    mp.write_text(json.dumps(mapping, indent=1))
    print(f"wrote {dst} ({text.count(chr(10)) - 1} rows, {len(mapping)} people pseudonymized); mapping in {mp}")

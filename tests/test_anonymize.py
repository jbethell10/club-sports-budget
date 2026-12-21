"""The anonymizer is the privacy boundary for real exports, so it is tested with obviously fake people."""
import csv
import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest

from budget_app.importer import import_csv

spec = importlib.util.spec_from_file_location("anon", Path(__file__).resolve().parent.parent / "scripts" / "anonymize_venmo.py")
anon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(anon)

RAW = """Account Statement - (@fake-club)
Account Activity
,ID,Datetime,Type,Status,Note,From,To,Amount (total),Amount (fee),Funding Source,Destination
,1,2026-09-25T19:00:00,Payment,Complete,dues from Zelda Quimby,Zelda Quimby,Fake Club RFC,+ $60.00,,Venmo balance,
,2,2026-09-26T08:00:00,Payment,Complete,pizza - text me 650-555-0199 or zq@example.com,Quentin Fogg,Fake Club RFC,+ $20.00,,Venmo balance,
,3,2026-09-27T08:00:00,Payment,Complete,referee Zelda,Fake Club RFC,Ulrich Vane,- $180.00,,Venmo balance,
,4,2026-09-28T08:00:00,Payment,Pending,dues,Quentin Fogg,Fake Club RFC,+ $60.00,,Venmo balance,
"""


def run(**kw):
    return anon.anonymize(RAW, ["Fake Club RFC"], **kw)


def test_names_are_replaced_everywhere_and_stably():
    text, mapping = run()
    for real in ("Zelda", "Quimby", "Quentin", "Fogg", "Ulrich", "Vane", "650-555-0199", "zq@example.com"):
        assert real not in text, real
    rows = list(csv.DictReader(io.StringIO(text)))
    assert rows[0]["From"] == "Person 01" and rows[1]["From"] == "Person 02" and rows[2]["To"] == "Person 03"
    assert rows[3]["From"] == "Person 02"                                 # same person, same id
    assert rows[0]["To"] == "Club" and rows[2]["From"] == "Club"
    assert rows[0]["Note"] == "dues from [name] [name]" and "[contact]" in rows[1]["Note"] and rows[2]["Note"] == "referee [name]"
    assert set(mapping) == {"Zelda Quimby", "Quentin Fogg", "Ulrich Vane"}   # the mapping holds the real names


def test_only_needed_columns_survive_and_preamble_is_skipped():
    text, _ = run()
    header = text.splitlines()[0].split(",")
    assert header == ["Datetime", "Type", "Status", "Note", "From", "To", "Amount (total)"]
    assert "Venmo balance" not in text and "Account Statement" not in text and "@fake-club" not in text


def test_extra_words_are_scrubbed_too():
    raw = RAW.replace("pizza - text me", "pizza from Wibbleton - text me")
    text, _ = anon.anonymize(raw, ["Fake Club RFC"], ["Wibbleton"])
    assert "Wibbleton" not in text


def test_output_still_imports_and_pending_is_skipped(conn, club):
    text, _ = run()
    r = import_csv(conn, club, text, "venmo")
    assert r.added == 3 and r.skipped == 1 and r.errors == []
    cps = {row["counterparty"] for row in conn.execute("SELECT counterparty FROM transactions")}
    assert cps == {"Person 01", "Person 02", "Person 03"}


def test_no_header_is_an_error():
    with pytest.raises(ValueError, match="no header"):
        anon.anonymize("a,b\n1,2\n", [])


def test_refuses_to_write_outside_git_ignored_paths_and_to_overwrite(tmp_path):
    root = Path(__file__).resolve().parent.parent
    src = tmp_path / "raw.csv"
    src.write_text(RAW)
    script = str(root / "scripts" / "anonymize_venmo.py")
    r = subprocess.run([sys.executable, script, str(src), str(tmp_path / "out.csv")], capture_output=True, text=True)
    assert r.returncode != 0 and "not git-ignored" in r.stderr + r.stdout
    ok_dst = root / "private" / "_test_anon_out.csv"
    ok_map = Path(str(ok_dst) + ".map.json")
    try:
        r1 = subprocess.run([sys.executable, script, str(src), str(ok_dst), "--club-name", "Fake Club RFC"], capture_output=True, text=True)
        assert r1.returncode == 0, r1.stdout + r1.stderr
        r2 = subprocess.run([sys.executable, script, str(src), str(ok_dst)], capture_output=True, text=True)
        assert r2.returncode != 0 and "refusing to overwrite" in r2.stdout + r2.stderr
    finally:
        ok_dst.unlink(missing_ok=True)
        ok_map.unlink(missing_ok=True)

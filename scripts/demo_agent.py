"""Fill the demo database's approval queue using the $0 scripted baseline (no API call, no cost).

Run after seed_demo.py:  .venv/bin/python scripts/demo_agent.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from budget_app.agent import run_agent  # noqa: E402
from budget_app.db import connect  # noqa: E402
from evals.baselines import Baseline  # noqa: E402

conn = connect(os.environ.get("BUDGET_DB", str(ROOT / "budget.db")))
account = conn.execute("SELECT id FROM accounts WHERE name='Demo Club'").fetchone()["id"]
print(run_agent(conn, account, Baseline("v4"), label="demo: scripted baseline"))

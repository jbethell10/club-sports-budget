"""Start the app on this computer and open it in the browser.

  python -m budget_app               your club: the database is private/budget.db, which git ignores
  python -m budget_app --demo        an invented club with free scripted agents, in its own database
  python -m budget_app --new-code "Your Name"     if you lost your sign-in code

The first start asks for an Anthropic API key and saves it in .env, which git ignores too. It is sent to Anthropic and nowhere else.
"""
import argparse
import getpass
import os
import sys
import threading
import webbrowser
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
KEY = "ANTHROPIC_API_KEY"


def load_env(path: Path) -> None:
    """KEY=value lines. A variable that is already set wins."""
    if path.exists():
        for line in path.read_text().splitlines():
            name, eq, value = line.strip().removeprefix("export ").partition("=")
            if eq and not name.startswith("#"):
                os.environ.setdefault(name.strip(), value.strip().strip("'\""))


def key_problem(key: str) -> str:
    """'' if Anthropic accepts the key. Listing models is free. If we can't reach Anthropic now, don't block on it."""
    try:
        r = httpx.get("https://api.anthropic.com/v1/models", headers={"x-api-key": key, "anthropic-version": "2023-06-01"}, timeout=15)
    except httpx.HTTPError:
        return ""
    return "Anthropic didn't accept that key." if r.status_code in (401, 403) else ""


def ask_for_key(env_file: Path) -> None:
    print("\nThe AI team needs an Anthropic API key (console.anthropic.com, under API keys). It is saved on this computer only.")
    print("Everything else works without one, so you can press Enter to skip it for now.")
    for _ in range(3):
        key = getpass.getpass("Paste your key (it won't show as you paste): ").strip()
        if not key:
            return
        problem = key_problem(key)
        if not problem:
            old = env_file.read_text().rstrip("\n") + "\n" if env_file.exists() else ""
            env_file.touch(mode=0o600)
            env_file.chmod(0o600)
            env_file.write_text(f"{old}{KEY}={key}\n")
            os.environ[KEY] = key
            print("Saved.")
            return
        print(problem)


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m budget_app")
    p.add_argument("--demo", action="store_true", help="an invented club with free scripted agents")
    p.add_argument("--new-code", metavar="NAME", help="make a new sign-in code for someone who lost theirs")
    p.add_argument("--port", type=int, help="default 8100, or 8101 for the demo")
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args()
    a.port = a.port or (8101 if a.demo else 8100)      # separate ports, so the browser keeps the two sign-ins apart
    private = ROOT / "private"
    private.mkdir(exist_ok=True)
    url, sign_in = f"http://127.0.0.1:{a.port}/", ""

    if a.demo:
        os.environ.update(BUDGET_DB=str(private / "demo.db"), AGENT_ENABLED="0")
        from scripts.seed_demo import seed
        for old in private.glob("demo.db*"):
            old.unlink()                                 # the demo starts fresh every time
        sign_in = "#code=" + seed(os.environ["BUDGET_DB"])["financial_officer"]
    else:
        load_env(ROOT / ".env")
        os.environ.setdefault("BUDGET_DB", str(private / "budget.db"))
        if a.new_code:
            from .clubs import new_code
            from .db import connect
            made = new_code(connect(os.environ["BUDGET_DB"]), a.new_code)
            for name, club, code in made:
                print(f"{name} ({club}): {code}")
            sys.exit(None if made else f"nobody called {a.new_code!r} has access")
        if not os.environ.get(KEY) and sys.stdin.isatty():
            ask_for_key(ROOT / ".env")
        os.environ.setdefault("AGENT_ENABLED", "1" if os.environ.get(KEY) else "0")
        os.environ.setdefault("TEAM_RUN_CAP_USD", "3")
        os.environ.setdefault("AGENT_DAILY_CAP_USD", "10")

    import uvicorn
    print(f"\nOpen {url}{sign_in}\nKeep this window open while you work. Press Ctrl+C to stop.\n")
    if not a.no_browser:
        threading.Timer(1.5, webbrowser.open, [url + sign_in]).start()
    uvicorn.run("budget_app.api:app", host="127.0.0.1", port=a.port, log_level="warning")      # this computer only


if __name__ == "__main__":
    main()

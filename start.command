#!/bin/bash
# Mac and Linux: double-click this file, or run ./start.command. The first start installs what the app needs into .venv.
cd "$(dirname "$0")" || exit 1
if [ ! -x .venv/bin/python ]; then
  for v in 3.13 3.12 3.11; do command -v "python$v" >/dev/null && PY="python$v" && break; done
  if [ -z "$PY" ]; then
    echo "This app needs Python 3.11, 3.12 or 3.13. Install one from https://www.python.org/downloads/ and start again."
    read -r -p "Press Enter to close."; exit 1
  fi
  "$PY" -m venv .venv || exit 1
fi
if ! cmp -s requirements.txt .venv/installed.txt; then
  echo "Installing. This takes a few minutes the first time."
  .venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt && cp requirements.txt .venv/installed.txt || {
    echo "The install failed. The lines above say why."; read -r -p "Press Enter to close."; exit 1; }
fi
exec .venv/bin/python -m budget_app "$@"

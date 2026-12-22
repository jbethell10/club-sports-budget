@echo off
rem Windows: double-click this file. The first start installs what the app needs into .venv.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3.13 -m venv .venv 2>nul || py -3.12 -m venv .venv 2>nul || py -3.11 -m venv .venv 2>nul
)
if not exist .venv\Scripts\python.exe (
  echo This app needs Python 3.11, 3.12 or 3.13. Install one from https://www.python.org/downloads/ and start again.
  pause
  exit /b 1
)
fc /b requirements.txt .venv\installed.txt >nul 2>&1
if errorlevel 1 (
  echo Installing. This takes a few minutes the first time.
  .venv\Scripts\python -m pip install --quiet --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo The install failed. The lines above say why.
    pause
    exit /b 1
  )
  copy /y requirements.txt .venv\installed.txt >nul
)
.venv\Scripts\python -m budget_app %*
pause

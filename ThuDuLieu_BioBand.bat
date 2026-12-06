@echo off
cd /d "%~dp0"
if exist ".venv-ds\Scripts\python.exe" (
    ".venv-ds\Scripts\python.exe" tools\collect_app.py
) else (
    python tools\collect_app.py
)
pause

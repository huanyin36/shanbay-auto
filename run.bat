@echo off
rem Prefer the Python launcher (py), fall back to python on PATH.
rem No pause here so the scheduled task can run unattended; see shanbay.log for output.
py -3 --version >nul 2>nul
if not errorlevel 1 (
    py -3 "%~dp0shanbay.py"
) else (
    python "%~dp0shanbay.py"
)
exit /b %errorlevel%

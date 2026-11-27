@echo off
rem FinPulse Agent Platform - double-click to start (Windows)
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 server.py --open %*
) else (
  python server.py --open %*
)
pause

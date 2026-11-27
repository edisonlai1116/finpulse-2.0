@echo off
rem FinPulse Agent Platform - self check on this computer (runs the unit tests, about 15 seconds, no network needed)
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY ( where python >nul 2>nul && set PY=python )
if not defined PY ( echo Python 3.7+ not found. & pause & exit /b 1 )
%PY% -m unittest discover -s tests
echo.
echo "OK" on the last line means everything works on this computer.
pause

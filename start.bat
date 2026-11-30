@echo off
rem FinPulse Agent Platform - Windows: double-click to start
rem (messages are in English on purpose: batch files with non-ASCII text break on some Windows setups)
setlocal
set "HERE=%~dp0"
if "%HERE:~0,2%"=="\\" goto unc
cd /d "%~dp0"
set PYTHONUTF8=1

set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY ( where python >nul 2>nul && set PY=python )
if not defined PY goto nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 7) else 1)" >nul 2>nul
if errorlevel 1 goto nopython

rem --- If the company model endpoint cannot be reached, remove "rem" on the next line (bypass the system proxy):
rem set FP_LLM_NO_PROXY=1

rem --- Simulated customers: 1,000,000 by default (first start builds a ~150 MB index in var\, about 30-90 seconds).
rem --- On a slow PC, remove "rem" on the next line to use 100,000 instead:
rem set FP_POP_N=100000

rem --- Sign-in. Default is demo mode (switch identity at top right, no password).
rem --- Remove "rem" to require one account per person; the admin temp password is printed in this window on first start:
rem set FP_AUTH=accounts

rem --- Model endpoint can also be preset here instead of typing it in the page:
rem set FP_LLM_BASE_URL=https://litellm.example.internal/v1
rem set FP_LLM_API_KEY=sk-xxxx
rem set FP_LLM_MODEL=gpt-xxxx

echo Starting FinPulse Agent Platform ...  (close this window to stop)
if exist "var\finpulse.db" (
  %PY% server.py --open %*
) else (
  %PY% server.py --open --simulate 60 %*
)
echo.
echo The server has stopped. If it stopped right away, port 8080 may be in use: run  start.bat --port 8090
pause
exit /b 0

:nopython
echo.
echo Python 3.7 or newer was not found on this computer.
echo Install Python from the company software center (or python.org), tick "Add python.exe to PATH", then run start.bat again.
echo No extra packages and no internet access are needed.
echo.
pause
exit /b 1

:unc
echo.
echo This folder is on a network share:
echo   "%HERE%"
echo Please copy the whole folder to this computer first, e.g. C:\FinPulse or D:\FinPulse, then run it there.
echo Windows cannot run from a \\server\ path, and the database must not live on a shared drive.
echo.
pause
exit /b 1

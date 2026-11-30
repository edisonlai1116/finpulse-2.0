@echo off
rem FinPulse Agent Platform - self check on this computer (runs the unit tests, about 15 seconds, no network needed)
setlocal
set "HERE=%~dp0"
if "%HERE:~0,2%"=="\\" goto unc
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY ( where python >nul 2>nul && set PY=python )
if not defined PY ( echo Python 3.7+ not found. & pause & exit /b 1 )
%PY% -W ignore -m unittest discover -s tests
echo.
echo "OK" on the last line means everything works on this computer.
pause
exit /b 0

:unc
echo.
echo This folder is on a network share:
echo   "%HERE%"
echo Please copy the whole folder to this computer first, e.g. C:\FinPulse or D:\FinPulse, then run it there.
echo Windows cannot run from a \\server\ path, and the database must not live on a shared drive.
echo.
pause
exit /b 1

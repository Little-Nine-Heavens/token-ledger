@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title Token Ledger
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launch.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
if not "%EXITCODE%"=="0" (
  echo.
  echo Token Ledger did not start. Please read the message above.
  pause
)
exit /b %EXITCODE%
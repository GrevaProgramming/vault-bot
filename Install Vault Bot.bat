@echo off
setlocal
cd /d "%~dp0"
title Vault Bot Setup
if not exist "%~dp0Install-VaultBot.ps1" (
  echo.
  echo Please extract the downloaded ZIP folder first ^(right-click ^> Extract All...^),
  echo then double-click Install Vault Bot.bat from inside the extracted folder.
  echo.
  pause
  exit /b 1
)
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0Install-VaultBot.ps1"
set "setup_result=%ERRORLEVEL%"
if not "%setup_result%"=="0" (
  echo.
  echo Setup did not finish. Read the message above, then double-click this installer again.
  pause
)
exit /b %setup_result%

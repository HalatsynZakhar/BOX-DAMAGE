@echo off
setlocal
set "BRANCH=%~1"
set "INTERVAL=%~2"
if not defined BRANCH set "BRANCH=main"
if not defined INTERVAL set "INTERVAL=5"
:run
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0supervisor.ps1" -Branch "%BRANCH%" -CheckIntervalMinutes "%INTERVAL%"
ping -n 6 127.0.0.1 >nul
goto run

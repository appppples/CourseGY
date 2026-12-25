@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if exist "C:\ProgramData\miniconda3\python.exe" (
  "C:\ProgramData\miniconda3\python.exe" workbench_server.py %*
) else (
  python workbench_server.py %*
)
if errorlevel 1 pause

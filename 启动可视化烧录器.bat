@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "nb25wd40_gui.py"
) else (
  python "nb25wd40_gui.py"
)
if errorlevel 1 pause

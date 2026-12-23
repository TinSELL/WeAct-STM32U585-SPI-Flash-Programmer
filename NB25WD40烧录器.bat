@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" "nb25wd40_win_app.pyw"
  exit /b
)
where pyw.exe >nul 2>nul && (start "" pyw.exe -3 "nb25wd40_win_app.pyw" & exit /b)
where pythonw.exe >nul 2>nul && (start "" pythonw.exe "nb25wd40_win_app.pyw" & exit /b)
python "nb25wd40_win_app.pyw"
if errorlevel 1 pause

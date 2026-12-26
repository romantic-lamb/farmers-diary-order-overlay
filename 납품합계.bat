@echo off
rem Farmer's Diary delivery totals overlay (read-only, always on top)
cd /d "%~dp0"
where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0overlay.py"
    exit /b 0
)
where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw "%~dp0overlay.py"
    exit /b 0
)
python "%~dp0overlay.py"
if errorlevel 1 pause

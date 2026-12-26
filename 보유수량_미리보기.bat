@echo off
rem Preview: have / need panel (beta)
cd /d "%~dp0"
pythonw -c "pass" >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0preview\preview_stock.py"
    exit /b 0
)
python "%~dp0preview\preview_stock.py"
if errorlevel 1 pause

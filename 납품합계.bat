@echo off
rem Farmer's Diary delivery totals overlay (read-only, always on top)
chcp 65001 >nul
cd /d "%~dp0"

if not exist "%~dp0overlay.py" (
    echo [!] overlay.py 가 이 폴더에 없습니다. ZIP 압축을 모두 푼 다음 다시 실행해 주세요.
    echo     overlay.py is missing next to this file. Extract the whole ZIP first.
    pause
    exit /b 1
)
if not exist "%~dp0live_reader.py" (
    echo [!] live_reader.py 가 이 폴더에 없습니다. ZIP 압축을 모두 푼 다음 다시 실행해 주세요.
    echo     live_reader.py is missing next to this file. Extract the whole ZIP first.
    pause
    exit /b 1
)

rem Find a Python that really runs and has tkinter (the Microsoft Store stub does not count)
set "PY="
set "PYW="
python -c "import tkinter, ctypes" >nul 2>nul
if not errorlevel 1 (
    set "PY=python"
    set "PYW=pythonw"
)
if not defined PY (
    py -3 -c "import tkinter, ctypes" >nul 2>nul
    if not errorlevel 1 (
        set "PY=py -3"
        set "PYW=pyw -3"
    )
)
if not defined PY (
    echo [!] Python 을 찾지 못했거나 tkinter 가 없습니다.
    echo     https://www.python.org/downloads/ 에서 Python 3.10 이상을 설치해 주세요.
    echo     설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하고, 설치 후 이 파일을 다시 실행하세요.
    echo     Python 3 with tkinter was not found. Install it from python.org with "Add python.exe to PATH".
    pause
    exit /b 1
)

rem No console window if possible. If the overlay cannot start it writes overlay_error.log and shows a message box.
%PYW% -c "pass" >nul 2>nul
if not errorlevel 1 (
    start "" %PYW% "%~dp0overlay.py"
    exit /b 0
)
%PY% "%~dp0overlay.py"
if errorlevel 1 (
    echo [!] 오버레이가 오류로 종료되었습니다. 이 폴더의 overlay_error.log 를 확인해 주세요.
    pause
)

@echo off
rem Windows: double-click to download the newest version of Audio Normalize
rem from GitHub. Your shortcut keeps working; just reopen the program afterwards.
setlocal
set "DIR=%~dp0"

rem Find Python the same way normalize.bat does (the program must have been
rem started at least once, so that Python is available).
set "PY="
if exist "%DIR%runtime\python\python.exe" set PY="%DIR%runtime\python\python.exe"
if not defined PY (
    py -3 --version >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    python --version >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python was not found. Open Audio Normalize once with normalize.bat
    echo first - it sets Python up - then run this update again.
    pause
    exit /b 1
)

rem The update may replace this very file. Windows reads a running .bat as it
rem goes, so everything from here on is one block, read before it runs.
(
    %PY% "%DIR%normalize.py" --update
    echo.
    pause
    exit /b
)

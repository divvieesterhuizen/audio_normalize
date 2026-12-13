@echo off
rem Windows: double-click to add an "Audio Normalize" shortcut to your Desktop
rem and Start menu. After that, open the program from there - no console window.
call "%~dp0normalize.bat" --create-shortcut
echo.
pause

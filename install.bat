@echo off
setlocal
cd /d "%~dp0"

echo Audio Cleaner — optional extras
echo.
echo Minimal app needs only Python + ffmpeg on PATH.
echo.
set /p PLUS=Install optional packages for Plus UI (opencv-python, tkinterdnd2)? [Y/N]: 
if /I "%PLUS%"=="Y" (
  python -m pip install --upgrade pip
  python -m pip install opencv-python tkinterdnd2
)
echo.
echo Done. Run: run_minimal.bat or run_plus.bat
pause

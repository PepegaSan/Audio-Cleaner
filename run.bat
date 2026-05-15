@echo off
cd /d "%~dp0"
REM Standard: Audio säubern (minimal). Für Plus: run_plus.bat
python audio_clean_minimal.py
if errorlevel 1 pause

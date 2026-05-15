@echo off
cd /d "%~dp0"
python audio_clean_minimal.py
if errorlevel 1 pause

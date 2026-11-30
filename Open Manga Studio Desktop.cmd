@echo off
cd /d "%~dp0"
set "STUDIO_PYTHON=%USERPROFILE%\Documents\ChatGPT\f\manga-benchmark-retry\.venv\Scripts\python.exe"
if not exist "%STUDIO_PYTHON%" set "STUDIO_PYTHON=python"
"%STUDIO_PYTHON%" desktop.py --open
if errorlevel 1 pause

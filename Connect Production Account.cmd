@echo off
cd /d "%~dp0"
if not defined STUDIO_PYTHON set "STUDIO_PYTHON=%USERPROFILE%\Documents\ChatGPT\f\manga-benchmark-retry\.venv\Scripts\python.exe"
if not exist "%STUDIO_PYTHON%" set "STUDIO_PYTHON=python"
"%STUDIO_PYTHON%" connect_account.py --cloud-slot auto
pause

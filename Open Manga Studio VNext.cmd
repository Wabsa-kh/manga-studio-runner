@echo off
cd /d "%~dp0"
set "MANGA_STUDIO_RENDER_PYTHON=%USERPROFILE%\Documents\ChatGPT\f\manga-benchmark-retry\.venv\Scripts\python.exe"
if not exist "%MANGA_STUDIO_RENDER_PYTHON%" set "MANGA_STUDIO_RENDER_PYTHON="
python app.py --port 8766 --render-workers 2
if errorlevel 1 pause

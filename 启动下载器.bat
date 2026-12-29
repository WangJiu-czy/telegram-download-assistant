@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Project environment not found. Run the installer first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" media_downloader.py
if errorlevel 10 (
    echo.
    echo Downloader is already running. Use the existing window.
    pause >nul
    exit /b 0
)
echo.
echo Downloader stopped. Press any key to close this window.
pause >nul

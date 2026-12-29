@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m pip check
    if not errorlevel 1 goto :ready
)

if not exist ".venv\Scripts\python.exe" (
    py -3.9 -m venv .venv
    if errorlevel 1 (
        echo Failed to create the project Python environment.
        pause
        exit /b 1
    )
)

rem Install SOCKS support before pip tries to use the inherited SOCKS proxy.
set "SAVED_ALL_PROXY=%ALL_PROXY%"
set "SAVED_ALL_PROXY2=%ALL_PROXY2%"
set "ALL_PROXY="
set "ALL_PROXY2="
".venv\Scripts\python.exe" -m pip install pysocks==1.7.1
if errorlevel 1 goto :failed
set "ALL_PROXY=%SAVED_ALL_PROXY%"
set "ALL_PROXY2=%SAVED_ALL_PROXY2%"

".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :failed

".venv\Scripts\python.exe" -m pip install --timeout 60 --retries 8 -r requirements.txt
if errorlevel 1 goto :failed

:ready
echo.
echo Dependencies installed. Edit config.yaml, then double-click the launcher.
pause
exit /b 0

:failed
echo.
echo Dependency installation failed. Check the network and try again.
pause
exit /b 1

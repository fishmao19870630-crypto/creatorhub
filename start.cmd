@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"

rem Default: skip patchright chromium install (183MB, very slow on this network).
rem Bilibili runs fully on HTTP API; Douyin/XHS reads use system Chrome/Edge.
rem To install it anyway: start.cmd install
set "ARGS=%*"
if "%ARGS%"=="" set "ARGS=--skip-install"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" creatorhub.py !ARGS!
    exit /b !errorlevel!
)

where py.exe >nul 2>nul
if not errorlevel 1 (
    py -3 creatorhub.py !ARGS!
    exit /b !errorlevel!
)

where python.exe >nul 2>nul
if not errorlevel 1 (
    python creatorhub.py !ARGS!
    exit /b !errorlevel!
)

echo [CreatorHub] Python 3.10 or newer is required.
echo [CreatorHub] Install Python, enable "Add Python to PATH", then run start.cmd again.
pause
exit /b 1

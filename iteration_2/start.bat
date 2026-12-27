@echo off
setlocal

net session >nul 2>&1
if %errorlevel% neq 0 (
    if "%~1"=="" (
        powershell -NoProfile -NonInteractive -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    ) else (
        powershell -NoProfile -NonInteractive -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    )
    exit /b %errorlevel%
)

set "SCRIPT_DIR=%~dp0"
set "ELECTRON_DIR=%SCRIPT_DIR%electron"

cd /d "%ELECTRON_DIR%"
if not exist "node_modules\electron" (
    echo [FixAI] Installing Electron dependencies...
    call npm install
    if errorlevel 1 exit /b %ERRORLEVEL%
)

call npm start -- %*
exit /b %ERRORLEVEL%

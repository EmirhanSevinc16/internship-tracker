@echo off
setlocal enabledelayedexpansion

REM Proje kok dizinine gec (UTF-8 / Turkce karakterli yollar icin chcp 65001)
chcp 65001 >nul
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

REM Tarih damgali log dosya adi (YYYY-MM-DD)
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "TODAY=%%i"
set "LOG_FILE=logs\run_%TODAY%.log"
set "PYTHONUNBUFFERED=1"
set "PYTHONUTF8=1"

REM Sanal ortam varsa aktive et
set "PY_CMD=py"
if exist ".venv\Scripts\activate.bat" (
    call ".venv\Scripts\activate.bat"
    set "PY_CMD=python"
) else if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
    set "PY_CMD=python"
)

echo ====================================================================== >> "%LOG_FILE%"
echo [START] %DATE% %TIME% >> "%LOG_FILE%"
echo ====================================================================== >> "%LOG_FILE%"

%PY_CMD% -u orchestrator.py >> "%LOG_FILE%" 2>&1
set "EXIT_CODE=%ERRORLEVEL%"

echo ====================================================================== >> "%LOG_FILE%"
echo [END] %DATE% %TIME% ^| Exit Code: %EXIT_CODE% >> "%LOG_FILE%"
echo ====================================================================== >> "%LOG_FILE%"

exit /b %EXIT_CODE%

@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo.
echo ============================================
echo   RAG - One-click Start
echo ============================================
echo.

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY="
if not defined PY (
    for %%P in (python.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
)
if not defined PY (
    echo [ERROR] Python not found. Install Python 3.10+ and add it to PATH.
    goto :done
)

echo [INFO] Python: %PY%
echo [INFO] Working dir: %CD%
echo.
echo [STEP] Install deps + start service ...
echo.

"%PY%" "%~dp0scripts\deploy.py" update --foreground

echo.
echo ============================================
echo   Done. Open http://localhost:8000/
echo ============================================

:done
echo.
echo Press any key to close ...
pause >nul

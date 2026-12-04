@echo off

echo ================================================
echo   Sorta.Fit Dashboard
echo ================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python is not installed.
    echo Download from https://python.org
    echo.
    pause
    exit /b 1
)

echo Starting dashboard...
echo Opening http://localhost:3456/dashboard in your browser...
echo.
echo Press Ctrl+C to stop.
echo.

python "%~dp0dashboard.py"

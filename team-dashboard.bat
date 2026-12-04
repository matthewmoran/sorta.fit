@echo off

echo ================================================
echo   Sorta.Fit Team Dashboard (companion server)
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

if "%TEAM_SERVER_PORT%"=="" set TEAM_SERVER_PORT=8787

echo Starting team companion server on port %TEAM_SERVER_PORT%...
echo Dashboard: http://localhost:%TEAM_SERVER_PORT%/dashboard
echo Health:    http://localhost:%TEAM_SERVER_PORT%/healthz
echo.
echo Press Ctrl+C to stop.
echo.

python "%~dp0team-dashboard.py"
if errorlevel 1 (
    echo.
    echo Team dashboard exited with an error (code %errorlevel%).
    pause
)

@echo off
setlocal
title GPT-SoVITS Dev Launcher
set "ROOT=%~dp0"
set "BACKEND_PYTHON=%ROOT%.venv\Scripts\python.exe"
set "BACKEND_PORT=18600"
set "FRONTEND_PORT=5175"
set "VITE_BACKEND_ORIGIN=http://127.0.0.1:%BACKEND_PORT%"

echo ================================================
echo   GPT-SoVITS Dev Launcher
echo ================================================
echo [compat] start_dev.bat is a compatibility entrypoint.
echo [compat] Recommended main entrypoint: launcher.
echo.

if not exist "%BACKEND_PYTHON%" (
    echo [x] Missing backend virtualenv python: "%BACKEND_PYTHON%"
    echo     Please create or repair the project .venv before starting dev services.
    pause
    exit /b 1
)

:: Check if backend port is already in use
netstat -ano | findstr /c:":%BACKEND_PORT% " | findstr /c:"LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [!] Port %BACKEND_PORT% already in use, skipping backend start
    goto check_frontend_port
)

:: Start backend in a separate window
:start_backend
echo [1/2] Starting backend on port %BACKEND_PORT% (separate window)...
start "GPT-SoVITS Backend" /D "%ROOT%" "%BACKEND_PYTHON%" -m backend.app.cli --port %BACKEND_PORT%

:: Wait for backend to be ready
echo      Waiting for backend to be ready...
for /L %%I in (1,1,60) do (
    netstat -ano | findstr /c:":%BACKEND_PORT% " | findstr /c:"LISTENING" >nul 2>&1
    if not errorlevel 1 (
        echo      Backend is ready.
        goto check_frontend_port
    )
    timeout /t 2 /nobreak >nul
)

echo [x] Backend failed to start on port %BACKEND_PORT% within 120 seconds.
echo     Check the "GPT-SoVITS Backend" window and logs directory for details.
pause
exit /b 1

:check_frontend_port
netstat -ano | findstr /c:":%FRONTEND_PORT% " | findstr /c:"LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [x] Port %FRONTEND_PORT% is already in use ^(Vite strictPort=true^).
    echo     Another frontend dev server is running; stop it first or visit http://localhost:%FRONTEND_PORT%/ directly.
    pause
    exit /b 1
)

:: Start frontend in current window (logs visible here)
:start_frontend
echo [2/2] Starting frontend (logs below)
echo      VITE_BACKEND_ORIGIN=%VITE_BACKEND_ORIGIN%
echo ================================================
cd /d "%ROOT%frontend"
call npm run dev
if errorlevel 1 (
    echo.
    echo [x] Frontend dev server exited with an error.
    pause
    exit /b 1
)

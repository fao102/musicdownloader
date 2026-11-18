@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        where python >nul 2>nul
        if errorlevel 1 (
            echo Python 3.9 or newer is required.
            echo Install it from https://www.python.org/downloads/windows/
            pause
            exit /b 1
        )
        python -m venv .venv
    )
    if errorlevel 1 goto setup_failed

    .venv\Scripts\python.exe -m pip install --upgrade pip
    if errorlevel 1 goto setup_failed

    .venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 goto setup_failed

    .venv\Scripts\spotdl.exe --download-ffmpeg
    if errorlevel 1 goto setup_failed

    .venv\Scripts\spotdl.exe --download-deno
    if errorlevel 1 goto setup_failed
)

.venv\Scripts\python.exe app.py
if errorlevel 1 (
    echo.
    echo The app exited with an error.
    pause
)
exit /b

:setup_failed
echo.
echo Setup failed. Check your internet connection and try again.
pause
exit /b 1
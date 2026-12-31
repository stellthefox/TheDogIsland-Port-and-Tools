@echo off
rem The Dog Island - asset extractor. Double-click it, or drop your .iso on it.
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found.
    echo Install Python 3.10 or newer from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" in its installer, then run this file again.
    echo.
    pause
    exit /b 1
)

echo Installing required packages...
python -m pip install -r requirements.txt

if errorlevel 1 (
    echo.
    echo Failed to install requirements.
    pause
    exit /b 1
)

echo.
echo Running asset extractor...
python extract_assets.py %*

pause

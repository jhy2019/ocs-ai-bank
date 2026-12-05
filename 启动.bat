@echo off
title OCS AI Question Bank
cd /d "%~dp0"

set "PY=python"
where python >nul 2>nul
if errorlevel 1 set "PY=py -3"

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 echo [!] Python 3.10+ not found. Install from https://www.python.org/downloads/
if errorlevel 1 echo [!] Remember to check "Add Python to PATH" during installation.
if errorlevel 1 pause
if errorlevel 1 exit /b 1

echo Starting OCS AI Question Bank (first run installs dependencies)...
%PY% ocs_ai_bank.py %*
if errorlevel 1 pause

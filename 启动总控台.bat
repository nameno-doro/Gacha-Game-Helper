@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=C:\Users\10973\AppData\Local\Programs\Python\Python312\pythonw.exe"
if exist "%PYTHON_EXE%" goto launch

set "PYTHON_EXE=pythonw"
where pythonw >nul 2>nul
if not errorlevel 1 goto launch

set "PYTHON_EXE=python"
where python >nul 2>nul
if errorlevel 1 (
    echo Python 3.12 was not found.
    echo Install Python 3.12, then run this file again.
    pause
    exit /b 1
)

:launch
start "" "%PYTHON_EXE%" "%~dp0launcher.py" %*
exit /b 0

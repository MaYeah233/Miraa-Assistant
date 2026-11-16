@echo off
cd /d "%~dp0"
if not exist "runtime\python.exe" goto bootstrap
if not exist "runtime\Lib\site-packages\pip\__init__.py" goto bootstrap
goto runapp

:bootstrap
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap_runtime.ps1"
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)

:runapp
"runtime\python.exe" -I -X utf8 "webui.py" %*
if errorlevel 1 pause

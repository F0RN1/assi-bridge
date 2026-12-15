@echo off
cd /d "%~dp0"
if not exist "%~dp0setup.ps1" goto nofile
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -Autostart
echo.
echo Done. You can close this window.
pause >nul
exit /b 0
:nofile
echo.
echo setup.ps1 not found next to this file.
echo Extract the whole ZIP to a folder first, then run install.cmd there.
echo.
pause >nul
exit /b 1

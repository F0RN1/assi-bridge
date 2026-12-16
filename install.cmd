@echo off
cd /d "%~dp0"
if not exist "%~dp0setup.ps1" goto nofile
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -Autostart
echo.
echo Готово. Это окно можно закрыть.
pause >nul
exit /b 0
:nofile
echo.
echo Рядом с этим файлом нет setup.ps1.
echo Сначала распакуйте весь ZIP в папку
echo (правый клик по архиву - "Извлечь все"),
echo а потом запускайте install.cmd из этой папки.
echo.
pause >nul
exit /b 1

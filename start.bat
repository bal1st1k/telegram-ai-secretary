@echo off
chcp 65001 > nul
set "PYTHONUTF8=1"
title Telegram AI Secretary
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" main.py %*
) else (
    python main.py %*
)
echo.
echo Скрипт завершил работу.
pause

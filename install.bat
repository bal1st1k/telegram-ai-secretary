@echo off
chcp 65001 > nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
python -m venv .venv
if errorlevel 1 goto error
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto error
echo.
echo Готово. Запусти start.bat.
pause
exit /b 0
:error
echo.
echo Установка не завершилась. Проверь Python 3.10+ и подключение к интернету.
pause
exit /b 1

@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Переозвучка видео

python --version >nul 2>nul
if errorlevel 1 (
  echo Python не найден. Ставлю его, подожди...
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
  echo.
  echo Python поставлен. Закрой это окно и запусти start.bat ещё раз.
  pause
  exit /b
)

if not exist ".venv\installed.flag" (
  echo Первый запуск: ставлю всё нужное. Это займёт несколько минут, окно не закрывай.
  if not exist ".venv\Scripts\python.exe" python -m venv .venv || goto err
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt --timeout 60 || ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ --timeout 60 || ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 60 || goto err
  echo ok> ".venv\installed.flag"
)

echo Запускаю программу. Это окно не закрывай, пока работаешь.
".venv\Scripts\python.exe" app.py
if errorlevel 1 goto err
exit /b

:err
echo.
echo Что-то пошло не так. Сфоткай это окно и открой issue на GitHub.
pause

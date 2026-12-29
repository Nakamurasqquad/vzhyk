@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=.venv\Scripts
if exist python\python.exe (
  set PY=python
  goto run
)
if exist .venv\ready goto run
echo Перший запуск: встановлюю пакети, це кілька хвилин...
py -3.12 -m venv .venv || exit /b 1
.venv\Scripts\python -m pip install --disable-pip-version-check -r requirements.txt || exit /b 1
echo ok>.venv\ready
:run
if /i "%~1"=="studio" (
  start "" %PY%\pythonw.exe app.py
  exit /b
)
%PY%\python main.py %*

@echo off
setlocal
cd /d "%~dp0.."
if defined ATLAS_PYTHON goto run
if exist ".venv\Scripts\python.exe" (
  set "ATLAS_PYTHON=.venv\Scripts\python.exe"
  goto run
)
for /d %%D in ("runtime\e5-venv-*") do (
  if exist "%%~fD\Scripts\python.exe" (
    set "ATLAS_PYTHON=%%~fD\Scripts\python.exe"
    goto run
  )
)
set "ATLAS_PYTHON=python"

:run
"%ATLAS_PYTHON%" manage.py --config config/paper-cluster.json %1
if errorlevel 1 (
  echo Vector Atlas could not complete the command. Check the message above and docs/README.papers.md.
  pause
  exit /b 1
)
if /i "%~1"=="start" "%ATLAS_PYTHON%" -c "import json,pathlib,webbrowser; port=json.loads(pathlib.Path('config/paper-cluster.json').read_text(encoding='utf-8-sig'))['coordinator']; webbrowser.open('http://127.0.0.1:'+str(port)+'/')"
exit /b 0

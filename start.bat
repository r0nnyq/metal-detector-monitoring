@echo off
setlocal
cd /d "%~dp0"
title Metal detector monitoring
set "PY=python"
where python >nul 2>nul || set "PY=py"
if not exist ".venv\Scripts\python.exe" (
  echo Preparing, first start only...
  %PY% -m venv .venv || goto fail
)
".venv\Scripts\python.exe" -m pip --version >nul 2>nul || (
  echo Previous setup was interrupted, repairing...
  %PY% -m venv --clear .venv || goto fail
)
echo Checking libraries, the first start may take a few minutes...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || goto fail
echo Starting. The browser will open by itself. Close this window to stop.
".venv\Scripts\python.exe" -m mdmon demo --open || goto fail
exit /b 0
:fail
echo.
echo ERROR: the program did not start. Copy the text above and send it.
pause
exit /b 1

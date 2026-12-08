@echo off
setlocal
if not exist "%~dp0.venv\Scripts\qunbot.exe" (
  echo Run uv sync --locked in the Qunbot repository first. 1>&2
  if "%~1"=="" pause
  exit /b 1
)
if "%~1"=="" goto desktop
"%~dp0.venv\Scripts\qunbot.exe" %*
exit /b %errorlevel%

:desktop
"%~dp0.venv\Scripts\qunbot.exe" admin start --instance "%~dp0data\production" --open
if not errorlevel 1 exit /b 0
pause
exit /b 1

@echo off
setlocal
REM Headless BiRefNet background removal. Keeps the caller's working directory
REM so relative input paths still resolve when launched from another project.
set "ROOT=%~dp0"
set "PY=%ROOT%venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python.exe"
set "CLI=%ROOT%app\birefnet_cli.py"

if not exist "%CLI%" (
  echo [ERROR] birefnet_cli.py not found: "%CLI%"
  exit /b 1
)

"%PY%" "%CLI%" %*
exit /b %ERRORLEVEL%

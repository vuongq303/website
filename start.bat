@echo off
setlocal
if not "%~1"=="" goto :diagnostics
if not exist "%~dp0.venv\Scripts\pythonw.exe" goto :diagnostics
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0start.pyw"
exit /b %errorlevel%

:diagnostics
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0tools\windows.ps1" -Action Start %*
set "vietdub_status=%errorlevel%"
if not "%vietdub_status%"=="0" pause
exit /b %vietdub_status%

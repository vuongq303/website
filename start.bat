@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0tools\windows.ps1" -Action Start %*
set "vietdub_status=%errorlevel%"
if not "%vietdub_status%"=="0" pause
exit /b %vietdub_status%

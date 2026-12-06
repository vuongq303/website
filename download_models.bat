@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0tools\windows.ps1" -Action Models %*
if errorlevel 1 exit /b 1

@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || (
    echo [%DATE% %TIME%] [ERROR] [STARTUP] Khong mo duoc thu muc VietDub Studio.
    pause
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo [%DATE% %TIME%] [ERROR] [STARTUP] Chua tim thay Python trong .venv. Hay chay install.bat truoc.
    popd
    pause
    exit /b 1
)

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
set "PATH=%PATH%;%LOCALAPPDATA%\Microsoft\WinGet\Links;%ProgramFiles%\WinGet\Links;%LOCALAPPDATA%\Programs\Ollama;%ProgramFiles%\NVIDIA Corporation\NVSMI"
".venv\Scripts\python.exe" -m tools.desktop start %*
set "vietdub_status=%errorlevel%"
popd
if not "%vietdub_status%"=="0" pause
exit /b %vietdub_status%

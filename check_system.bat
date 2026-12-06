@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "EXIT_CODE=1"
pushd "%~dp0" || goto :missing_root

if not exist ".venv\Scripts\python.exe" goto :select_python
".venv\Scripts\python.exe" -c "import sys" >nul 2>nul
if not errorlevel 1 goto :venv

:select_python
where py >nul 2>nul
if errorlevel 1 goto :python
py -3.11 -c "import sys" >nul 2>nul
if errorlevel 1 goto :other_py
py -3.11 "%~dp0check_system.py" %* --current-python
goto :capture

:other_py
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto :python
py -3 "%~dp0check_system.py" %* --current-python
goto :capture

:python
where python >nul 2>nul
if errorlevel 1 goto :missing
python -c "import sys" >nul 2>nul
if errorlevel 1 goto :missing
python "%~dp0check_system.py" %* --current-python
goto :capture

:venv
".venv\Scripts\python.exe" "%~dp0check_system.py" %*
goto :capture

:missing
echo [FAILED] Python · Không tìm thấy Python để chạy kiểm tra.
echo   Cách xử lý · Cài Python 3.11 x64 rồi chạy install.bat.
goto :leave

:capture
set "EXIT_CODE=%ERRORLEVEL%"

:leave
popd
goto :finish

:missing_root
echo [FAILED] Thư mục dự án · Không thể mở thư mục chứa check_system.bat.
echo   Cách xử lý · Kiểm tra quyền truy cập hoặc chép dự án đến ổ đĩa cục bộ.

:finish
if not "%EXIT_CODE%"=="0" if /i not "%~1"=="--no-pause" pause
exit /b %EXIT_CODE%

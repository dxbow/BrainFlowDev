@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\python.exe" goto installed
where py >nul 2>nul
if errorlevel 1 goto trypython
py -3.12 -c "import sys,struct; assert sys.version_info[:2]==(3,12) and struct.calcsize('P')==8" >nul 2>nul
if not errorlevel 1 goto withlauncher
:trypython
where python >nul 2>nul
if errorlevel 1 goto missing
python "%~dp0setup_env.py"
set "BF_SETUP_EXIT=%ERRORLEVEL%"
goto finish
:withlauncher
py -3.12 "%~dp0setup_env.py"
set "BF_SETUP_EXIT=%ERRORLEVEL%"
goto finish
:installed
"%~dp0.venv\Scripts\python.exe" "%~dp0setup_env.py"
set "BF_SETUP_EXIT=%ERRORLEVEL%"
goto finish
:missing
echo 未找到 Python。请先安装 Windows 64 位 Python 3.12，再重新运行。
set "BF_SETUP_EXIT=1"
:finish
echo.
pause
exit /b %BF_SETUP_EXIT%

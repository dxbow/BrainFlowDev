@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\python.exe" (
  echo 请先运行 01_安装环境.cmd。
  pause
  exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -B -X utf8 "%~dp0examples\read_live.py" --connection synthetic --chunks 30
set "BF_RUN_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %BF_RUN_EXIT%

@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先运行 01_安装环境.cmd
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 tools\connection.py configure-wifi
set "BF_RUN_EXIT=%errorlevel%"
pause
exit /b %BF_RUN_EXIT%

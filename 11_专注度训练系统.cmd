@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先运行 01_安装环境.cmd
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 "examples\attention_training.py" %*
set "BF_RUN_EXIT=%errorlevel%"
if not "%BF_RUN_EXIT%"=="0" pause
exit /b %BF_RUN_EXIT%

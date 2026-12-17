@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先运行 01_安装环境.cmd
  pause
  exit /b 1
)
echo 正在安装专注度训练所需的界面、信号处理及视频依赖，需要联网。
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --only-binary=:all: -r requirements_attention.txt
if errorlevel 1 (
  echo 安装失败，请检查网络和上方错误信息。
  pause
  exit /b 1
)
echo 安装完成，请运行 11_专注度训练系统.cmd
pause

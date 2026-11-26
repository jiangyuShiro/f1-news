@echo off
chcp 65001 >nul
cd /d "%~dp0"
py -3 f1news.py
if errorlevel 1 (
  echo 更新失败，看看上面的报错。
  pause
  exit /b
)
start "" "%~dp0index.html"

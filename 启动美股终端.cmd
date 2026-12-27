@echo off
chcp 65001 >nul
setlocal
title 美股终端
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo 未找到 Python 运行环境，请检查当前目录中的 .venv 文件夹。
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 terminal.py %*
if errorlevel 1 (
    echo 启动失败，请检查上方信息。
    pause
    exit /b 1
)

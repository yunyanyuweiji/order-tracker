@echo off
chcp 65001 >nul
title 物流异常单查询
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

echo 使用解释器: %PY%
"%PY%" main.py

if errorlevel 1 (
    echo.
    echo 程序异常退出，错误码 %errorlevel%。请看上面的报错，或参考 README 的"常见问题"。
    pause
)

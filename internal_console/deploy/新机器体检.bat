@echo off
chcp 65001 >nul
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
    echo [提示] 本机还没有 .venv，正在用系统 Python 做基础体检。
    echo        完整部署请先执行：uv venv --python 3.12 ^&^& uv pip install -e .
    python -X utf8 "internal_console\deploy\prepare.py" %*
) else (
    ".venv\Scripts\python.exe" -X utf8 "internal_console\deploy\prepare.py" %*
)
echo.
pause

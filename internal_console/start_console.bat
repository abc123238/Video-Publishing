@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 没有找到 .venv，请先在仓库根目录执行：
    echo     uv venv --python 3.12
    echo     uv pip install --python .venv/Scripts/python.exe -e .
    pause
    exit /b 1
)

echo 排查模式：服务在前台运行，日志直接打在这个窗口里。
echo 浏览器打开 http://127.0.0.1:8770
echo 关闭此窗口即停止服务。
echo.

netstat -ano -p TCP | findstr ":8770" | findstr "LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [提示] 8770 已被占用，请先双击「停止工作台.bat」再来排查。
    pause
    exit /b 1
)

.venv\Scripts\python.exe -m internal_console.run 127.0.0.1 8770

echo.
echo 服务已退出，按任意键关闭。
pause

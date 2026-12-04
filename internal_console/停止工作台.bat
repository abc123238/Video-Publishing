@echo off
chcp 65001 >nul
title 停止视频发布工作台

set found=0
for /f "tokens=5" %%a in ('netstat -ano -p TCP ^| findstr ":8770" ^| findstr "LISTENING"') do (
    taskkill /F /T /PID %%a >nul 2>&1
    set found=1
)

if "%found%"=="1" (
    echo 工作台服务已停止。
) else (
    echo 没找到正在运行的工作台服务（8770 端口空闲）。
)
timeout /t 3 >nul
exit /b 0

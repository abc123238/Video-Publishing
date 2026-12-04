@echo off
chcp 65001 >nul
echo ============================================
echo   为「视频发布工作台」放行 8770 入站端口
echo   请务必右键本文件 -^> 以管理员身份运行
echo ============================================
echo.
netsh advfirewall firewall add rule name="sau-console-8770" dir=in action=allow protocol=TCP localport=8770
echo.
if %errorlevel%==0 (
  echo [成功] 已放行 TCP 8770 入站。现在可以重启电脑后让同事访问局域网 IP。
) else (
  echo [失败] 没成功，通常是没以管理员身份运行。请关闭本窗口，
  echo        右键本文件选择「以管理员身份运行」再试。
)
echo.
pause

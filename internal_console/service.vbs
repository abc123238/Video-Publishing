' 视频发布工作台：静默启动后台服务（无窗口、无黑框）
' 放在「启动」文件夹里 = 登录 Windows 后自动运行
' 服务本身由 service.pyw 守护，崩了会自动拉起
Option Explicit
Dim sh, base, py, ss
Set sh = CreateObject("WScript.Shell")

' ← 改成你的仓库根目录
base = "C:\social-auto-upload"
py = base & "\.venv\Scripts\pythonw.exe"
ss = base & "\internal_console\service.pyw"

sh.Run """" & py & """ """ & ss & """", 0, False

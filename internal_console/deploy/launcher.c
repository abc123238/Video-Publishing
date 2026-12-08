/* 视频发布工作台 · 个人单机版启动器
 *
 * 纯 Win32（Unicode、GUI 子系统）小程序，只负责：
 *   1. 按自身所在目录设置运行环境（不依赖当前工作目录）；
 *   2. 用包内 runtime\python\python.exe 启动 internal_console.run（127.0.0.1:8770）；
 *   3. 等服务就绪后打开浏览器；服务已在跑则直接开页面。
 *
 * 注意：这里绝不能把主程序冻结进 exe。publisher.py 用 sys.executable 跑 sau_cli.py，
 * db/conf/app 用 __file__ 推路径，冻结会让发布、登录态检查、数据目录全部失效。
 *
 * 用 python.exe 而非 pythonw.exe：pythonw 是无控制台的 GUI 子系统，从本 exe（同为
 * GUI 且无控制台）拉起时 std 句柄为 NULL，sys.stdout/stderr 变成 None，启动横幅的
 * print 会直接抛异常导致进程退出码 1。用 python.exe + CREATE_NO_WINDOW 会分配一个
 * 隐藏控制台，句柄有效且不弹窗。
 */
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0601
#endif
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <shellapi.h>
#include <winhttp.h>
#include <string.h>

#define APP_PORT 8770
#define APP_URL L"http://127.0.0.1:8770"
#define READY_TIMEOUT_MS 30000

static wchar_t g_base[MAX_PATH];
static wchar_t g_py[MAX_PATH];

static void join_path(wchar_t *out, const wchar_t *base, const wchar_t *rel) {
    lstrcpyW(out, base);
    lstrcatW(out, L"\\");
    lstrcatW(out, rel);
}

static void set_env_join(const wchar_t *name, const wchar_t *rel) {
    wchar_t buf[MAX_PATH * 2];
    join_path(buf, g_base, rel);
    SetEnvironmentVariableW(name, buf);
}

static BOOL dir_of_exe(wchar_t *out) {
    DWORD n = GetModuleFileNameW(NULL, out, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return FALSE;
    wchar_t *p = wcsrchr(out, L'\\');
    if (!p) return FALSE;
    *p = 0;
    return TRUE;
}

/* 探测 /api/me：返回是否拿到 HTTP 响应；is_ours 表示是否为本工作台（solo 接口）。 */
static BOOL probe_api(BOOL *is_ours) {
    BOOL got = FALSE;
    *is_ours = FALSE;

    HINTERNET ses = WinHttpOpen(L"VideoWorkbenchLauncher/1.0",
                                WINHTTP_ACCESS_TYPE_NO_PROXY,
                                WINHTTP_NO_PROXY_NAME,
                                WINHTTP_NO_PROXY_BYPASS, 0);
    if (!ses) return FALSE;
    WinHttpSetTimeouts(ses, 1000, 1000, 1000, 1000);

    HINTERNET conn = WinHttpConnect(ses, L"127.0.0.1", APP_PORT, 0);
    if (conn) {
        HINTERNET req = WinHttpOpenRequest(conn, L"GET", L"/api/me", NULL,
                                           WINHTTP_NO_REFERER,
                                           WINHTTP_DEFAULT_ACCEPT_TYPES, 0);
        if (req) {
            if (WinHttpSendRequest(req, WINHTTP_NO_ADDITIONAL_HEADERS, 0,
                                   WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
                WinHttpReceiveResponse(req, NULL)) {
                DWORD code = 0, len = sizeof(code);
                WinHttpQueryHeaders(req,
                    WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                    WINHTTP_HEADER_NAME_BY_INDEX, &code, &len,
                    WINHTTP_NO_HEADER_INDEX);
                got = TRUE;

                char body[512];
                DWORD total = 0;
                while (total < sizeof(body) - 1) {
                    DWORD avail = 0;
                    if (!WinHttpQueryDataAvailable(req, &avail) || avail == 0) break;
                    DWORD want = avail;
                    if (want > sizeof(body) - 1 - total) want = sizeof(body) - 1 - total;
                    DWORD read = 0;
                    if (!WinHttpReadData(req, body + total, want, &read) || read == 0) break;
                    total += read;
                }
                body[total] = 0;
                if (code == 200 && strstr(body, "\"solo\"") != NULL) *is_ours = TRUE;
            }
            WinHttpCloseHandle(req);
        }
        WinHttpCloseHandle(conn);
    }
    WinHttpCloseHandle(ses);
    return got;
}

static void open_browser(void) {
    ShellExecuteW(NULL, L"open", APP_URL, NULL, NULL, SW_SHOWNORMAL);
}

static void show_err(const wchar_t *text) {
    MessageBoxW(NULL, text, L"视频发布工作台", MB_OK | MB_ICONERROR);
}

/* 1=就绪，0=超时，-1=子进程提前退出（exit_code 有效） */
static int wait_ready(HANDLE proc, DWORD timeout_ms, DWORD *exit_code) {
    DWORD start = GetTickCount();
    while (GetTickCount() - start < timeout_ms) {
        BOOL ours = FALSE;
        if (probe_api(&ours) && ours) return 1;
        if (proc && WaitForSingleObject(proc, 0) == WAIT_OBJECT_0) {
            DWORD code = 0;
            GetExitCodeProcess(proc, &code);
            if (exit_code) *exit_code = code;
            return -1;
        }
        Sleep(500);
    }
    return 0;
}

int WINAPI wWinMain(HINSTANCE hi, HINSTANCE hp, PWSTR cmd, int show) {
    (void)hi; (void)hp; (void)cmd; (void)show;

    if (!dir_of_exe(g_base)) {
        show_err(L"无法定位程序所在目录，启动失败。");
        return 1;
    }
    join_path(g_py, g_base, L"runtime\\python\\python.exe");
    if (GetFileAttributesW(g_py) == INVALID_FILE_ATTRIBUTES) {
        show_err(L"便携包不完整：缺少 runtime\\python\\python.exe。\n"
                 L"请重新解压完整的压缩包后再启动。");
        return 1;
    }

    /* 双击两次时串行化：后一个实例等前一个把服务拉起即可，不再重复起进程 */
    HANDLE mutex = CreateMutexW(NULL, FALSE, L"Local\\VideoWorkbenchLauncher");
    BOOL have_lock = TRUE;
    if (mutex) {
        have_lock = (WaitForSingleObject(mutex, 0) == WAIT_OBJECT_0);
    }

    BOOL ours = FALSE;
    BOOL responded = probe_api(&ours);

    if (!have_lock) {
        /* 另一个启动器正在处理：等它把服务拉起来，然后直接开页面 */
        if (responded && ours) {
            open_browser();
        } else if (wait_ready(NULL, READY_TIMEOUT_MS, NULL) == 1) {
            open_browser();
        }
        CloseHandle(mutex);
        return 0;
    }

    /* 已在本机运行：不重复起进程，直接开浏览器 */
    if (responded && ours) {
        open_browser();
        ReleaseMutex(mutex);
        CloseHandle(mutex);
        return 0;
    }
    /* 端口被别的程序占：不要盲目再起一个（起也绑不上），提示后退出 */
    if (responded) {
        show_err(L"端口 8770 已被其他程序占用，无法启动工作台。\n"
                 L"请先关闭占用该端口的程序后重试。");
        ReleaseMutex(mutex);
        CloseHandle(mutex);
        return 1;
    }

    SetEnvironmentVariableW(L"SAU_SOLO", L"1");
    SetEnvironmentVariableW(L"SAU_HOST", L"127.0.0.1");
    SetEnvironmentVariableW(L"SAU_PORT", L"8770");
    set_env_join(L"PLAYWRIGHT_BROWSERS_PATH", L"browsers");
    set_env_join(L"SAU_BILIUP_BINARY", L"tools\\biliup\\biliup.exe");
    SetEnvironmentVariableW(L"SAU_PYTHON", g_py);
    set_env_join(L"PYTHONPATH", L"runtime\\site-packages");
    SetCurrentDirectoryW(g_base);

    wchar_t cmdline[MAX_PATH * 3];
    wsprintfW(cmdline, L"\"%s\" -X utf8 -m internal_console.run 127.0.0.1 8770", g_py);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(g_py, cmdline, NULL, NULL, FALSE, CREATE_NO_WINDOW,
                        NULL, g_base, &si, &pi)) {
        wchar_t msg[512];
        wsprintfW(msg, L"无法启动工作台（错误码 %lu）。\n"
                       L"可尝试双击 start_console.bat 查看详细报错。",
                  GetLastError());
        show_err(msg);
        ReleaseMutex(mutex);
        CloseHandle(mutex);
        return 1;
    }

    DWORD exit_code = 0;
    int ready = wait_ready(pi.hProcess, READY_TIMEOUT_MS, &exit_code);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);

    if (ready == 1) {
        open_browser();
    } else if (ready < 0) {
        wchar_t msg[512];
        wsprintfW(msg, L"工作台进程启动后立即退出（退出码 %lu）。\n"
                       L"请双击 start_console.bat 查看具体报错。", exit_code);
        show_err(msg);
    } else {
        MessageBoxW(NULL,
                    L"工作台启动较慢或失败。请稍候在浏览器手动打开：\n"
                    L"http://127.0.0.1:8770",
                    L"视频发布工作台", MB_OK | MB_ICONWARNING);
    }

    ReleaseMutex(mutex);
    CloseHandle(mutex);
    return 0;
}

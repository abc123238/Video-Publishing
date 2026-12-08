/* 视频发布工作台 · 停止器
 *
 * 找到本机 127.0.0.1:8770 的监听进程，确认它确实是本包 runtime\python 起的，
 * 再用 taskkill /F /T 连同浏览器子进程一起结束，避免误杀占用同端口的其他程序。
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
#include <winsock2.h>
#include <windows.h>
#include <iphlpapi.h>
#include <wchar.h>

#define APP_PORT 8770

static wchar_t g_base[MAX_PATH];

static void join_path(wchar_t *out, const wchar_t *base, const wchar_t *rel) {
    lstrcpyW(out, base);
    lstrcatW(out, L"\\");
    lstrcatW(out, rel);
}

static BOOL dir_of_exe(wchar_t *out) {
    DWORD n = GetModuleFileNameW(NULL, out, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return FALSE;
    wchar_t *p = wcsrchr(out, L'\\');
    if (!p) return FALSE;
    *p = 0;
    return TRUE;
}

static DWORD find_listener_pid(DWORD port) {
    DWORD size = 0;
    GetExtendedTcpTable(NULL, &size, FALSE, AF_INET,
                        TCP_TABLE_OWNER_PID_LISTENER, 0);
    if (size == 0) return 0;

    MIB_TCPTABLE_OWNER_PID *table = (MIB_TCPTABLE_OWNER_PID *)malloc(size);
    if (!table) return 0;

    DWORD pid = 0;
    DWORD rc = GetExtendedTcpTable(table, &size, FALSE, AF_INET,
                                   TCP_TABLE_OWNER_PID_LISTENER, 0);
    if (rc == NO_ERROR) {
        for (DWORD i = 0; i < table->dwNumEntries; i++) {
            MIB_TCPROW_OWNER_PID *row = &table->table[i];
            if (ntohs((u_short)row->dwLocalPort) == (u_short)port &&
                row->dwLocalAddr == htonl(INADDR_LOOPBACK)) {
                pid = row->dwOwningPid;
                break;
            }
        }
    }
    free(table);
    return pid;
}

static BOOL query_image(DWORD pid, wchar_t *out, DWORD cap) {
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return FALSE;
    DWORD n = cap;
    BOOL ok = QueryFullProcessImageNameW(h, 0, out, &n);
    CloseHandle(h);
    return ok;
}

static BOOL under_runtime(const wchar_t *path) {
    wchar_t prefix[MAX_PATH * 2];
    join_path(prefix, g_base, L"runtime\\python\\");
    size_t plen = wcslen(prefix);
    return _wcsnicmp(path, prefix, plen) == 0;
}

static BOOL run_taskkill(DWORD pid) {
    wchar_t cmd[128];
    wsprintfW(cmd, L"taskkill /F /T /PID %lu", pid);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(NULL, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW,
                        NULL, NULL, &si, &pi)) {
        return FALSE;
    }
    WaitForSingleObject(pi.hProcess, 10000);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return code == 0;
}

int WINAPI wWinMain(HINSTANCE hi, HINSTANCE hp, PWSTR cmd, int show) {
    (void)hi; (void)hp; (void)cmd; (void)show;

    if (!dir_of_exe(g_base)) {
        MessageBoxW(NULL, L"无法定位程序所在目录。", L"视频发布工作台",
                    MB_OK | MB_ICONERROR);
        return 1;
    }

    DWORD pid = find_listener_pid(APP_PORT);
    if (pid == 0) {
        MessageBoxW(NULL, L"未发现正在运行的工作台（端口 8770 空闲）。",
                    L"视频发布工作台", MB_OK | MB_ICONINFORMATION);
        return 0;
    }

    wchar_t img[MAX_PATH];
    img[0] = 0;
    if (!query_image(pid, img, MAX_PATH) || !under_runtime(img)) {
        wchar_t msg[800];
        wsprintfW(msg,
                  L"端口 8770 被其他程序占用，未结束它：\n%s\n\n"
                  L"请确认后再手动处理。",
                  img[0] ? img : L"(无法读取进程路径)");
        MessageBoxW(NULL, msg, L"视频发布工作台", MB_OK | MB_ICONWARNING);
        return 1;
    }

    if (!run_taskkill(pid)) {
        MessageBoxW(NULL, L"结束工作台进程失败，请稍后重试。",
                    L"视频发布工作台", MB_OK | MB_ICONERROR);
        return 1;
    }

    MessageBoxW(NULL, L"已停止工作台。", L"视频发布工作台",
                MB_OK | MB_ICONINFORMATION);
    return 0;
}

/*
 * Native lightweight Python 3.12 host for Vagus (in-process python312.dll).
 * Gives Vagus its own EXE name, icon, Task Manager entry, and taskbar identity
 * while running live .py source files directly from the same directory.
 */
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <shobjidl.h>
#include <stdlib.h>
#include <wchar.h>

typedef void (*PySetHomeFn)(const wchar_t *);
typedef int (*PyMainFn)(int, wchar_t **);

static void show_error(const wchar_t *msg) {
    MessageBoxW(NULL, msg, L"Vagus", MB_OK | MB_ICONERROR);
}

static int file_exists(const wchar_t *path) {
    DWORD attr = GetFileAttributesW(path);
    return attr != INVALID_FILE_ATTRIBUTES && !(attr & FILE_ATTRIBUTE_DIRECTORY);
}

static int dir_exists(const wchar_t *path) {
    DWORD attr = GetFileAttributesW(path);
    return attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY);
}

static int find_python_home(const wchar_t *app_dir, wchar_t *out, DWORD cap, int *is_bundled) {
    wchar_t dll[MAX_PATH];
    if (is_bundled) *is_bundled = 0;

    /* 0. Self-contained portable runtime beside Vagus.exe */
    if (app_dir && app_dir[0]) {
        wchar_t bundled[MAX_PATH];
        if (swprintf_s(bundled, MAX_PATH, L"%s\\python", app_dir) > 0
                && dir_exists(bundled)
                && swprintf_s(dll, MAX_PATH, L"%s\\python312.dll", bundled) > 0
                && file_exists(dll)) {
            wcsncpy_s(out, cap, bundled, _TRUNCATE);
            if (is_bundled) *is_bundled = 1;
            return 1;
        }
    }

    /* 1. Standard system install path used on this machine */
    const wchar_t *fallback = L"C:\\Program Files\\Python312";
    if (swprintf_s(dll, MAX_PATH, L"%s\\python312.dll", fallback) > 0 && file_exists(dll)) {
        wcsncpy_s(out, cap, fallback, _TRUNCATE);
        return 1;
    }

    /* 2. Registry lookup (HKCU then HKLM) */
    const HKEY roots[2] = { HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE };
    const wchar_t *subkey = L"Software\\Python\\PythonCore\\3.12\\InstallPath";
    for (int i = 0; i < 2; ++i) {
        HKEY hk = NULL;
        if (RegOpenKeyExW(roots[i], subkey, 0, KEY_READ, &hk) == ERROR_SUCCESS) {
            DWORD type = 0;
            DWORD bytes = cap * sizeof(wchar_t);
            LONG rc = RegQueryValueExW(hk, NULL, NULL, &type, (LPBYTE)out, &bytes);
            RegCloseKey(hk);
            if (rc == ERROR_SUCCESS && (type == REG_SZ || type == REG_EXPAND_SZ) && out[0]) {
                size_t len = wcslen(out);
                while (len > 0 && (out[len - 1] == L'\\' || out[len - 1] == L'/')) {
                    out[--len] = L'\0';
                }
                if (swprintf_s(dll, MAX_PATH, L"%s\\python312.dll", out) > 0 && file_exists(dll)) {
                    return 1;
                }
            }
        }
    }
    return 0;
}

static void prepend_path(const wchar_t *dir1, const wchar_t *dir2) {
    DWORD needed = GetEnvironmentVariableW(L"PATH", NULL, 0);
    size_t extra = wcslen(dir1) + wcslen(dir2) + 8;
    size_t total = (size_t)needed + extra + 1;
    wchar_t *buf = (wchar_t *)calloc(total, sizeof(wchar_t));
    if (!buf) return;
    swprintf_s(buf, total, L"%s;%s;", dir1, dir2);
    if (needed > 0) {
        size_t off = wcslen(buf);
        GetEnvironmentVariableW(L"PATH", buf + off, needed + 1);
    }
    SetEnvironmentVariableW(L"PATH", buf);
    free(buf);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR lpCmdLine, int nShow) {
    (void)hInst; (void)hPrev; (void)lpCmdLine; (void)nShow;

    /* Claim taskbar identity before any window or toolkit initializes. */
    SetCurrentProcessExplicitAppUserModelID(L"Vagus.ControlCenter");

    wchar_t exe_path[MAX_PATH] = {0};
    DWORD n = GetModuleFileNameW(NULL, exe_path, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) {
        show_error(L"无法获取 Vagus.exe 路径。");
        return 1;
    }

    wchar_t app_dir[MAX_PATH] = {0};
    wcsncpy_s(app_dir, MAX_PATH, exe_path, _TRUNCATE);
    wchar_t *slash = wcsrchr(app_dir, L'\\');
    if (slash) *slash = L'\0';
    SetCurrentDirectoryW(app_dir);

    wchar_t script_path[MAX_PATH] = {0};
    swprintf_s(script_path, MAX_PATH, L"%s\\eco_boot_panel.py", app_dir);
    if (!file_exists(script_path)) {
        show_error(L"未找到 eco_boot_panel.py，请确认 Vagus.exe 位于程序根目录。");
        return 1;
    }

    wchar_t py_home[MAX_PATH] = {0};
    int is_bundled = 0;
    if (!find_python_home(app_dir, py_home, MAX_PATH, &is_bundled)) {
        show_error(L"未找到 Python 3.12（python312.dll）。");
        return 1;
    }

    if (is_bundled) {
        SetEnvironmentVariableW(L"PYTHONHOME", py_home);
        SetEnvironmentVariableW(L"PYTHONNOUSERSITE", L"1");
        SetEnvironmentVariableW(L"PYTHONDONTWRITEBYTECODE", L"1");
        SetEnvironmentVariableW(L"PYTHONPATH", NULL);
        wchar_t tcl_dir[MAX_PATH] = {0};
        wchar_t tk_dir[MAX_PATH] = {0};
        if (swprintf_s(tcl_dir, MAX_PATH, L"%s\\tcl\\tcl8.6", py_home) > 0 && dir_exists(tcl_dir)) {
            SetEnvironmentVariableW(L"TCL_LIBRARY", tcl_dir);
        }
        if (swprintf_s(tk_dir, MAX_PATH, L"%s\\tcl\\tk8.6", py_home) > 0 && dir_exists(tk_dir)) {
            SetEnvironmentVariableW(L"TK_LIBRARY", tk_dir);
        }
    }

    wchar_t py_dlls[MAX_PATH] = {0};
    wchar_t dll_path[MAX_PATH] = {0};
    swprintf_s(py_dlls, MAX_PATH, L"%s\\DLLs", py_home);
    swprintf_s(dll_path, MAX_PATH, L"%s\\python312.dll", py_home);
    prepend_path(py_home, py_dlls);

    HMODULE py = LoadLibraryW(dll_path);
    if (!py) {
        show_error(L"无法加载 python312.dll。");
        return 1;
    }

    PySetHomeFn pPySetHome = (PySetHomeFn)GetProcAddress(py, "Py_SetPythonHome");
    PyMainFn pPyMain = (PyMainFn)GetProcAddress(py, "Py_Main");
    if (!pPySetHome || !pPyMain) {
        show_error(L"python312.dll 缺少必要入口函数。");
        FreeLibrary(py);
        return 1;
    }

    /* Build argv: [Vagus.exe, (-B, -s when bundled), eco_boot_panel.py, ...forwarded flags] */
    int raw_argc = 0;
    wchar_t **raw_argv = CommandLineToArgvW(GetCommandLineW(), &raw_argc);
    int fwd_count = (raw_argv && raw_argc > 1) ? (raw_argc - 1) : 0;
    int py_flags = is_bundled ? 2 : 0;
    int py_argc = 2 + py_flags + fwd_count;
    wchar_t **py_argv = (wchar_t **)calloc((size_t)py_argc + 1, sizeof(wchar_t *));
    if (!py_argv) {
        if (raw_argv) LocalFree(raw_argv);
        FreeLibrary(py);
        return 1;
    }
    int argi = 0;
    py_argv[argi++] = exe_path;
    if (is_bundled) {
        py_argv[argi++] = L"-B";
        py_argv[argi++] = L"-s";
    }
    py_argv[argi++] = script_path;
    for (int i = 0; i < fwd_count; ++i) {
        py_argv[argi++] = raw_argv[1 + i];
    }

    pPySetHome(py_home);
    int rc = pPyMain(py_argc, py_argv);

    free(py_argv);
    if (raw_argv) LocalFree(raw_argv);
    FreeLibrary(py);
    return rc;
}

"""Single-instance guard and startup errors for the windowed Python entry."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
from pathlib import Path
import time
import traceback
import sys


def _tray_executable():
    """Identify the existing core, which can belong to a different install."""
    from desktop_presence import TRAY_CLASS, TRAY_TITLE
    user, kernel = C.WinDLL('user32'), C.WinDLL('kernel32')
    user.FindWindowW.argtypes, user.FindWindowW.restype = [W.LPCWSTR, W.LPCWSTR], W.HWND
    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    hwnd = user.FindWindowW(TRAY_CLASS, TRAY_TITLE)
    pid = W.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(hwnd, C.byref(pid)):
        return None
    handle = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buf = C.create_unicode_buffer(32768)
        size = W.DWORD(len(buf))
        if kernel.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
            return Path(buf.value)
    finally:
        kernel.CloseHandle(handle)


def _different_install(owner, requested):
    return (owner is not None and owner.name.lower() == requested.name.lower() == 'vagus.exe'
            and owner != requested)


@contextmanager
def single_instance(wait_seconds=0.0):
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = [C.c_void_p, W.BOOL, W.LPCWSTR]
    kernel.CreateMutexW.restype = W.HANDLE
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        C.set_last_error(0)
        handle = kernel.CreateMutexW(None, False, r'Local\SO6110Eco.Desktop')
        error = C.get_last_error()
        if not handle:
            raise C.WinError(error)
        if error != 183 or time.monotonic() >= deadline:
            break
        kernel.CloseHandle(handle)
        time.sleep(0.1)
    try:
        yield error != 183
    finally:
        kernel.CloseHandle(handle)


def run(main):
    user = C.WinDLL('user32')
    user.MessageBoxW.argtypes = [W.HWND, W.LPCWSTR, W.LPCWSTR, W.UINT]
    user.MessageBoxW.restype = C.c_int
    try:
        wait = 4.0 if '--restart' in sys.argv[1:] else 0.0
        with single_instance(wait_seconds=wait) as first:
            if first:
                main()
            else:
                if '--autostart' in sys.argv[1:]:
                    return
                owner = _tray_executable()
                requested = Path(sys.executable)
                if _different_install(owner, requested):
                    user.MessageBoxW(None,
                        f'正在运行另一份 Vagus：\n{owner}\n\n本次打开的是：\n{requested}\n\n'
                        '请先在原窗口完成独显恢复，再从托盘退出原程序，随后重新打开本程序。',
                        'Vagus · 启动目录不同', 0x30)
                    return
                from desktop_presence import activate_existing
                if not activate_existing():
                    user.MessageBoxW(None, 'Vagus 已在运行，请在右下角托盘打开已有窗口。', 'Vagus', 0x40)
    except Exception as error:
        log = Path(__file__).resolve().parent / 'panel_runs/startup_error.log'
        try:
            log.parent.mkdir(exist_ok=True)
            log.write_text(traceback.format_exc(), encoding='utf-8')
        except OSError:
            pass
        user.MessageBoxW(None, f'程序未能启动：{error}\n\n诊断记录：{log}', 'Vagus', 0x10)

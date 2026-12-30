"""Single-instance guard and startup errors for the windowed Python entry."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
from pathlib import Path
import time
import traceback
import sys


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

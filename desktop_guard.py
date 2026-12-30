"""Observe the Windows desktop across runtime dGPU switches."""
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import time


# No shell host may be closed to release a GPU context.
BACKGROUND_EXPLORER_HOSTS = frozenset()
_WM_NULL = 0
_SMTO_FLAGS = 0x0001 | 0x0002 | 0x0020  # BLOCK | ABORTIFHUNG | ERRORONEXIT
_PING_TIMEOUT_MS = 100


def _user32():
    user = C.WinDLL('user32', use_last_error=True)
    user.GetShellWindow.argtypes = []
    user.GetShellWindow.restype = W.HWND
    user.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
    user.FindWindowW.restype = W.HWND
    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.GetWindowThreadProcessId.restype = W.DWORD
    user.SendMessageTimeoutW.argtypes = [
        W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)]
    user.SendMessageTimeoutW.restype = C.c_ssize_t
    return user


def shell_snapshot():
    """Read window ownership and responsiveness without changing desktop state."""
    result = {
        'alive': False, 'pid': 0, 'shell_pid': 0, 'tray_pid': 0,
        'shell_present': False, 'tray_present': False,
        'shell_responding': False, 'tray_responding': False,
    }
    try:
        user = _user32()
        windows = {'shell': user.GetShellWindow(), 'tray': user.FindWindowW('Shell_TrayWnd', None)}
        for name, hwnd in windows.items():
            if not hwnd:
                continue
            result[name + '_present'] = True
            owner = W.DWORD()
            if user.GetWindowThreadProcessId(hwnd, C.byref(owner)) and owner.value:
                result[name + '_pid'] = owner.value
                result[name + '_responding'] = bool(user.SendMessageTimeoutW(
                    hwnd, _WM_NULL, 0, 0, _SMTO_FLAGS, _PING_TIMEOUT_MS, None))
        if result['shell_pid'] and result['shell_pid'] == result['tray_pid']:
            result['pid'] = result['shell_pid']
            result['alive'] = result['shell_responding'] and result['tray_responding']
    except (AttributeError, OSError, C.ArgumentError) as exc:
        result['error'] = str(exc)
    return result


def _launch_explorer():
    exe = Path(os.environ.get('SystemRoot') or r'C:\Windows') / 'explorer.exe'
    shell = C.WinDLL('shell32', use_last_error=True)
    shell.ShellExecuteW.argtypes = [W.HWND, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_int]
    shell.ShellExecuteW.restype = W.HINSTANCE
    res = shell.ShellExecuteW(None, 'open', str(exe), None, str(exe.parent), 1)
    return int(res or 0) > 32


def _missing(snapshot):
    # A failed probe or an unresponsive window is not evidence of shell exit.
    return ('error' not in snapshot and snapshot.get('shell_present') is False
            and snapshot.get('tray_present') is False)


@contextmanager
def guard_desktop(sleep=time.sleep):
    """Observe Explorer continuity. Only relaunch once after confirmed loss of both windows."""
    before = shell_snapshot()
    status = {'had_shell': before['alive'], 'before': before,
              'relaunched': False, 'alive': before['alive']}
    try:
        yield status
    finally:
        after = shell_snapshot()
        if before['alive'] and not after['alive']:
            # Give Windows time to complete a transient display transition.
            missing = _missing(after)
            for _ in range(4):
                sleep(0.15)
                after = shell_snapshot()
                missing = missing and _missing(after)
                if after['alive']:
                    break
            if missing:
                try:
                    status['relaunched'] = _launch_explorer()
                except (AttributeError, OSError, C.ArgumentError) as exc:
                    status['relaunch_error'] = str(exc)
                if status['relaunched']:
                    for _ in range(25):
                        sleep(0.2)
                        after = shell_snapshot()
                        if after['alive']:
                            break
        status.update(after=after, alive=after['alive'],
                      same_pid=bool(before['pid'] and before['pid'] == after['pid']))

"""Lightweight Windows RAM release & cold working-set trimmer.

Uses only documented Win32/NT APIs (GlobalMemoryStatusEx, K32EmptyWorkingSet,
NtSetSystemInformation(SystemMemoryListInformation)). Zero kernel drivers, zero
polling, zero process termination. Always skips critical processes, system
display/audio hosts, SO6110 itself, and (in standard mode) the active
foreground window process so games/browsers do not stutter.
"""
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import ntpath
import os
import threading

_LOCK = threading.Lock()
_SYSTEM_MEMORY_LIST_INFO = 80
_MEM_EMPTY_WORKING_SETS = 2
_MEM_FLUSH_MODIFIED_LIST = 3
_MEM_PURGE_STANDBY_LIST = 4
_MEM_PURGE_LOW_PRIORITY_STANDBY = 5

PROTECTED_EXES = frozenset({
    'system', 'registry', 'smss.exe', 'csrss.exe', 'wininit.exe',
    'winlogon.exe', 'services.exe', 'lsass.exe', 'dwm.exe',
    'audiodg.exe', 'fontdrvhost.exe', 'sihost.exe', 'explorer.exe',
    'ctfmon.exe', 'msmpeng.exe', 'nissrv.exe', 'memory compression',
})


class _MemoryStatusEx(C.Structure):
    _fields_ = [
        ('dwLength', W.DWORD),
        ('dwMemoryLoad', W.DWORD),
        ('ullTotalPhys', C.c_uint64),
        ('ullAvailPhys', C.c_uint64),
        ('ullTotalPageFile', C.c_uint64),
        ('ullAvailPageFile', C.c_uint64),
        ('ullTotalVirtual', C.c_uint64),
        ('ullAvailVirtual', C.c_uint64),
        ('ullAvailExtendedVirtual', C.c_uint64),
    ]


def memory_status():
    """Instant physical RAM reading (~2 µs, zero driver overhead)."""
    if os.name != 'nt':
        return {'available': False, 'total_mb': 0, 'used_mb': 0, 'available_mb': 0, 'percent': 0}
    status = _MemoryStatusEx()
    status.dwLength = C.sizeof(_MemoryStatusEx)
    k = C.WinDLL('kernel32', use_last_error=True)
    k.GlobalMemoryStatusEx.argtypes = [C.POINTER(_MemoryStatusEx)]
    k.GlobalMemoryStatusEx.restype = W.BOOL
    if not k.GlobalMemoryStatusEx(C.byref(status)):
        raise C.WinError(C.get_last_error())
    total_mb = status.ullTotalPhys // (1024 * 1024)
    avail_mb = status.ullAvailPhys // (1024 * 1024)
    used_mb = max(0, total_mb - avail_mb)
    return {
        'available': True,
        'total_mb': int(total_mb),
        'used_mb': int(used_mb),
        'available_mb': int(avail_mb),
        'percent': int(status.dwMemoryLoad),
    }


def _foreground_pid():
    if os.name != 'nt':
        return 0
    try:
        user = C.WinDLL('user32', use_last_error=True)
        user.GetForegroundWindow.argtypes, user.GetForegroundWindow.restype = [], W.HWND
        user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
        user.GetWindowThreadProcessId.restype = W.DWORD
        hwnd = user.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = W.DWORD()
        user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


@contextmanager
def _enable_privilege(name):
    """Temporarily enable one token privilege; always restore its previous state."""
    if os.name != 'nt':
        yield False
        return
    k = C.WinDLL('kernel32', use_last_error=True)
    adv = C.WinDLL('advapi32', use_last_error=True)

    class LUID(C.Structure):
        _fields_ = [('LowPart', W.DWORD), ('HighPart', W.LONG)]

    class LA(C.Structure):
        _fields_ = [('Luid', LUID), ('Attributes', W.DWORD)]

    class TP(C.Structure):
        _fields_ = [('PrivilegeCount', W.DWORD), ('Privileges', LA * 1)]

    k.GetCurrentProcess.argtypes, k.GetCurrentProcess.restype = [], W.HANDLE
    k.CloseHandle.argtypes, k.CloseHandle.restype = [W.HANDLE], W.BOOL
    adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
    adv.OpenProcessToken.restype = W.BOOL
    adv.LookupPrivilegeValueW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.POINTER(LUID)]
    adv.LookupPrivilegeValueW.restype = W.BOOL
    adv.AdjustTokenPrivileges.argtypes = [
        W.HANDLE, W.BOOL, C.POINTER(TP), W.DWORD, C.POINTER(TP), C.POINTER(W.DWORD)]
    adv.AdjustTokenPrivileges.restype = W.BOOL

    token = W.HANDLE()
    previous = TP()
    changed = False
    try:
        if adv.OpenProcessToken(k.GetCurrentProcess(), 0x28, C.byref(token)):
            req = TP()
            req.PrivilegeCount = 1
            req.Privileges[0].Attributes = 2  # SE_PRIVILEGE_ENABLED
            if adv.LookupPrivilegeValueW(None, name, C.byref(req.Privileges[0].Luid)):
                ret = W.DWORD()
                C.set_last_error(0)
                ok = adv.AdjustTokenPrivileges(
                    token, False, C.byref(req), C.sizeof(previous), C.byref(previous), C.byref(ret))
                changed = bool(ok and C.get_last_error() == 0)
        yield changed
    finally:
        if changed:
            adv.AdjustTokenPrivileges(token, False, C.byref(previous), 0, None, None)
        if token:
            k.CloseHandle(token)


_LAST_FOREGROUND = {'pid': 0}


def _idle_candidates(skip_pids):
    try:
        import background_cleanup
        result = background_cleanup.scan()
        rows = result.get('processes') or []
    except Exception:
        return set()
    pids = set()
    for row in rows:
        pid = row.get('pid')
        if (row.get('recommended') and not row.get('visible')
                and row.get('identity_complete') and isinstance(pid, int)
                and pid not in skip_pids):
            pids.add(pid)
    return pids


def _trim_process_working_sets(skip_pids, candidate_pids=None):
    if candidate_pids is not None:
        if not candidate_pids:
            return 0
        pid_list = [int(pid) for pid in candidate_pids if int(pid) not in skip_pids and int(pid) > 4]
        if not pid_list:
            return 0
    k = C.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    k.IsProcessCritical.argtypes, k.IsProcessCritical.restype = [W.HANDLE, C.POINTER(W.BOOL)], W.BOOL
    k.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
    k.QueryFullProcessImageNameW.restype = W.BOOL
    k.SetProcessWorkingSetSizeEx.argtypes = [W.HANDLE, C.c_size_t, C.c_size_t, W.DWORD]
    k.SetProcessWorkingSetSizeEx.restype = W.BOOL
    k.CloseHandle.argtypes, k.CloseHandle.restype = [W.HANDLE], W.BOOL

    # K32EmptyWorkingSet lives in kernel32 on Windows 7+; fallback to SetProcessWorkingSetSizeEx(-1, -1, 0).
    empty_ws = getattr(k, 'K32EmptyWorkingSet', None)
    if empty_ws is not None:
        empty_ws.argtypes, empty_ws.restype = [W.HANDLE], W.BOOL

    if candidate_pids is None:
        pids = (W.DWORD * 4096)()
        needed = W.DWORD()
        enum_fn = k.K32EnumProcesses
        enum_fn.argtypes = [C.POINTER(W.DWORD), W.DWORD, C.POINTER(W.DWORD)]
        enum_fn.restype = W.BOOL
        if not enum_fn(pids, C.sizeof(pids), C.byref(needed)):
            return 0
        count = min(len(pids), needed.value // C.sizeof(W.DWORD))
        pid_list = [int(pids[idx]) for idx in range(count)]
    trimmed = 0
    access = 0x0100 | 0x0400 | 0x1000  # SET_QUOTA | QUERY_INFO | QUERY_LIMITED_INFO
    # Fallback access without legacy QUERY_INFO for newer restricted processes.
    fallback_access = 0x0100 | 0x1000
    buf = C.create_unicode_buffer(1024)
    for pid in pid_list:
        if pid <= 4 or pid in skip_pids:
            continue
        handle = k.OpenProcess(access, False, pid) or k.OpenProcess(fallback_access, False, pid)
        if not handle:
            continue
        try:
            critical = W.BOOL()
            if not k.IsProcessCritical(handle, C.byref(critical)) or critical.value:
                continue
            size = W.DWORD(len(buf))
            if k.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                if ntpath.basename(buf.value).lower() in PROTECTED_EXES:
                    continue
            if empty_ws is not None:
                ok = bool(empty_ws(handle))
            else:
                ok = bool(k.SetProcessWorkingSetSizeEx(handle, C.c_size_t(-1), C.c_size_t(-1), 0))
            if ok:
                trimmed += 1
        finally:
            k.CloseHandle(handle)
    return trimmed


def _nt_memory_list_command(ntdll, command):
    value = C.c_int(command)
    status = ntdll.NtSetSystemInformation(
        _SYSTEM_MEMORY_LIST_INFO, C.byref(value), C.sizeof(value)) & 0xFFFFFFFF
    return status == 0


def release_memory(mode='standard', skip_pids=()):
    """Standard trims only confirmed idle candidates; deep also uses system lists."""
    if mode not in ('standard', 'deep'):
        raise ValueError('不支持的内存释放模式。')
    if os.name != 'nt':
        return {'available': False, 'freed_mb': 0, 'trimmed_processes': 0,
                'summary': '仅 Windows 支持内存释放。'}
    with _LOCK:
        before = memory_status()
        own = {int(p) for p in skip_pids if isinstance(p, int) and p > 0}
        skip = {os.getpid()} | own
        fg = _foreground_pid()
        if fg > 4:
            skip.add(fg)
            if fg not in own and fg != os.getpid():
                _LAST_FOREGROUND['pid'] = fg
        if _LAST_FOREGROUND['pid'] > 4:
            skip.add(_LAST_FOREGROUND['pid'])
        system_steps = []
        trimmed = 0
        if mode == 'standard':
            candidates = _idle_candidates(skip)
            trimmed = _trim_process_working_sets(skip, candidates) if candidates else 0
        else:
            ntdll = C.WinDLL('ntdll', use_last_error=True)
            ntdll.NtSetSystemInformation.argtypes = [W.ULONG, C.c_void_p, W.ULONG]
            ntdll.NtSetSystemInformation.restype = C.c_int32
            with _enable_privilege('SeProfileSingleProcessPrivilege') as granted:
                if granted:
                    if _nt_memory_list_command(ntdll, _MEM_EMPTY_WORKING_SETS):
                        system_steps.append('系统工作集')
                    if _nt_memory_list_command(ntdll, _MEM_FLUSH_MODIFIED_LIST):
                        system_steps.append('修改页列表')
                    if _nt_memory_list_command(ntdll, _MEM_PURGE_STANDBY_LIST):
                        system_steps.append('备用缓存')
            if not system_steps:
                trimmed = _trim_process_working_sets(skip)
        after = memory_status()
        freed_mb = max(0, before['used_mb'] - after['used_mb'])
        label = '深度整理' if mode == 'deep' else '标准整理'
        parts = [f'{label}完成：可用内存变化 {freed_mb} MB']
        if mode == 'deep':
            if trimmed:
                parts.append(f'整理了 {trimmed} 个进程')
            elif system_steps:
                parts.append('系统级整理成功，已跳过重复逐进程整理')
            else:
                parts.append('系统级整理未执行，未整理进程')
            parts.append('深度整理可能短时增加磁盘活动和应用恢复延迟')
        else:
            parts.append(f'整理了 {trimmed} 个候选后台进程')
            parts.append('未刷新系统修改页或清理备用缓存')
        if system_steps:
            parts.append('系统步骤：' + ' / '.join(system_steps))
        parts.append(f'当前可用 {after["available_mb"] / 1024:.1f} GB（{after["percent"]}% 已用）')
        return {
            'available': True,
            'mode': mode,
            'before': before,
            'after': after,
            'freed_mb': freed_mb,
            'trimmed_processes': trimmed,
            'system_steps': system_steps,
            'admin_cache_cleaned': bool(system_steps),
            'summary': ' · '.join(parts),
        }

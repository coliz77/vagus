"""Identify Windows display-session GPU contexts without terminating them.

The session's real System32 csrss.exe/dwm.exe are handed to normal Windows
PnP handling. Names or remembered PIDs alone never authorize this exception.
Read-only NT queries work when a protected process denies OpenProcess; two
process snapshots bracket the image query and compare creation time/session.
An optional limited-query handle pins and cross-checks identity when allowed.

No debug privilege, protected-process workaround, driver or process mutation.
NtQuerySystemInformation classes are checked at runtime and fail closed.
ABI: Microsoft winternl.h and System Informer's phnt/ntexapi.h.
"""
from contextlib import contextmanager, ExitStack
import ctypes as C
import ntpath
import os

U32 = C.c_uint32
U64 = C.c_uint64
HANDLE = C.c_void_p
_SYSTEM32_NAMES = (
    'csrss.exe', 'dwm.exe', 'sihost.exe', 'shellhost.exe', 'ctfmon.exe',
    'fontdrvhost.exe', 'applicationframehost.exe', 'runtimebroker.exe',
    'dllhost.exe', 'svchost.exe', 'wudfhost.exe', 'taskhostw.exe',
    'backgroundtaskhost.exe', 'securityhealthsystray.exe', 'smartscreen.exe',
    'conhost.exe',
)
_WINDOWS_ROOT_NAMES = {
    'explorer.exe': 'explorer.exe',
    'systemsettings.exe': r'immersivecontrolpanel\systemsettings.exe',
}
_SYSTEMAPPS_NAMES = frozenset({
    'shellexperiencehost.exe', 'startmenuexperiencehost.exe',
    'searchhost.exe', 'searchapp.exe', 'textinputhost.exe',
    'lockapp.exe', 'crossdeviceresume.exe', 'clicktodo.exe',
    'aixhost.exe', 'useroobebroker.exe',
})
_NAMES = _SYSTEM32_NAMES + tuple(_WINDOWS_ROOT_NAMES) + tuple(_SYSTEMAPPS_NAMES)
_MISMATCH = 0xC0000004
_MAX_BUFFER = 16 * 1024 * 1024


class UnicodeString(C.Structure):
    _fields_ = [('length', C.c_uint16), ('maximum_length', C.c_uint16), ('buffer', HANDLE)]


class ProcessIdInfo(C.Structure):
    _fields_ = [('pid', HANDLE), ('image', UnicodeString)]


class ProcessPrefix(C.Structure):
    _fields_ = [('next_offset', U32), ('threads', U32), ('working_private', U64),
                ('hard_faults', U32), ('peak_threads', U32), ('cycles', U64),
                ('created', U64), ('user_time', U64), ('kernel_time', U64),
                ('image', UnicodeString), ('priority', C.c_int32), ('pid', HANDLE),
                ('parent', HANDLE), ('handles', U32), ('session', U32), ('key', C.c_size_t)]


class Windows:
    def __init__(self):
        if C.sizeof(HANDLE) != 8 or ProcessPrefix.pid.offset != 80 or ProcessPrefix.session.offset != 100:
            raise OSError('系统显示进程身份查询仅支持已核对的 x64 ABI。')
        self.query = C.WinDLL('ntdll').NtQuerySystemInformation
        self.query.argtypes = [U32, C.c_void_p, U32, C.POINTER(U32)]
        self.query.restype = C.c_int32
        self.kernel = C.WinDLL('kernel32', use_last_error=True)
        specs = {
            'OpenProcess': ([U32, C.c_int, U32], HANDLE),
            'GetProcessId': ([HANDLE], U32),
            'GetProcessTimes': ([HANDLE, C.POINTER(U64), C.POINTER(U64), C.POINTER(U64), C.POINTER(U64)], C.c_int),
            'CloseHandle': ([HANDLE], C.c_int),
            'ProcessIdToSessionId': ([U32, C.POINTER(U32)], C.c_int),
            'GetSystemDirectoryW': ([C.c_wchar_p, U32], U32),
            'QueryDosDeviceW': ([C.c_wchar_p, C.c_wchar_p, U32], U32),
        }
        for name, (arguments, result) in specs.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result

    def session(self):
        value = U32()
        if not self.kernel.ProcessIdToSessionId(os.getpid(), C.byref(value)):
            raise C.WinError(C.get_last_error())
        return int(value.value)

    def system_paths(self):
        path = C.create_unicode_buffer(32768)
        size = self.kernel.GetSystemDirectoryW(path, len(path))
        if not 0 < size < len(path):
            raise OSError('无法确定 Windows System32 目录。')
        drive, rest = ntpath.splitdrive(path.value)
        if len(drive) != 2 or drive[1] != ':' or not rest.startswith('\\'):
            raise OSError('系统目录不是已支持的本地路径。')
        device = C.create_unicode_buffer(32768)
        if not self.kernel.QueryDosDeviceW(drive, device, len(device)):
            raise C.WinError(C.get_last_error())
        if not device.value.startswith('\\Device\\'):
            raise OSError('系统盘设备路径未确认。')
        base = device.value + rest
        win_base = ntpath.dirname(base.rstrip('\\'))
        mapping = {name: ntpath.normcase(ntpath.join(base, name)) for name in _SYSTEM32_NAMES}
        for name, rel in _WINDOWS_ROOT_NAMES.items():
            mapping[name] = ntpath.normcase(ntpath.join(win_base, rel))
        return mapping

    def processes(self):
        needed = U32()
        status = self.query(5, None, 0, C.byref(needed)) & 0xFFFFFFFF
        if status != _MISMATCH or not 0 < needed.value <= _MAX_BUFFER:
            raise OSError(f'无法读取进程身份快照：NTSTATUS=0x{status:08X}。')
        for _ in range(3):
            allocation = min(_MAX_BUFFER, needed.value + 65536)
            buffer = C.create_string_buffer(allocation)
            status = self.query(5, buffer, len(buffer), C.byref(needed)) & 0xFFFFFFFF
            if status == _MISMATCH and 0 < needed.value <= _MAX_BUFFER:
                continue
            if status != 0 or not 0 < needed.value <= len(buffer):
                raise OSError(f'进程身份快照失败：NTSTATUS=0x{status:08X}。')
            base, count, offset, result = C.addressof(buffer), needed.value, 0, {}
            while True:
                if offset + C.sizeof(ProcessPrefix) > count:
                    raise ValueError('进程身份快照长度无效。')
                row = ProcessPrefix.from_buffer(buffer, offset)
                length, pointer = row.image.length, row.image.buffer or 0
                if length:
                    if (length % 2 or length > row.image.maximum_length or pointer < base or
                            pointer + length > base + count):
                        raise ValueError('进程名称指针越界。')
                    name = C.string_at(pointer, length).decode('utf-16-le', errors='strict')
                else:
                    name = ''
                pid = int(row.pid or 0)
                if pid in result:
                    raise ValueError('进程身份快照含重复 PID。')
                result[pid] = {'image_name': name, 'creation_time': int(row.created),
                               'session_id': int(row.session)}
                step = row.next_offset
                if step == 0:
                    return result
                if step < C.sizeof(ProcessPrefix) or step % 8 or offset + step >= count:
                    raise ValueError('进程身份快照偏移无效。')
                offset += step
        raise OSError('进程身份变化过快，请重新读取。')

    def image_path(self, pid):
        buffer = C.create_unicode_buffer(32768)
        address = C.addressof(buffer)
        value = ProcessIdInfo(pid, UnicodeString(0, 65534, address))
        returned = U32()
        status = self.query(88, C.byref(value), C.sizeof(value), C.byref(returned)) & 0xFFFFFFFF
        length = value.image.length
        if status or value.image.buffer != address or not 0 < length <= 65534 or length % 2:
            raise OSError(f'完整进程路径未确认：NTSTATUS=0x{status:08X}。')
        return C.string_at(address, length).decode('utf-16-le', errors='strict')

    @contextmanager
    def held(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            # PPL and CSRSS may deny opening even a query handle. Stable
            # kernel process snapshots still bracket the full NT path query.
            yield None
            return
        try:
            created, exited, kernel, user = U64(), U64(), U64(), U64()
            if (self.kernel.GetProcessId(handle) != pid or not
                    self.kernel.GetProcessTimes(handle, C.byref(created), C.byref(exited),
                                                C.byref(kernel), C.byref(user))):
                raise OSError('持有句柄的进程身份未确认。')
            yield int(created.value)
        finally:
            self.kernel.CloseHandle(handle)


def classify(rows, native=None):
    """Return {confirmed, unclassified, errors}; no PID/name-only exception."""
    rows = list(rows)
    result = {'confirmed': [], 'unclassified': list(rows), 'errors': []}
    if not any(isinstance(row, dict) and type(row.get('pid')) is int and row['pid'] > 4 for row in rows):
        return result
    try:
        api = native or Windows()
        session, paths, before = api.session(), api.system_paths(), api.processes()
        sample_sys32 = paths.get('csrss.exe') or paths.get('dwm.exe')
        win_root = ntpath.dirname(ntpath.dirname(sample_sys32)).rstrip('\\') if sample_sys32 else None
        systemapps_prefix = (win_root + '\\systemapps\\') if win_root else None
        candidates = {}
        with ExitStack() as stack:
            for row in rows:
                pid = row.get('pid') if isinstance(row, dict) else None
                if type(pid) is not int or pid <= 4 or pid in candidates:
                    continue
                value = before.get(pid) or {}
                name = str(value.get('image_name') or '').lower()
                if (name not in _NAMES or session == 0 or value.get('session_id') != session or
                        not isinstance(value.get('creation_time'), int) or value['creation_time'] <= 0):
                    continue
                try:
                    held_creation = stack.enter_context(api.held(pid))
                    if held_creation is not None and held_creation != value['creation_time']:
                        continue
                    path = api.image_path(pid)
                    norm_path = ntpath.normcase(path)
                    expected = paths.get(name)
                    if expected is None and win_root and name in _WINDOWS_ROOT_NAMES:
                        expected = ntpath.normcase(ntpath.join(win_root, _WINDOWS_ROOT_NAMES[name]))
                    if expected is not None:
                        if norm_path != expected:
                            continue
                    elif name in _SYSTEMAPPS_NAMES and systemapps_prefix:
                        # Inbox SystemApps live at \Windows\SystemApps\<Package>\<exe>
                        if (not norm_path.startswith(systemapps_prefix)
                                or ntpath.basename(norm_path) != name
                                or '\\' not in norm_path[len(systemapps_prefix):]):
                            continue
                    else:
                        continue
                    candidates[pid] = (value, path, name)
                except Exception as exc:
                    result['errors'].append(f'PID {pid}：{exc}')
            after = api.processes() if candidates else {}
            confirmed_ids = set()
            for row in rows:
                pid = row.get('pid') if isinstance(row, dict) else None
                candidate = candidates.get(pid)
                if candidate is None:
                    continue
                first, path, name = candidate
                if after.get(pid) != first:
                    result['errors'].append(f'PID {pid} 身份在查询中变化，未列为系统显示上下文。')
                    continue
                confirmed_ids.add(pid)
                result['confirmed'].append({**row, 'name': name, 'name_known': True, 'name_reason': '',
                    'identity_confirmed': True, 'system_display_context': True,
                    'system_process_path': path, 'session_id': first['session_id'],
                    'creation_time': first['creation_time'], 'non_terminable': True,
                    'handling': 'windows_pnp_no_terminate'})
            result['unclassified'] = [row for row in rows if not isinstance(row, dict) or row.get('pid') not in confirmed_ids]
    except Exception as exc:
        result['errors'].append(str(exc))
    return result


def identify(pid, native=None):
    """Read-only single-PID form used to avoid sending close/kill requests."""
    value = classify([{'pid': pid}], native)
    return value['confirmed'][0] if value['confirmed'] else {
        'pid': pid, 'identity_confirmed': False,
        'reason': '；'.join(value['errors']) or '未确认同会话的标准系统显示进程。'}

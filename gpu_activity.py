"""On-demand, read-only WDDM process-memory diagnostics.

``known`` means both PDH memory arrays were collected and parsed successfully.
``complete`` is ALWAYS False: memory counters do not enumerate every GPU handle,
context, queue, display dependency or in-flight operation. An empty result does
not mean an adapter is safe to power off, asleep, or physically unpowered.

No query survives snapshot(); no timer, GPU rendering device, NVAPI, NVML,
nvidia-smi or process termination is used. PDH still calls the installed Windows
performance provider; this module does not claim that every driver implements
that read without waking hardware.

LUID strings use HIGH_LOW order, e.g. 0x00000000_0x00001234. A (low, high)
tuple accepts the same order as display_paths.py's adapter identity. Supply the
LUID of the intended GPU; omitting it intentionally returns all PDH adapters.
The LUID is an OS adapter identity for this boot, not a persistent PCI identity.

Native ABI references:
https://learn.microsoft.com/windows/win32/api/pdh/nf-pdh-pdhgetformattedcounterarrayw
https://learn.microsoft.com/windows/win32/api/pdh/ns-pdh-pdh_fmt_countervalue
https://learn.microsoft.com/windows/win32/api/pdh/nf-pdh-pdhaddenglishcounterw
https://learn.microsoft.com/windows/win32/perfctrs/checking-pdh-interface-return-values
"""

import ctypes as C
import ntpath
import os
import re


_DWORD = C.c_uint32
_HANDLE = C.c_void_p
_STATUS = C.c_int32
_PDH_MORE_DATA = 0x800007D2
_PDH_FMT_LARGE = 0x00000400
_PDH_FMT_NOSCALE = 0x00001000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MAX_BUFFER = 16 * 1024 * 1024
_METHOD = 'Windows PDH GPU Process Memory; on-demand; memory-only'
_LIMITATION = ('Memory counters only; GPU handles, contexts and display dependencies '
               'are not fully enumerated. An empty list does not establish safe '
               'power-off or prove physical power state.')
_COUNTERS = {
    'dedicated_bytes': r'\GPU Process Memory(*)\Dedicated Usage',
    'shared_bytes': r'\GPU Process Memory(*)\Shared Usage',
}
_INSTANCE = re.compile(
    r'^pid_([0-9]+)_luid_0x([0-9a-f]{1,8})_0x([0-9a-f]{1,8})'
    r'_phys_([0-9]+)(?:#[0-9]+)?$', re.IGNORECASE)
_LUID_TEXT = re.compile(r'^(?:luid_)?0x([0-9a-f]{1,8})_0x([0-9a-f]{1,8})$',
                        re.IGNORECASE)


class _ValueUnion(C.Union):
    _fields_ = [('longValue', C.c_int32), ('doubleValue', C.c_double),
                ('largeValue', C.c_int64), ('stringValue', C.c_void_p)]


class _CounterValue(C.Structure):
    # Windows pdh.h uses the default 8-byte packing. Explicit padding also
    # preserves union offset 8 when fake tests run on another platform.
    _fields_ = [('CStatus', _DWORD), ('_padding', _DWORD), ('value', _ValueUnion)]


class _CounterItem(C.Structure):
    # A raw pointer avoids implicit, unbounded c_wchar_p dereferencing.
    _fields_ = [('szName', C.c_void_p)] + (
        [('_padding', _DWORD)] if C.sizeof(C.c_void_p) == 4 else []) + [
        ('FmtValue', _CounterValue)]


def _unsigned(value):
    return int(value) & 0xFFFFFFFF


def _check(status, operation):
    code = _unsigned(status)
    if code:
        raise OSError(code, '{} failed (0x{:08X})'.format(operation, code))


def normalize_luid(value):
    """Return canonical HIGH_LOW text; tuples are (low DWORD, high LONG)."""
    if isinstance(value, bool):
        raise ValueError('An adapter LUID must not be a boolean.')
    if isinstance(value, str):
        match = _LUID_TEXT.fullmatch(value.strip())
        if not match:
            raise ValueError('LUID text must be 0xHHHHHHHH_0xLLLLLLLL.')
        high, low = (int(part, 16) for part in match.groups())
    elif isinstance(value, int):
        if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
            raise ValueError('LUID integer must fit an unsigned 64-bit value.')
        high, low = value >> 32, value & 0xFFFFFFFF
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        low, high = value
        if (isinstance(low, bool) or isinstance(high, bool) or
                not isinstance(low, int) or not isinstance(high, int) or
                not 0 <= low <= 0xFFFFFFFF or not -0x80000000 <= high <= 0xFFFFFFFF):
            raise ValueError('LUID tuple must contain a low DWORD and high LONG.')
        high &= 0xFFFFFFFF
    else:
        raise ValueError('Supply a LUID string, unsigned 64-bit integer or (low, high).')
    return '0x{:08x}_0x{:08x}'.format(high, low)


def parse_instance(name):
    """Parse only the known per-PID/per-LUID WDDM instance form."""
    match = _INSTANCE.fullmatch(name)
    if not match:
        raise ValueError('Unrecognized GPU Process Memory instance: {!r}'.format(name))
    pid, high, low, physical = match.groups()
    pid = int(pid)
    if pid > 0xFFFFFFFF:
        raise ValueError('PDH process ID does not fit a DWORD.')
    return pid, normalize_luid((int(low, 16), int(high, 16))), int(physical)


def _decode_items(buffer, byte_count, item_count):
    """Copy a native item array, validating embedded UTF-16 pointers first."""
    size = C.sizeof(buffer)
    array_bytes = item_count * C.sizeof(_CounterItem)
    if byte_count > size or byte_count < array_bytes or item_count > 100000:
        raise ValueError('Invalid PDH formatted-counter array size.')
    base = C.addressof(buffer)
    raw = buffer.raw[:byte_count]
    result = []
    for index in range(item_count):
        item = _CounterItem.from_buffer(buffer, index * C.sizeof(_CounterItem))
        offset = (item.szName or 0) - base
        if offset < array_bytes or offset >= byte_count or offset % 2:
            raise ValueError('PDH instance-name pointer is outside its result buffer.')
        end = offset
        while end + 1 < byte_count and raw[end:end + 2] != b'\x00\x00':
            end += 2
        if end + 1 >= byte_count:
            raise ValueError('PDH instance name has no UTF-16 terminator.')
        name = raw[offset:end].decode('utf-16-le', errors='strict')
        result.append((name, int(item.FmtValue.CStatus), int(item.FmtValue.value.largeValue)))
    return result


class _Windows:
    def __init__(self, pdh=None, kernel32=None):
        if pdh is None:
            if os.name != 'nt':
                raise OSError('GPU process-memory diagnostics require Windows.')
            pdh = C.WinDLL('pdh.dll', use_last_error=True)
        if kernel32 is None:
            kernel32 = C.WinDLL('kernel32.dll', use_last_error=True)
        if (C.sizeof(_CounterValue) != 16 or _CounterValue.value.offset != 8 or
                C.sizeof(_CounterItem) != 24 or _CounterItem.FmtValue.offset != 8):
            raise RuntimeError('Unsupported PDH structure alignment.')
        self.pdh, self.kernel32 = pdh, kernel32
        signatures = [
            (pdh.PdhOpenQueryW, [C.c_wchar_p, C.c_size_t, C.POINTER(_HANDLE)], _STATUS),
            (pdh.PdhAddEnglishCounterW,
             [_HANDLE, C.c_wchar_p, C.c_size_t, C.POINTER(_HANDLE)], _STATUS),
            (pdh.PdhCollectQueryData, [_HANDLE], _STATUS),
            (pdh.PdhGetFormattedCounterArrayW,
             [_HANDLE, _DWORD, C.POINTER(_DWORD), C.POINTER(_DWORD), C.c_void_p], _STATUS),
            (pdh.PdhCloseQuery, [_HANDLE], _STATUS),
            (kernel32.OpenProcess, [_DWORD, C.c_int32, _DWORD], _HANDLE),
            (kernel32.QueryFullProcessImageNameW,
             [_HANDLE, _DWORD, C.c_wchar_p, C.POINTER(_DWORD)], C.c_int32),
            (kernel32.CloseHandle, [_HANDLE], C.c_int32),
        ]
        for function, arguments, result in signatures:
            function.argtypes, function.restype = arguments, result

    def _read_array(self, counter):
        for _ in range(3):
            # Re-probe from zero after a fill-time PDH_MORE_DATA. Microsoft
            # explicitly says its returned size cannot be trusted in that case.
            size, count = _DWORD(), _DWORD()
            code = _unsigned(self.pdh.PdhGetFormattedCounterArrayW(
                counter, _PDH_FMT_LARGE | _PDH_FMT_NOSCALE,
                C.byref(size), C.byref(count), None))
            if code == 0 and size.value == 0 and count.value == 0:
                return []
            if code != _PDH_MORE_DATA:
                _check(code, 'PdhGetFormattedCounterArrayW(size)')
                raise ValueError('Unexpected PDH array size response.')
            if not 0 < size.value <= _MAX_BUFFER:
                raise ValueError('PDH result buffer exceeds the diagnostic limit.')
            buffer = C.create_string_buffer(size.value)
            code = _unsigned(self.pdh.PdhGetFormattedCounterArrayW(
                counter, _PDH_FMT_LARGE | _PDH_FMT_NOSCALE,
                C.byref(size), C.byref(count), buffer))
            if code == _PDH_MORE_DATA:
                continue
            _check(code, 'PdhGetFormattedCounterArrayW(data)')
            return _decode_items(buffer, size.value, count.value)
        raise RuntimeError('GPU process-memory instances changed during collection; retry manually.')

    def read_memory(self):
        query = _HANDLE()
        _check(self.pdh.PdhOpenQueryW(None, 0, C.byref(query)), 'PdhOpenQueryW')
        try:
            handles = {}
            for metric, path in _COUNTERS.items():
                handle = _HANDLE()
                _check(self.pdh.PdhAddEnglishCounterW(query, path, 0, C.byref(handle)),
                       'PdhAddEnglishCounterW({})'.format(path))
                handles[metric] = handle
            # These are instantaneous byte gauges, not rate counters. A single
            # collection is sufficient; no timer or inter-sample delay is used.
            _check(self.pdh.PdhCollectQueryData(query), 'PdhCollectQueryData')
            return {metric: self._read_array(handle) for metric, handle in handles.items()}
        finally:
            self.pdh.PdhCloseQuery(query)  # Also closes every counter handle.

    def process_name(self, pid):
        fallback = 'PID {}'.format(pid)
        handle = self.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return fallback, 'Process exited, is protected, or access was denied.'
        try:
            size = _DWORD(32768)
            path = C.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, path, C.byref(size)):
                return fallback, 'Process name could not be queried.'
            if not 0 < size.value < len(path):
                return fallback, 'Process returned an invalid image-name length.'
            name = ntpath.basename(path[:size.value])
            return (name, '') if name else (fallback, 'Process image name was empty.')
        finally:
            self.kernel32.CloseHandle(handle)


def snapshot(adapter_luid=None):
    """Collect one diagnostic snapshot. Never use this as a power-off permit.

    ``known=True`` only certifies successful memory-counter collection for the
    requested LUID; it does not certify completeness of GPU process ownership.
    If either counter is unavailable, a row is invalid, or an instance cannot be
    attributed reliably, ``known=False``. Partial valid rows remain diagnostic.
    Name lookup failure alone does not invalidate successfully sampled bytes.
    """
    result = {'known': False, 'complete': False, 'memory_only': True,
              'safe_to_power_off': False, 'power_state_evidence': False,
              'processes': [], 'adapter_luid': None, 'method': _METHOD,
              'reason': '', 'limitation': _LIMITATION}
    try:
        target = None if adapter_luid is None else normalize_luid(adapter_luid)
        result['adapter_luid'] = target
        native = _Windows()
        arrays = native.read_memory()
    except Exception as error:
        result['reason'] = '{} {}'.format(error, _LIMITATION)
        return result

    issues, samples, identities = [], {}, {}
    for metric in _COUNTERS:
        if metric not in arrays:
            issues.append('Required {} counter is missing.'.format(metric))
            continue
        seen = set()
        for instance, status, byte_value in arrays[metric]:
            if instance.casefold() == '_total':
                continue
            try:
                pid, luid, _ = parse_instance(instance)
            except (ValueError, TypeError) as error:
                issues.append(str(error))
                continue
            if target is not None and luid != target:
                continue
            if instance in seen:
                issues.append('Duplicate PDH instance for {}.'.format(metric))
                continue
            seen.add(instance)
            # The function status and per-item CStatus are distinct contracts.
            if status not in (0, 1):  # PDH_CSTATUS_VALID_DATA / NEW_DATA
                issues.append('{} has invalid CStatus 0x{:08X}.'.format(metric, _unsigned(status)))
                continue
            if byte_value < 0:
                issues.append('{} returned a negative byte count.'.format(metric))
                continue
            samples.setdefault(instance, {})[metric] = byte_value
            identities[instance] = pid, luid

    processes = {}
    for instance, metrics in samples.items():
        pid, luid = identities[instance]
        if len(metrics) != len(_COUNTERS):
            issues.append('Dedicated/shared instance sets changed during the snapshot.')
        entry = processes.setdefault((pid, luid), {
            'pid': pid, 'luid': luid, 'dedicated_bytes': 0, 'shared_bytes': 0})
        for metric in _COUNTERS:
            if metric not in metrics:
                entry[metric] = None
            elif entry[metric] is not None:
                entry[metric] += metrics[metric]

    # Name lookup uses only limited process-query rights; it never requests
    # termination rights or opens a GPU device/context.
    names = {}
    for key, entry in processes.items():
        if entry['dedicated_bytes'] == 0 and entry['shared_bytes'] == 0:
            continue
        if entry['pid'] not in names:
            try:
                names[entry['pid']] = native.process_name(entry['pid'])
            except Exception as error:
                names[entry['pid']] = 'PID {}'.format(entry['pid']), str(error)
        entry['name'], name_reason = names[entry['pid']]
        entry['name_known'] = not bool(name_reason)
        if name_reason:
            entry['name_reason'] = name_reason
        result['processes'].append(entry)
    result['processes'].sort(key=lambda item: (
        -((item['dedicated_bytes'] or 0) + (item['shared_bytes'] or 0)), item['pid'], item['luid']))
    result['known'] = not issues
    result['reason'] = (' '.join(dict.fromkeys(issues)) if issues else
                        'Both memory counter arrays were collected successfully.') + ' ' + _LIMITATION
    return result

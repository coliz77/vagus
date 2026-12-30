"""Refresh-rate selection through Windows display APIs; no service or polling.

Only driver-enumerated modes matching the current resolution, color depth,
orientation and scan mode are offered. apply() is temporary; its token must be
passed to keep() or revert() after the UI's confirmation countdown.
"""
import ctypes as C
from ctypes import wintypes as W


class DisplayError(RuntimeError):
    def __init__(self, message, *, transaction_closed=False):
        super().__init__(message)
        self.transaction_closed = transaction_closed


class POINTL(C.Structure):
    _fields_ = [('x', W.LONG), ('y', W.LONG)]


class DEVMODEW(C.Structure):
    # The 16-byte display member of DEVMODE's print/display union.
    _fields_ = [('dmDeviceName', W.WCHAR * 32),
                ('dmSpecVersion', W.WORD), ('dmDriverVersion', W.WORD),
                ('dmSize', W.WORD), ('dmDriverExtra', W.WORD),
                ('dmFields', W.DWORD), ('dmPosition', POINTL),
                ('dmDisplayOrientation', W.DWORD),
                ('dmDisplayFixedOutput', W.DWORD),
                ('dmColor', W.SHORT), ('dmDuplex', W.SHORT),
                ('dmYResolution', W.SHORT), ('dmTTOption', W.SHORT),
                ('dmCollate', W.SHORT), ('dmFormName', W.WCHAR * 32),
                ('dmLogPixels', W.WORD), ('dmBitsPerPel', W.DWORD),
                ('dmPelsWidth', W.DWORD), ('dmPelsHeight', W.DWORD),
                ('dmDisplayFlags', W.DWORD), ('dmDisplayFrequency', W.DWORD),
                ('dmICMMethod', W.DWORD), ('dmICMIntent', W.DWORD),
                ('dmMediaType', W.DWORD), ('dmDitherType', W.DWORD),
                ('dmReserved1', W.DWORD), ('dmReserved2', W.DWORD),
                ('dmPanningWidth', W.DWORD), ('dmPanningHeight', W.DWORD)]


class DISPLAY_DEVICEW(C.Structure):
    _fields_ = [('cb', W.DWORD), ('DeviceName', W.WCHAR * 32),
                ('DeviceString', W.WCHAR * 128), ('StateFlags', W.DWORD),
                ('DeviceID', W.WCHAR * 128), ('DeviceKey', W.WCHAR * 128)]


CURRENT = 0xFFFFFFFF
DM_FREQUENCY = 0x00400000
CDS_TEST = 0x00000002
CDS_UPDATEREGISTRY = 0x00000001
ACTIVE, PRIMARY, MIRRORING, REMOTE = 1, 4, 8, 0x04000000
_api_instance = None
_pending = None


class _Windows:
    def __init__(self):
        if C.sizeof(DEVMODEW) != 220 or C.sizeof(DISPLAY_DEVICEW) != 840:
            raise DisplayError('显示接口结构不兼容。')
        self.dll = C.WinDLL('user32', use_last_error=True)
        self.dll.EnumDisplayDevicesW.argtypes = [W.LPCWSTR, W.DWORD,
                                                C.POINTER(DISPLAY_DEVICEW), W.DWORD]
        self.dll.EnumDisplayDevicesW.restype = W.BOOL
        self.dll.EnumDisplaySettingsW.argtypes = [W.LPCWSTR, W.DWORD,
                                                 C.POINTER(DEVMODEW)]
        self.dll.EnumDisplaySettingsW.restype = W.BOOL
        self.dll.ChangeDisplaySettingsExW.argtypes = [W.LPCWSTR,
            C.POINTER(DEVMODEW), W.HWND, W.DWORD, W.LPVOID]
        self.dll.ChangeDisplaySettingsExW.restype = W.LONG

    def devices(self, parent=None):
        index = 0
        while True:
            item = DISPLAY_DEVICEW()
            item.cb = C.sizeof(item)
            if not self.dll.EnumDisplayDevicesW(parent, index, C.byref(item), 0):
                return
            yield item
            index += 1

    def mode(self, device, index=CURRENT):
        value = DEVMODEW()
        value.dmSize = C.sizeof(value)
        if not self.dll.EnumDisplaySettingsW(device, index, C.byref(value)):
            return None
        # No private driver-data buffer was supplied to this API.
        value.dmDriverExtra = 0
        return value

    def change(self, device, mode, flags):
        return int(self.dll.ChangeDisplaySettingsExW(device, C.byref(mode),
                                                     None, flags, None))

    def paths(self):
        import display_paths
        return display_paths.snapshot()


def _api():
    global _api_instance
    if _api_instance is None:
        _api_instance = _Windows()
    return _api_instance


def _copy(mode):
    return DEVMODEW.from_buffer_copy(bytes(mode))


def _geometry(mode):
    return (int(mode.dmPelsWidth), int(mode.dmPelsHeight),
            int(mode.dmBitsPerPel), int(mode.dmDisplayOrientation),
            int(mode.dmDisplayFixedOutput), int(mode.dmDisplayFlags))


def _layout(mode):
    return (*_geometry(mode), int(mode.dmPosition.x), int(mode.dmPosition.y))


def _active():
    api = _api()
    result = []
    for device in api.devices():
        if not device.StateFlags & ACTIVE or device.StateFlags & MIRRORING:
            continue
        mode = api.mode(device.DeviceName)
        if mode is None:
            continue
        reason = None
        monitors = [item for item in api.devices(device.DeviceName)
                    if item.StateFlags & ACTIVE]
        if device.StateFlags & REMOTE:
            reason = '远程显示不支持在这里切换刷新率。'
        elif len(monitors) > 1:
            reason = '当前可能处于复制显示模式，请先在 Windows 中改为扩展或单屏。'
        result.append((device, mode, reason,
                       monitors[0].DeviceString if len(monitors) == 1 else device.DeviceString))
    # Legacy display APIs cannot safely distinguish cloned paths sharing an origin.
    positions = [(mode.dmPosition.x, mode.dmPosition.y) for _, mode, _, _ in result]
    return [(dev, mode, reason or ('复制显示布局暂不支持切换刷新率。'
                                  if positions.count(positions[i]) > 1 else None), name)
            for i, (dev, mode, reason, name) in enumerate(result)]


def _modes(device, current):
    index = 0
    modes = {}
    while True:
        mode = _api().mode(device, index)
        if mode is None:
            return modes
        hz = int(mode.dmDisplayFrequency)
        if hz > 1 and _geometry(mode) == _geometry(current):
            modes.setdefault(hz, mode)
        index += 1


def snapshot():
    displays = []
    primary = None
    paths = _paths()
    for device, current, reason, name in _active():
        path = paths.get('sources', {}).get(device.DeviceName, {})
        if path.get('clone'):
            reason = '当前为复制显示，请先在 Windows 中改为扩展或单屏。'
        is_primary = bool(device.StateFlags & PRIMARY)
        if is_primary:
            primary = device.DeviceName
        displays.append({'device': device.DeviceName, 'name': path.get('name') or name,
                         'kind': path.get('kind', '显示器'),
                         'primary': is_primary,
                         'current_hz': int(current.dmDisplayFrequency),
                         'width': int(current.dmPelsWidth),
                         'height': int(current.dmPelsHeight),
                         'rates': [] if reason else sorted(_modes(device.DeviceName, current)),
                         'unsupported_reason': reason})
    return {'displays': displays, 'primary': primary,
            'internal_state': paths.get('internal_state', 'unknown'), 'note': paths.get('note', '')}


def _paths():
    read = getattr(_api(), 'paths', None)
    if read is None:
        return {}
    try:
        return read()
    except (OSError, RuntimeError):
        # Mode selection remains available when drivers omit classification metadata.
        return {}


def _selected(device):
    entries = _active()
    sources = _paths().get('sources', {})
    for item, mode, reason, _ in entries:
        if item.DeviceName == device:
            if reason:
                raise DisplayError(reason)
            if sources.get(device, {}).get('clone'):
                raise DisplayError('当前为复制显示，请先在 Windows 中改为扩展或单屏。')
            topology = tuple((dev.DeviceName, _layout(value), sources.get(dev.DeviceName, {}).get('identity', ()))
                             for dev, value, _, _ in entries)
            return mode, topology
    raise DisplayError('所选显示器已断开或当前未启用，请刷新。')


def _check(code, action):
    if code != 0:
        reasons = {1: '驱动要求重启，已取消本次切换', -1: '显示驱动拒绝操作',
                   -2: '不支持此显示模式', -3: '无法保存显示设置',
                   -4: '显示参数无效', -5: '显示参数不兼容',
                   -6: '当前多屏模式不支持此操作'}
        raise DisplayError(f'{action}：{reasons.get(code, "显示接口失败")}（{code}）。')


def _verify(device, expected):
    actual = _api().mode(device)
    if actual is None or _layout(actual) != _layout(expected) or (
            actual.dmDisplayFrequency != expected.dmDisplayFrequency):
        raise DisplayError('驱动读回与请求不一致。')
    return actual


def _restore(device, original, persist=False):
    _check(_api().change(device, original, CDS_TEST), '测试恢复模式失败')
    _check(_api().change(device, original, CDS_UPDATEREGISTRY if persist else 0),
           '恢复原刷新率失败')
    _verify(device, original)


def apply(device, hz):
    """Temporarily select a supported refresh rate; UI must confirm or revert."""
    global _pending
    if _pending is not None:
        raise DisplayError('请先确认或撤销上一次刷新率调整。')
    if not isinstance(hz, int) or isinstance(hz, bool):
        raise DisplayError('刷新率必须是驱动支持的整数值。')
    original, topology = _selected(device)
    if hz not in _modes(device, original):
        raise DisplayError('当前分辨率下不支持此刷新率，请刷新列表。')
    # Retain every current field and change only frequency, never desktop layout.
    target = _copy(original)
    target.dmDisplayFrequency = hz
    target.dmFields |= DM_FREQUENCY
    _check(_api().change(device, target, CDS_TEST), '测试刷新率失败')
    try:
        _check(_api().change(device, target, 0), '切换刷新率失败')
        _verify(device, target)
    except DisplayError as error:
        try:
            _restore(device, original)
        except DisplayError as restore_error:
            raise DisplayError(f'{error} 自动恢复失败：{restore_error} '
                               '请在 Windows 显示设置中恢复原刷新率。',
                               transaction_closed=True) from error
        raise DisplayError(f'{error} 已恢复原刷新率。') from error
    token = {'device': device, 'original': bytes(original).hex(),
             'target_hz': hz, 'topology': topology}
    _pending = token
    return {'display': device, 'previous': token, 'current_hz': hz, 'temporary': True}


def _pending_modes(token):
    global _pending
    if token is not _pending:
        raise DisplayError('刷新率确认已结束或请求已失效。', transaction_closed=True)
    try:
        current, topology = _selected(token['device'])
    except DisplayError as error:
        _pending = None
        raise DisplayError(str(error), transaction_closed=True) from error
    original = DEVMODEW.from_buffer_copy(bytes.fromhex(token['original']))
    if topology != token['topology'] or current.dmDisplayFrequency != token['target_hz']:
        _pending = None
        raise DisplayError('显示布局已被其他程序修改；为保留现有设置，已停止自动调整。',
                           transaction_closed=True)
    return original, current


def revert(token):
    """Restore the pre-preview mode; does not alter the saved default."""
    global _pending
    original, _ = _pending_modes(token)
    _restore(token['device'], original)
    _pending = None
    return {'display': token['device'], 'current_hz': int(original.dmDisplayFrequency),
            'temporary': False, 'restored': True}


def keep(token):
    """Persist a confirmed mode; restore original mode if saving fails."""
    global _pending
    original, current = _pending_modes(token)
    try:
        _check(_api().change(token['device'], current, CDS_UPDATEREGISTRY),
               '保存刷新率失败')
        _verify(token['device'], current)
    except DisplayError as error:
        try:
            _restore(token['device'], original, persist=True)
            _pending = None
        except DisplayError as restore_error:
            raise DisplayError(f'{error} 自动恢复失败：{restore_error}') from error
        raise DisplayError(f'{error} 已恢复原刷新率。', transaction_closed=True) from error
    _pending = None
    return {'display': token['device'], 'current_hz': int(current.dmDisplayFrequency),
            'temporary': False}

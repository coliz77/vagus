"""Read display identities and internal-panel state. No topology or mode writes."""
import ctypes as C
from ctypes import wintypes as W


class _Luid(C.Structure):
    _fields_ = [('low', W.DWORD), ('high', W.LONG)]


class _Source(C.Structure):
    _fields_ = [('adapter', _Luid), ('id', W.UINT), ('mode', W.UINT), ('status', W.UINT)]


class _Rational(C.Structure):
    _fields_ = [('n', W.UINT), ('d', W.UINT)]


class _Target(C.Structure):
    _fields_ = [('adapter', _Luid), ('id', W.UINT), ('mode', W.UINT),
                ('technology', W.UINT), ('rotation', W.UINT), ('scaling', W.UINT),
                ('refresh', _Rational), ('scanline', W.UINT),
                ('available', W.BOOL), ('status', W.UINT)]


class _Path(C.Structure):
    _fields_ = [('source', _Source), ('target', _Target), ('flags', W.UINT)]


class _ModeInfo(C.Structure):
    # DISPLAYCONFIG_MODE_INFO. Only the first two words of the source union
    # (width and height) are read, and only for a matching source entry.
    _fields_ = [('kind', W.UINT), ('id', W.UINT), ('adapter', _Luid),
                ('data', W.UINT * 12)]


def _source_size(path, modes, count):
    virtual = bool(path.flags & 0x08)  # DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE
    index = path.source.mode >> 16 if virtual else path.source.mode
    if index == (0xffff if virtual else 0xffffffff) or index >= count:
        return None
    mode = modes[index]
    if (mode.kind != 1 or mode.id != path.source.id
            or mode.adapter.low != path.source.adapter.low
            or mode.adapter.high != path.source.adapter.high):
        return None
    return (mode.data[0], mode.data[1]) if mode.data[0] and mode.data[1] else None


class _Header(C.Structure):
    _fields_ = [('type', W.UINT), ('size', W.UINT), ('adapter', _Luid), ('id', W.UINT)]


class _SourceName(C.Structure):
    _fields_ = [('header', _Header), ('name', W.WCHAR * 32)]


class _TargetName(C.Structure):
    _fields_ = [('header', _Header), ('flags', W.UINT), ('technology', W.UINT),
                ('manufacturer', W.WORD), ('product', W.WORD), ('connector', W.UINT),
                ('name', W.WCHAR * 64), ('device_path', W.WCHAR * 128)]


class _AdapterName(C.Structure):
    _fields_ = [('header', _Header), ('device_path', W.WCHAR * 128)]


_INTERNAL = {6, 11, 13, 0x80000000}


class _Windows:
    def __init__(self):
        if C.sizeof(_Path) != 72 or C.sizeof(_TargetName) != 420 or C.sizeof(_ModeInfo) != 64:
            raise RuntimeError('显示路径接口结构不兼容。')
        self.dll = C.WinDLL('user32', use_last_error=True)
        self.dll.GetDisplayConfigBufferSizes.argtypes = [W.UINT, C.POINTER(W.UINT), C.POINTER(W.UINT)]
        self.dll.GetDisplayConfigBufferSizes.restype = W.LONG
        self.dll.QueryDisplayConfig.argtypes = [W.UINT, C.POINTER(W.UINT), C.c_void_p,
                                               C.POINTER(W.UINT), C.c_void_p, C.c_void_p]
        self.dll.QueryDisplayConfig.restype = W.LONG
        self.dll.DisplayConfigGetDeviceInfo.argtypes = [C.c_void_p]
        self.dll.DisplayConfigGetDeviceInfo.restype = W.LONG

    def query(self, *, active_only=False):
        # Keep the full topology for power-off checks, but avoid querying every
        # inactive connector from the sensor and restore verification loops.
        flags = (0x02 if active_only else 0x01) | 0x10
        for _ in range(3):
            count, mode_count = W.UINT(), W.UINT()
            code = self.dll.GetDisplayConfigBufferSizes(flags, C.byref(count), C.byref(mode_count))
            if code:
                raise OSError(code, '无法读取显示路径数量。')
            paths = (_Path * count.value)()
            modes = (_ModeInfo * max(1, mode_count.value))()
            code = self.dll.QueryDisplayConfig(flags, C.byref(count), paths,
                                               C.byref(mode_count), modes, None)
            if code == 122:
                continue
            if code:
                raise OSError(code, '无法读取显示路径。')
            result, adapters = [], {}

            def adapter_name(luid):
                identity = (luid.low, luid.high)
                if identity not in adapters:
                    info = _AdapterName()
                    info.header = _Header(4, C.sizeof(info), luid, 0)
                    error = self.dll.DisplayConfigGetDeviceInfo(C.byref(info))
                    adapters[identity] = None if error else info.device_path
                return adapters[identity]

            for path in paths[:count.value]:
                technology = path.target.technology
                internal = (technology in _INTERNAL or
                            (technology & 0x7fffffff) in (6, 11, 13))
                active = bool(path.flags & 1)
                source = _SourceName()
                source.header = _Header(1, C.sizeof(source), path.source.adapter, path.source.id)
                target = _TargetName()
                target.header = _Header(2, C.sizeof(target), path.target.adapter, path.target.id)
                source_error = self.dll.DisplayConfigGetDeviceInfo(C.byref(source))
                target_error = self.dll.DisplayConfigGetDeviceInfo(C.byref(target))
                result.append({'source': None if source_error else source.name,
                               'source_size': _source_size(path, modes, mode_count.value) if active else None,
                               'refresh_rate': (path.target.refresh.n, path.target.refresh.d),
                               'name': '' if target_error else target.name.strip(),
                               'active': active, 'available': bool(path.target.available),
                               'internal': internal,
                               'output_technology': technology,
                               'adapter_luid': (path.target.adapter.low, path.target.adapter.high),
                               'adapter_device_path': adapter_name(path.target.adapter),
                               'source_adapter_device_path': adapter_name(path.source.adapter),
                               'monitor_device_path': None if target_error else target.device_path,
                               'edid_manufacturer': None if target_error else target.manufacturer,
                               'edid_product': None if target_error else target.product,
                               'connector': None if target_error else target.connector,
                               'target_info_known': not bool(target_error),
                               'identity': (path.target.adapter.low, path.target.adapter.high, path.target.id)})
            return result
        raise RuntimeError('显示布局正在变化，请稍后刷新。')


_api = None


def snapshot(*, active_only=False):
    global _api
    if _api is None:
        _api = _Windows()
    return summarize(_api.query(active_only=True) if active_only else _api.query())


def summarize(paths):
    active, seen_internal = {}, set()
    internal_active = False
    # Advanced Optimus can expose separate monitor instances through each GPU.
    # A friendly name, or even EDID model + connector, does not identify one
    # physical panel: two connected monitors can share all of those values.
    exact_internal_paths = {p.get('monitor_device_path', '').upper() for p in paths
                            if p['internal'] and p.get('monitor_device_path')}
    internal_models = {(p.get('edid_manufacturer'), p.get('edid_product')) for p in paths
                       if p['internal'] and p.get('edid_manufacturer') and p.get('edid_product')}
    paths = [dict(p) for p in paths]
    for path in paths:
        monitor = (path.get('monitor_device_path') or '').upper()
        if monitor and monitor in exact_internal_paths:
            path['internal'] = True
        model = (path.get('edid_manufacturer'), path.get('edid_product'))
        path['possible_internal_route'] = bool(not path['internal'] and model in internal_models)
    for path in paths:
        if path['internal'] and path['available']:
            seen_internal.add(path['identity'])
            internal_active |= path['active']
        if path['active'] and path['source']:
            active.setdefault(path['source'], []).append(path)
    sources = {}
    for source, entries in active.items():
        identities = tuple(sorted({item['identity'] for item in entries}))
        sources[source] = {'name': entries[0]['name'], 'clone': len(identities) > 1,
                           'identity': identities,
                           'kind': ('内屏' if all(item['internal'] for item in entries) else
                                    '显示器' if any(item['possible_internal_route'] for item in entries)
                                    else '外屏'),
                           'adapter_device_paths': sorted({item.get('adapter_device_path') or ''
                                                           for item in entries}),
                           'adapter_luids': sorted({tuple(item.get('adapter_luid', item['identity'][:2]))
                                                    for item in entries})}
    state = 'active' if internal_active else ('inactive' if seen_internal else 'unavailable')
    possible_route = any(p['active'] and p['possible_internal_route'] for p in paths)
    if state == 'inactive' and possible_route:
        state = 'route_unknown'
        note = '核显内屏路径未启用；当前活动显示器与内屏型号相同，可能经独显输出，物理归属尚未确认。'
    else:
        note = '内屏路径未启用，可按 Win+P 检查显示布局。' if state == 'inactive' else ''
    return {'sources': sources, 'internal_state': state, 'note': note, 'paths': paths,
            'active_paths_known': all(bool(p.get('adapter_device_path')) and p.get('target_info_known', True)
                                      for p in paths if p['active'])}


def adapter_instance_from_path(path):
    """Extract uppercase PCI\\VEN_...\\... PnP instance ID from a display adapter device path."""
    value = str(path or '')
    if value.startswith('\\\\?\\'):
        value = value[4:]
    parts = value.split('#')
    return '\\'.join(parts[:3]).upper() if len(parts) >= 3 and parts[0].upper() == 'PCI' else None


def evaluate_outputs(display, igpu_instance_id=None, dgpu_instance_id=None, dgpu_vendor=None):
    """Evaluate active display paths without using display paths to infer dGPU LUID."""
    if not isinstance(display, dict):
        return {
            'outputs_known': False,
            'outputs_on_igpu': False,
            'internal_on_igpu': False,
            'dgpu_outputs': [],
            'display_reason': '当前活动显示路径或所属显卡未确认。',
        }
    paths = display.get('paths') or []
    active = [p for p in paths if isinstance(p, dict) and p.get('active')]
    if not active or display.get('active_paths_known') is not True:
        return {
            'outputs_known': False,
            'outputs_on_igpu': False,
            'internal_on_igpu': False,
            'dgpu_outputs': [],
            'display_reason': '当前活动显示路径或所属显卡未确认。',
        }
    igpu_id = str(igpu_instance_id or '').upper()
    dgpu_id = str(dgpu_instance_id or '').upper()
    dgpu_ven = str(dgpu_vendor or '10DE').upper()
    dgpu_outputs = []
    unresolved = False
    other_outputs = False
    internal_on_igpu = False
    for path in active:
        dst_path = str(path.get('adapter_device_path') or '')
        src_path = str(path.get('source_adapter_device_path') or '')
        dst_id = adapter_instance_from_path(dst_path)
        src_id = adapter_instance_from_path(src_path)
        if not dst_id or not src_id:
            unresolved = True
            continue
        is_dgpu = False
        for aid, apath in ((dst_id, dst_path), (src_id, src_path)):
            if dgpu_id and aid == dgpu_id:
                is_dgpu = True
            elif f'VEN_{dgpu_ven}&' in apath.upper():
                is_dgpu = True
        if is_dgpu:
            dgpu_outputs.append({
                'source': path.get('source') or '',
                'name': path.get('name') or '显示器',
                'internal': bool(path.get('internal') is True or path.get('possible_internal_route')),
                'adapter_id': dst_id,
            })
            continue
        if igpu_id and dst_id == igpu_id and src_id == igpu_id:
            if path.get('internal') is True and path.get('available') is True:
                internal_on_igpu = True
        else:
            other_outputs = True

    if unresolved:
        return {
            'outputs_known': False,
            'outputs_on_igpu': False,
            'internal_on_igpu': False,
            'dgpu_outputs': dgpu_outputs,
            'display_reason': '部分活动显示路径的源或目标显卡身份未确认。',
        }
    if dgpu_outputs:
        if any(item['internal'] for item in dgpu_outputs):
            reason = '当前为独显直连模式（内屏正由独显输出），请先在 NVIDIA 控制面板或 BIOS 切回混合/核显模式。'
        else:
            names = '、'.join(dict.fromkeys(item['name'] or '外接显示器' for item in dgpu_outputs[:3]))
            reason = f'检测到外接显示器正由独显直接输出（{names}），请断开独显直连外屏或改接核显接口。'
        return {
            'outputs_known': True,
            'outputs_on_igpu': False,
            'internal_on_igpu': internal_on_igpu,
            'dgpu_outputs': dgpu_outputs,
            'display_reason': reason,
        }
    if other_outputs or not igpu_id:
        return {
            'outputs_known': True,
            'outputs_on_igpu': False,
            'internal_on_igpu': internal_on_igpu,
            'dgpu_outputs': [],
            'display_reason': '尚未确认全部活动屏幕均由内置核显输出。',
        }
    if any(p.get('internal') is True for p in active) and not internal_on_igpu:
        return {
            'outputs_known': True,
            'outputs_on_igpu': False,
            'internal_on_igpu': False,
            'dgpu_outputs': [],
            'display_reason': '活动内屏未由内置核显输出（请检查显示模式或连接外屏拓扑）。',
        }
    return {
        'outputs_known': True,
        'outputs_on_igpu': True,
        'internal_on_igpu': internal_on_igpu,
        'dgpu_outputs': [],
        'display_reason': '',
    }


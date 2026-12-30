"""Dynamic DXCore/PnP adapter probing, capability grading, and action-isolated op state."""
import ctypes as C
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import uuid

SOFTWARE_VENDORS = frozenset({'1414'})
DEFAULT_ACTIVE_OP_PATH = Path(__file__).with_name('gpu_backups') / 'active_op.json'
VALID_ACTIONS = frozenset({'blocked', 'release', 'disable', 'cut'})
_PNP_PCI_RE = re.compile(
    r'^PCI\\VEN_([0-9A-F]{4})&DEV_([0-9A-F]{4})(?:&SUBSYS_([0-9A-F]{8}))?(?:&REV_([0-9A-F]{2}))?',
    re.IGNORECASE,
)


class _Guid(C.Structure):
    _fields_ = [
        ('Data1', C.c_uint32),
        ('Data2', C.c_uint16),
        ('Data3', C.c_uint16),
        ('Data4', C.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class _Luid(C.Structure):
    _fields_ = [('LowPart', C.c_uint32), ('HighPart', C.c_int32)]


class _DXCoreHardwareID(C.Structure):
    _fields_ = [
        ('vendorID', C.c_uint32),
        ('deviceID', C.c_uint32),
        ('subSysID', C.c_uint32),
        ('revision', C.c_uint32),
    ]


_IID_FACTORY = _Guid.from_str('78ee5945-c36e-4b13-a669-005dd11c0f06')
_IID_ADAPTER_LIST = _Guid.from_str('526c7776-40e9-459b-b711-f32ad76dfc28')
_IID_ADAPTER = _Guid.from_str('f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e')
_ATTR_D3D12_GRAPHICS = _Guid.from_str('0c9ece4d-2f6e-4f01-8c96-e89e331b47b1')
_ATTR_D3D11_GRAPHICS = _Guid.from_str('8c47866b-7583-450d-f0f0-6bada895af4b')


def _vfn(ptr, index, restype, *argtypes):
    vtbl = C.cast(C.cast(ptr, C.POINTER(C.c_void_p))[0], C.POINTER(C.c_void_p))
    return C.WINFUNCTYPE(restype, C.c_void_p, *argtypes)(vtbl[index])


def _release(ptr):
    if ptr and getattr(ptr, 'value', ptr):
        try:
            _vfn(ptr, 2, C.c_uint32)(ptr)
        except Exception:
            pass


def parse_pnp_pci(instance_id):
    """Parse PCI VEN/DEV/SUBSYS/REV fields from a PnP instance ID."""
    match = _PNP_PCI_RE.match(str(instance_id or '').strip())
    if not match:
        return None
    return {
        'vendor_id': match.group(1).upper(),
        'device_id': match.group(2).upper(),
        'subsys_id': (match.group(3) or '').upper(),
        'revision': (match.group(4) or '').upper(),
    }


def probe_dxcore_adapters(*, include_software=False):
    """Enumerate DXCore graphics adapters (no persistent LUID caching)."""
    if os.name != 'nt':
        return []
    dx = C.WinDLL('dxcore')
    dx.DXCoreCreateAdapterFactory.argtypes = [C.POINTER(_Guid), C.POINTER(C.c_void_p)]
    dx.DXCoreCreateAdapterFactory.restype = C.c_int32

    factory = C.c_void_p()
    hr = dx.DXCoreCreateAdapterFactory(C.byref(_IID_FACTORY), C.byref(factory))
    if hr < 0 or not factory.value:
        raise OSError(f'DXCoreCreateAdapterFactory failed: 0x{hr & 0xFFFFFFFF:08X}')

    by_luid = {}
    try:
        create_list = _vfn(factory, 3, C.c_int32, C.c_uint32, C.POINTER(_Guid), C.POINTER(_Guid), C.POINTER(C.c_void_p))
        for attr in (_ATTR_D3D12_GRAPHICS, _ATTR_D3D11_GRAPHICS):
            alist = C.c_void_p()
            attrs = (_Guid * 1)(attr)
            hr = create_list(factory, 1, attrs, C.byref(_IID_ADAPTER_LIST), C.byref(alist))
            if hr < 0 or not alist.value:
                continue
            try:
                count = _vfn(alist, 4, C.c_uint32)(alist)
                get_adapter = _vfn(alist, 3, C.c_int32, C.c_uint32, C.POINTER(_Guid), C.POINTER(C.c_void_p))
                for idx in range(count):
                    ad = C.c_void_p()
                    if get_adapter(alist, idx, C.byref(_IID_ADAPTER), C.byref(ad)) < 0 or not ad.value:
                        continue
                    try:
                        get_prop = _vfn(ad, 6, C.c_int32, C.c_uint32, C.c_size_t, C.c_void_p)
                        get_size = _vfn(ad, 7, C.c_int32, C.c_uint32, C.POINTER(C.c_size_t))

                        luid = _Luid()
                        if get_prop(ad, 0, C.sizeof(luid), C.byref(luid)) < 0:
                            continue
                        key = (int(luid.LowPart), int(luid.HighPart))
                        if key in by_luid:
                            continue

                        is_hw = C.c_bool(False)
                        if get_prop(ad, 11, C.sizeof(is_hw), C.byref(is_hw)) < 0:
                            continue
                        if not include_software and not is_hw.value:
                            continue

                        is_igpu = C.c_bool(False)
                        get_prop(ad, 12, C.sizeof(is_igpu), C.byref(is_igpu))
                        is_detach = C.c_bool(False)
                        get_prop(ad, 13, C.sizeof(is_detach), C.byref(is_detach))

                        hwid = _DXCoreHardwareID()
                        if get_prop(ad, 3, C.sizeof(hwid), C.byref(hwid)) < 0:
                            continue

                        drv_ver = C.c_uint64(0)
                        ver_str = ''
                        if get_prop(ad, 1, C.sizeof(drv_ver), C.byref(drv_ver)) >= 0:
                            v = int(drv_ver.value)
                            ver_str = f'{(v >> 48) & 0xFFFF}.{(v >> 32) & 0xFFFF}.{(v >> 16) & 0xFFFF}.{v & 0xFFFF}'

                        desc = ''
                        sz_desc = C.c_size_t(0)
                        if get_size(ad, 2, C.byref(sz_desc)) >= 0 and 0 < sz_desc.value <= 4096:
                            desc_buf = C.create_string_buffer(sz_desc.value)
                            if get_prop(ad, 2, sz_desc.value, desc_buf) >= 0:
                                desc = desc_buf.value.decode('utf-8', 'replace').strip()

                        by_luid[key] = {
                            'luid': key,
                            'vendor_id': f'{hwid.vendorID:04X}',
                            'device_id': f'{hwid.deviceID:04X}',
                            'subsys_id': f'{hwid.subSysID:08X}',
                            'revision': f'{hwid.revision:02X}',
                            'is_hardware': bool(is_hw.value),
                            'is_integrated': bool(is_igpu.value),
                            'is_detachable': bool(is_detach.value),
                            'driver_version': ver_str,
                            'description': desc,
                        }
                    finally:
                        _release(ad)
            finally:
                _release(alist)
    finally:
        _release(factory)
    return list(by_luid.values())


def _pnp_healthy(dev):
    return bool(dev and dev.get('status_known') is True
                and dev.get('problem_code') == 0 and dev.get('started') is True
                and not dev.get('has_problem') and not dev.get('needs_restart'))


def _pnp_disabled(dev):
    return bool(dev and dev.get('status_known') is True
                and dev.get('problem_code') == 22 and dev.get('has_problem') is True
                and dev.get('started') is False and not dev.get('needs_restart'))


def _match_dx_to_pnp(adapter, pnp_rows):
    ven = str(adapter.get('vendor_id') or '').upper()
    dev = str(adapter.get('device_id') or '').upper()
    subsys = str(adapter.get('subsys_id') or '').upper()
    rev = str(adapter.get('revision') or '').upper()
    exact = []
    dev_only = []
    for row in pnp_rows:
        parsed = row.get('_pci')
        if not parsed:
            continue
        if parsed['vendor_id'] != ven or parsed['device_id'] != dev:
            continue
        dev_only.append(row)
        if subsys and subsys != '00000000':
            if parsed['subsys_id'] == subsys:
                exact.append(row)
        elif not parsed['subsys_id'] or parsed['subsys_id'] == '00000000':
            exact.append(row)
    matches = exact if exact else (dev_only if subsys in ('', '00000000') else [])
    if len(matches) > 1 and rev:
        rev_matches = [m for m in matches if m['_pci']['revision'] == rev]
        if rev_matches:
            matches = rev_matches
    return matches


def _build_device_info(pnp_row, dx=None, state='unknown'):
    pci = pnp_row.get('_pci') or parse_pnp_pci(pnp_row.get('instance_id')) or {}
    return {
        'instance_id': pnp_row['instance_id'],
        'vendor_id': pci.get('vendor_id', ''),
        'device_id': pci.get('device_id', ''),
        'subsys_id': pci.get('subsys_id', ''),
        'revision': pci.get('revision', ''),
        'name': (dx or {}).get('description') or pnp_row.get('name') or pnp_row['instance_id'],
        'driver_version': (dx or {}).get('driver_version') or '',
        'luid': tuple(dx['luid']) if dx and dx.get('luid') is not None else None,
        'location_paths': list(pnp_row.get('location_paths') or []),
        'parent_id': pnp_row.get('parent_id') or '',
        'status_known': pnp_row.get('status_known') is True,
        'problem_code': pnp_row.get('problem_code'),
        'started': pnp_row.get('started'),
        'disableable': pnp_row.get('disableable') is True,
        'needs_restart': pnp_row.get('needs_restart') is True,
        'healthy': _pnp_healthy(pnp_row),
        'disabled': _pnp_disabled(pnp_row),
        'state': state,
    }


def map_adapters_to_pnp(dx_adapters, pnp_devices):
    """Map hardware DXCore adapters uniquely to present PnP Display instances."""
    hw_dx = [a for a in (dx_adapters or []) if a.get('is_hardware') is True
             and str(a.get('vendor_id') or '').upper() not in SOFTWARE_VENDORS]

    pci_pnp = []
    for row in pnp_devices or []:
        parsed = parse_pnp_pci(row.get('instance_id'))
        if not parsed or parsed['vendor_id'] in SOFTWARE_VENDORS:
            continue
        item = dict(row)
        item['_pci'] = parsed
        pci_pnp.append(item)

    # 1. Identify integrated GPU (supports AMD 1002 and Intel 8086, etc.)
    igpu_dx = [a for a in hw_dx if a.get('is_integrated') is True]
    igpu = None
    igpu_ready = False
    igpu_reason = ''
    if not igpu_dx:
        igpu_reason = '未检测到正常工作的内置核显（可能处于独显直连或核显未启用）。'
    elif len(igpu_dx) > 1:
        igpu_reason = '检测到多个集成显卡适配器，无法唯一确定内置核显。'
    else:
        igpu_matches = _match_dx_to_pnp(igpu_dx[0], pci_pnp)
        if len(igpu_matches) != 1:
            igpu_reason = '无法将 DXCore 核显唯一映射到 PnP 设备实例。'
        else:
            igpu_dev = igpu_matches[0]
            igpu_healthy = _pnp_healthy(igpu_dev)
            igpu_state = 'enabled' if igpu_healthy else ('disabled' if _pnp_disabled(igpu_dev) else 'error')
            igpu = _build_device_info(igpu_dev, igpu_dx[0], state=igpu_state)
            if igpu_healthy:
                igpu_ready = True
            else:
                igpu_reason = '内置核显驱动状态异常或需要重启。'

    # 2. Identify target discrete GPU
    dgpu_dx = [a for a in hw_dx if a.get('is_integrated') is False]
    remaining_pnp = [d for d in pci_pnp if not igpu or d['instance_id'].upper() != igpu['instance_id'].upper()]
    target = None
    target_known = False
    target_reason = ''
    dgpu_state = 'unknown'
    adapter_luid = None
    dgpu_count = len(dgpu_dx)

    if len(dgpu_dx) > 1:
        target_reason = '检测到多块独立显卡，为防止误操作已禁止自动停用。'
    elif len(dgpu_dx) == 1:
        matches = _match_dx_to_pnp(dgpu_dx[0], remaining_pnp)
        if len(matches) != 1:
            target_reason = '无法将 DXCore 独显适配器唯一映射到 PnP 设备实例。'
        else:
            dev = matches[0]
            adapter_luid = tuple(dgpu_dx[0]['luid'])
            if _pnp_healthy(dev):
                dgpu_state = 'enabled'
            elif _pnp_disabled(dev):
                dgpu_state = 'disabled'
            else:
                dgpu_state = 'error'
                target_reason = '独显驱动当前状态异常或需要重启。'
            target = _build_device_info(dev, dgpu_dx[0], state=dgpu_state)
            target_known = True
    else:
        # DXCore lists active WDDM adapters only; a disabled dGPU (code 22) remains in PnP.
        dgpu_count = len(remaining_pnp)
        if len(remaining_pnp) > 1:
            target_reason = '检测到多个非核显 PCI 显示设备，无法唯一确定目标独显。'
        elif len(remaining_pnp) == 0:
            dgpu_state = 'missing'
            target_reason = '当前未枚举到独立显卡（可能已在电源域断开或固件隐藏）。'
        else:
            dev = remaining_pnp[0]
            if _pnp_disabled(dev):
                dgpu_state = 'disabled'
                target = _build_device_info(dev, None, state='disabled')
                target_known = True
            elif _pnp_healthy(dev):
                dgpu_state = 'error'
                target = _build_device_info(dev, None, state='error')
                target_known = False
                target_reason = 'DXCore 未识别到已启用的独立显卡，请刷新状态后重试。'
            else:
                dgpu_state = 'error'
                target = _build_device_info(dev, None, state='error')
                target_known = True
                code = dev.get('problem_code')
                target_reason = f'独显设备状态异常（设备管理器代码 {code}）。'

    return {
        'igpu': igpu,
        'igpu_ready': igpu_ready,
        'igpu_reason': igpu_reason,
        'target': target,
        'target_known': target_known,
        'target_reason': target_reason,
        'dgpu_state': dgpu_state,
        'adapter_luid': adapter_luid,
        'dgpu_count': dgpu_count,
    }


def choose_action(facts, profile=None, *, allow_deferred_activity=False):
    """Decide allowed capability tier (blocked | release | disable | cut)."""
    facts = facts if isinstance(facts, dict) else {}
    caps = (profile or {}).get('capabilities') or {}

    if facts.get('recovery_pending') is True:
        return 'blocked', str(facts.get('recovery_reason') or '存在未完成的独显恢复记录，请先恢复独显。')

    state = facts.get('dgpu_state')
    if state == 'missing':
        return 'blocked', str(facts.get('target_reason') or '独显当前未枚举；若此前已关闭独显，请先恢复独显。')

    if state == 'disabled':
        if (facts.get('admin') is True
                and caps.get('cut_verified') is True
                and facts.get('cut_ready') is True
                and facts.get('igpu_ready') is True
                and facts.get('outputs_on_igpu') is True):
            return 'cut', ''
        return 'blocked', '独显驱动已停用；如需使用独显请先开启独显。'

    if state == 'error':
        return 'blocked', str(facts.get('target_reason') or '独显驱动当前状态异常，请先恢复或重启系统。')

    deferred_ok = bool(allow_deferred_activity and facts.get('activity_deferred') is True)
    checks = (
        ('target_known', str(facts.get('target_reason') or '无法唯一确认目标独显设备。')),
        ('igpu_ready', str(facts.get('igpu_reason') or '未检测到正常工作的核显。')),
        ('outputs_on_igpu', str(facts.get('display_reason') or '请先将活动屏幕切到核显，或断开独显直连外屏。')),
        ('activity_known', str(facts.get('activity_reason') or '独显占用读取失败，请重新检查。')),
    )
    for key, reason in checks:
        if key == 'activity_known' and deferred_ok:
            continue
        if facts.get(key) is not True:
            return 'blocked', reason

    if facts.get('admin') is not True:
        return 'release', '当前非管理员权限，仅可释放应用占用。'
    if profile is None:
        return 'release', '未适配机型仅支持释放独显占用（不默认停用独显驱动，避免增加待机功耗）。'
    if caps.get('pnp_verified') is not True:
        return 'release', str(caps.get('pnp_reason') or '当前机型暂仅支持释放独显占用（未开启仅软件停用，避免增加待机功耗）。')
    if facts.get('pnp_ready') is not True:
        return 'release', str(facts.get('pnp_reason') or '当前设备或系统条件不支持停用，仅可释放应用占用。')
    if caps.get('cut_verified') is True and facts.get('cut_ready') is True:
        return 'cut', ''
    return 'disable', str(facts.get('cut_reason') or '')


_ACTIVE_OP_LOCK = threading.Lock()
_IN_FLIGHT_OPS = {}


class ActiveOpStore:
    """Atomic journal storing active GPU disable/cut state isolated by action."""

    def __init__(self, path=DEFAULT_ACTIVE_OP_PATH):
        self.path = Path(path)

    def _key(self):
        try:
            return str(self.path.resolve()).casefold()
        except OSError:
            return os.path.normcase(os.path.abspath(str(self.path)))

    def in_flight(self, op_id):
        from contextlib import contextmanager

        @contextmanager
        def _guard():
            if not op_id:
                yield
                return
            key = self._key()
            with _ACTIVE_OP_LOCK:
                _IN_FLIGHT_OPS.setdefault(key, set()).add(op_id)
            try:
                yield
            finally:
                with _ACTIVE_OP_LOCK:
                    ops = _IN_FLIGHT_OPS.get(key)
                    if ops is not None:
                        ops.discard(op_id)
                        if not ops:
                            _IN_FLIGHT_OPS.pop(key, None)

        return _guard()

    def is_in_flight(self, op_id):
        if not op_id:
            return False
        key = self._key()
        with _ACTIVE_OP_LOCK:
            return op_id in _IN_FLIGHT_OPS.get(key, ())

    def read(self):
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except Exception as exc:
            return {'corrupt': True, 'error': f'恢复记录读取失败：{exc}', 'status': 'recovery_needed',
                    'pending_restore': True}
        if (not isinstance(data, dict) or data.get('version') != 1
                or data.get('action') not in ('disable', 'cut')):
            return {'corrupt': True, 'error': '恢复记录格式无效。', 'status': 'recovery_needed',
                    'pending_restore': True}
        return data

    def write(self, record):
        payload = dict(record)
        payload.setdefault('version', 1)
        payload.setdefault('created_at', datetime.now(timezone.utc).isoformat())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        with temp.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, self.path)
        return payload

    def clear(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def inspect_recovery_state(active_op, dgpu_state, *,
                           stopped_services_for_op=False, gpio_session_pending=False,
                           cut_verified=False, pnp_verified=False):
    """Distinguish normal off-state from interrupted/unrecovered state that blocks new ops."""
    if isinstance(active_op, dict):
        if active_op.get('corrupt'):
            return {
                'recovery_pending': True,
                'recovery_reason': active_op.get('error') or '存在损坏的恢复记录，请先检查或恢复独显。',
                'can_restore': True,
                'restore_action': 'cut' if cut_verified else 'disable',
                'stale_completed_op': False,
            }
        action = active_op.get('action')
        status = active_op.get('status')
        if status in ('in_progress', 'recovery_needed'):
            display_retry = (action == 'cut' and active_op.get('restore_stage') == 'display'
                             and dgpu_state == 'enabled')
            return {
                'recovery_pending': True,
                'recovery_reason': ('显示路径尚未确认稳定。请暂缓切换直连，点击“恢复独显”复查。'
                                    if display_retry else '上次独显操作未完成或回滚状态未确认，请先执行恢复。'),
                'can_restore': True,
                'restore_action': action,
                'stale_completed_op': False,
            }
        if active_op.get('pending_restore'):
            if action == 'disable':
                if dgpu_state in ('disabled', 'error'):
                    return {
                        'recovery_pending': False,
                        'recovery_reason': '',
                        'can_restore': True,
                        'restore_action': 'disable',
                        'stale_completed_op': False,
                    }
                if dgpu_state == 'enabled':
                    if stopped_services_for_op:
                        return {
                            'recovery_pending': True,
                            'recovery_reason': '独显已被系统重新启用，但本轮 NVIDIA 服务尚未恢复，请点击恢复独显。',
                            'can_restore': True,
                            'restore_action': 'disable',
                            'stale_completed_op': False,
                        }
                    return {
                        'recovery_pending': False,
                        'recovery_reason': '',
                        'can_restore': False,
                        'restore_action': None,
                        'stale_completed_op': True,
                    }
                return {
                    'recovery_pending': True,
                    'recovery_reason': '标准停用记录与当前设备状态不一致，请先检查恢复。',
                    'can_restore': True,
                    'restore_action': 'disable',
                    'stale_completed_op': False,
                }
            if action == 'cut':
                if dgpu_state in ('disabled', 'missing'):
                    return {
                        'recovery_pending': False,
                        'recovery_reason': '',
                        'can_restore': True,
                        'restore_action': 'cut',
                        'stale_completed_op': False,
                    }
                if dgpu_state == 'enabled' and gpio_session_pending:
                    return {
                        'recovery_pending': True,
                        'recovery_reason': '检测到残留的 GPIO 断电会话但独显仍在运行，请先执行恢复。',
                        'can_restore': True,
                        'restore_action': 'cut',
                        'stale_completed_op': False,
                    }
                if stopped_services_for_op:
                    return {
                        'recovery_pending': True,
                        'recovery_reason': '独显已开启，但本轮 NVIDIA 服务尚未恢复，请点击恢复独显。',
                        'can_restore': True,
                        'restore_action': 'cut',
                        'stale_completed_op': False,
                    }
                return {
                    'recovery_pending': False,
                    'recovery_reason': '',
                    'can_restore': False,
                    'restore_action': None,
                    'stale_completed_op': True,
                }

    # No active_op record: inspect live hardware / legacy GPIO session
    if gpio_session_pending:
        if dgpu_state == 'enabled':
            return {
                'recovery_pending': True,
                'recovery_reason': '检测到未结束的 GPIO 会话但独显已启用，请先执行恢复独显。',
                'can_restore': True,
                'restore_action': 'cut',
                'stale_completed_op': False,
            }
        return {
            'recovery_pending': False,
            'recovery_reason': '',
            'can_restore': True,
            'restore_action': 'cut',
            'stale_completed_op': False,
        }

    if dgpu_state == 'disabled':
        return {
            'recovery_pending': False,
            'recovery_reason': '',
            'can_restore': True,
            'restore_action': 'cut' if cut_verified else ('disable' if pnp_verified else 'disable'),
            'stale_completed_op': False,
        }

    if dgpu_state == 'missing' and cut_verified:
        return {
            'recovery_pending': False,
            'recovery_reason': '',
            'can_restore': True,
            'restore_action': 'cut',
            'stale_completed_op': False,
        }

    return {
        'recovery_pending': False,
        'recovery_reason': '',
        'can_restore': False,
        'restore_action': None,
        'stale_completed_op': False,
    }

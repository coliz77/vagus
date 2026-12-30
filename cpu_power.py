"""Small Windows processor-power adapter, with scoped backups and no polling.

GUIDs and boost values: Windows SDK 10.0.26100.0 um/winnt.h. Setting semantics:
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-perf-state-engine-perfboostmode
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-perf-state-engine-perfenergypreference
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-core-parking-cpmincores
https://learn.microsoft.com/windows-hardware/customize/power-settings/configuration-for-hetero-power-scheduling-schedulingpolicy
https://learn.microsoft.com/windows-hardware/customize/power-settings/static-configuration-options-for-the-performance-state-engine
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-perf-state-engine-perflatencyhint
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-perf-state-engine-latencyhintepp
https://learn.microsoft.com/windows-hardware/customize/power-settings/options-for-core-parking-cplatencyhintunpark
Advanced GUIDs also checked against the local SDK and powercfg /qh; existing
zero defaults are preserved where the current machine advertises zero support.
Only writes the selected AC/DC settings in the currently active power plan.
"""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import struct
import uuid


ROOT = Path(__file__).resolve().parent
BACKUPS = ROOT / 'power_backups'
SUBGROUP = '54533251-82be-4824-96c1-47b60b740d00'
SETTINGS = {
    'boost': 'be337238-0d82-4146-a960-4f3749d470c7',
    'epp': '36687f9e-e3a5-4dbf-b1dc-15eb381c6863',
    'epp1': '36687f9e-e3a5-4dbf-b1dc-15eb381c6864',
    'min': '893dee8e-2bef-41e0-89c6-b55d0929964c',
    'min1': '893dee8e-2bef-41e0-89c6-b55d0929964d',
    'max': 'bc5038f7-23e0-4960-96da-33abaf5935ec',
    'max1': 'bc5038f7-23e0-4960-96da-33abaf5935ed',
    'parking': '0cc5b647-c1df-4637-891a-dec35c318583',
    'parking1': '0cc5b647-c1df-4637-891a-dec35c318584',
    'scheduling': '93b8b6dc-0698-4d1c-9ee4-0644e900c85d',
    'scheduling_short': 'bae08b81-2d5e-4688-ad6a-13243356654b',
    'parking_max0': 'ea062031-0e34-4ff1-9b6d-eb1059334028',
    'parking_max1': 'ea062031-0e34-4ff1-9b6d-eb1059334029',
    'frequency0': '75b0ae3f-bce0-45a7-8c89-c9611c25e100',
    'frequency1': '75b0ae3f-bce0-45a7-8c89-c9611c25e101',
    'short_threshold': 'd92998c2-6a48-49ca-85d4-8cceec294570',
    'hetero_policy': '7f2f5cfa-f10c-4823-b5e1-e93ae85f46b5',
    'increase_threshold0': '06cadf0e-64ed-448a-8927-ce7bf90eb35d',
    'increase_threshold1': '06cadf0e-64ed-448a-8927-ce7bf90eb35e',
    'decrease_threshold0': '12a0ab44-fe28-4fa9-b3bd-4b64f44960a6',
    'decrease_threshold1': '12a0ab44-fe28-4fa9-b3bd-4b64f44960a7',
    'increase_policy0': '465e1f50-b610-473a-ab58-00d1077dc418',
    'increase_policy1': '465e1f50-b610-473a-ab58-00d1077dc419',
    'decrease_policy0': '40fbefc7-2e9d-4d25-a185-0cfd8574bac6',
    'decrease_policy1': '40fbefc7-2e9d-4d25-a185-0cfd8574bac7',
    'increase_time0': '984cf492-3bed-4488-a8f9-4286c97bf5aa',
    'increase_time1': '984cf492-3bed-4488-a8f9-4286c97bf5ab',
    'decrease_time0': 'd8edeb9b-95cf-4f95-a73c-b061973693c8',
    'decrease_time1': 'd8edeb9b-95cf-4f95-a73c-b061973693c9',
    'check_time': '4d2b0152-7d5c-498b-88e2-34345392a2c5',
    'autonomous': '8baa4a8a-14c6-4451-8e8b-14bdbd197537',
    'autonomous_window': 'cfeda3d0-7697-4566-a922-a9086cd49dfa',
    # Windows SDK 10.0.28000.0 winnt.h, GUID_PROCESSOR_*_LATENCY_HINT_*.
    'latency_perf0': '619b7505-003b-4e82-b7a6-4dd29c300971',
    'latency_perf1': '619b7505-003b-4e82-b7a6-4dd29c300972',
    'latency_epp0': '4b70f900-cdd9-4e66-aa26-ae8417f98173',
    'latency_epp1': '4b70f900-cdd9-4e66-aa26-ae8417f98174',
    'latency_unpark0': '616cdaa5-695e-4545-97ad-97dc2d1bdd88',
    'latency_unpark1': '616cdaa5-695e-4545-97ad-97dc2d1bdd89',
}
# Explicit class-0/long-task aliases never trigger legacy pair synchronization.
# Journals keep the existing physical keys, so old backups remain readable.
ADVANCED_ALIASES = {'epp0': 'epp', 'min0': 'min', 'max0': 'max',
                    'parking0': 'parking', 'scheduling_long': 'scheduling'}
SYNC_CLASS1 = {'epp': 'epp1', 'min': 'min1', 'max': 'max1', 'parking': 'parking1'}
BOOST_OPTIONS = [
    {'value': 0, 'label': '关闭增强'},
    {'value': 1, 'label': '启用增强'},
    {'value': 2, 'label': '积极增强'},
    {'value': 3, 'label': '偏节能的增强'},
    {'value': 4, 'label': '偏节能的积极增强'},
    {'value': 5, 'label': '达到保证性能后积极增强'},
    {'value': 6, 'label': '达到保证性能后偏节能的积极增强'},
]
SCHEDULING_OPTIONS = [{'value': 5, 'label': '自动'},
                      {'value': 4, 'label': '偏高效核心'},
                      {'value': 2, 'label': '偏高性能核心'}]
FULL_SCHEDULING_OPTIONS = [{'value': value, 'label': label} for value, label in enumerate((
    '所有处理器', '高性能处理器', '优先高性能处理器', '高效处理器', '优先高效处理器', '自动'))]


def _meta(label, group, minimum=0, maximum=100, *, options=(), help='', advanced=True):
    return {'label': label, 'group': group, 'type': 'enum' if options else 'int',
            'min': minimum, 'max': maximum, 'options': list(options),
            'help': help, 'advanced': advanced}


_LEGACY_HELP = '兼容常用方案：同时同步可用的两类核心。高级页可分别设置。'
SETTINGS_META = {
    'boost': _meta('处理器增强', '常用', maximum=6, options=BOOST_OPTIONS, advanced=False,
                   help='控制超过标称性能的增强；具体行为依硬件与自主控制方式而定。'),
    'epp': _meta('节能偏好', '常用', advanced=False,
        help='支持 CPPC v2 且自主控制启用时，越高越偏节能；不覆盖交互提示专用偏好。' + _LEGACY_HELP),
    'max': _meta('最高处理器状态（%）', '常用', advanced=False, help=_LEGACY_HELP),
    'parking': _meta('最低不停车比例（%）', '常用', advanced=False, help=_LEGACY_HELP),
    'scheduling': _meta('核心调度', '常用', maximum=5, options=SCHEDULING_OPTIONS,
                        advanced=False, help='同时设置长任务与短任务策略；不等于禁用或断电。'),
}
for _class in (0, 1):
    _group = f'第 {_class} 类核心'
    for _name, _label, _help in (
        ('epp', '节能偏好', 'CPPC v2 自主模式下使用；0 偏性能，100 偏节能，只修改这一类。'),
        ('min', '最低处理器状态（%）', '不能高于同类最高状态；只修改这一类。'),
        ('max', '最高处理器状态（%）', '不能低于同类最低状态；不等于直接指定频率。'),
        ('parking', '最低不停车比例（%）', '100 禁止核心停车；0 允许系统按需停车，不等于关闭核心。'),
        ('parking_max', '最高不停车比例（%）', '不能低于同类最低不停车比例；会限制可同时使用的核心比例。')):
        SETTINGS_META[f'{_name}{_class}'] = _meta(_label, _group, help=_help)
    SETTINGS_META[f'frequency{_class}'] = _meta('最高频率（MHz）', _group, maximum=64000,
        help='0 表示不设此上限；非零支持 100～64000 MHz，最终频率仍由系统及固件决定。')
    SETTINGS_META[f'latency_perf{_class}'] = _meta(
        f'交互提示性能（%）· 第 {_class} 类', '交互响应',
        help='鼠标按键松开、触摸手势起止等会产生延迟提示。0 表示不因该提示额外抬高性能；'
             '非零指定响应性能水平，不是 CPU 频率或利用率上限。实际支持取决于系统与平台。')
    SETTINGS_META[f'latency_epp{_class}'] = _meta(
        f'交互提示节能偏好 · 第 {_class} 类', '交互响应',
        help='Windows 11 24H2 及更新版本、自主性能控制启用时适用。'
             '延迟提示期间的节能偏好，0 偏性能、100 偏节能；不等于禁止 CPU 唤醒。')
    SETTINGS_META[f'latency_unpark{_class}'] = _meta(
        f'交互提示最低不停车比例（%）· 第 {_class} 类', '交互响应',
        help='延迟提示期间要求保持不停车的最低核心比例。0 不额外要求不停车核心，'
             '仍由系统按实际负载唤醒核心；不是关闭核心。实际支持取决于系统与平台。')
SETTINGS_META.update({
    'scheduling_long': _meta('长任务核心策略', '任务调度', maximum=5, options=FULL_SCHEDULING_OPTIONS,
                             help='独立设置长任务；“高效/高性能”由 Windows 识别，不等于关闭另一类核心。'),
    'scheduling_short': _meta('短任务核心策略', '任务调度', maximum=5, options=FULL_SCHEDULING_OPTIONS,
                              help='独立设置短任务，自动由 Windows 按系统配置和任务服务质量决定。'),
    'short_threshold': _meta('短任务阈值（微秒）', '任务调度', maximum=100000,
                             help='预计执行时间低于阈值的线程按短任务策略处理；本机原值 0 可保留，非零范围为 100～100000。'),
    'hetero_policy': _meta('异构停放策略', '任务调度', maximum=4,
        options=[{'value': value, 'label': f'Windows 策略 {value}'} for value in range(5)],
        help='Windows 内置算法编号，通常保留原值；编号不表示关闭某组核心。'),
    'check_time': _meta('性能检查间隔（毫秒）', '性能响应', 1, 5000,
                        help='性能升降时间以此间隔的倍数表示。自主模式下这些传统响应参数可能不生效。'),
    'autonomous': _meta('自主性能控制', '自主控制', maximum=1,
        options=[{'value': 0, 'label': '禁用'}, {'value': 1, 'label': '启用'}],
        help='支持 CPPC v2 的硬件可自主选择性能；关闭后也不保证所有传统参数必然生效。'),
    'autonomous_window': _meta('自主观察窗口（微秒）', '自主控制', maximum=1270000000,
        help='自主控制且硬件支持时使用；窗口越长，对短暂负载变化越不敏感。'),
})
EXTRA_SETTINGS = {
    'pcie_aspm': ('501a4d13-42af-4429-9fd1-a8218c268e20', 'ee12f906-d277-404b-b6da-e5fa1a576df5'),
    'usb_suspend': ('2a737441-1930-4402-8d77-b2bebba308a3', '48e6b7a6-50f5-4782-a5d4-53bb8f07e226'),
    'usb3_link': ('2a737441-1930-4402-8d77-b2bebba308a3', 'd4e98f31-5ffe-4ce1-be31-1b38b384c009'),
    'wifi_saving': ('19cbb8fa-5279-450e-9fac-8a3d5fedd0c1', '12bbebe6-58d6-4636-95bb-3217ef867c1a'),
    'nvme_idle_primary': ('0012ee47-9041-4b5d-9b77-535fba8b1442', 'd639518a-e56d-4345-8af2-b9f32fb26109'),
    'nvme_idle_secondary': ('0012ee47-9041-4b5d-9b77-535fba8b1442', 'd3d55efd-c1ff-424e-9dc3-441be7833010'),
}
for _key, (_group_guid, _setting_guid) in EXTRA_SETTINGS.items():
    SETTINGS[_key] = _setting_guid
for _key, _label, _names in [
    ('pcie_aspm', 'PCIe 链路节能', ('关闭', '中等', '最大')),
    ('usb_suspend', 'USB 空闲自动暂停', ('关闭', '启用')),
    ('usb3_link', 'USB3 链路节能', ('关闭', '低', '中等', '最大')),
    ('wifi_saving', 'Wi-Fi 节能', ('最高性能', '低', '中等', '最高节能')),
]:
    SETTINGS_META[_key] = _meta(_label, '外设省电', maximum=len(_names)-1,
        options=[{'value': i, 'label': name} for i, name in enumerate(_names)],
        help='Windows 策略，需设备驱动支持；更省电可能增加唤醒或联网延迟。已启用的项目不必重复修改。')
for _key, _label in [('nvme_idle_primary', 'SSD 第一空闲等待（毫秒）'),
                     ('nvme_idle_secondary', 'SSD 第二空闲等待（毫秒）')]:
    SETTINGS_META[_key] = _meta(_label, '外设省电', maximum=60000,
        help='微软 NVMe 驱动的空闲策略；不是硬盘断电时间，也不能证明进入了某个电源状态。')
_INC_OPTIONS = [{'value': value, 'label': label} for value, label in enumerate((
    '理想状态', '逐级调整', '直接最高状态', '响应优先的理想状态'))]
_DEC_OPTIONS = [{'value': value, 'label': label} for value, label in enumerate((
    '理想状态', '逐级调整', '直接最低状态'))]
for _class in (0, 1):
    _suffix = f' · 第 {_class} 类'
    for _direction, _label, _options in (('increase', '提升', _INC_OPTIONS), ('decrease', '降低', _DEC_OPTIONS)):
        SETTINGS_META[f'{_direction}_threshold{_class}'] = _meta(_label + '负载阈值（%）' + _suffix, '性能响应',
            help='降低阈值不能高于提升阈值；自主性能控制启用时不适用。')
        SETTINGS_META[f'{_direction}_policy{_class}'] = _meta(_label + '策略' + _suffix, '性能响应',
            maximum=len(_options) - 1, options=_options, help='传统性能状态算法；自主性能控制启用时不适用。')
        SETTINGS_META[f'{_direction}_time{_class}'] = _meta(_label + '等待间隔数' + _suffix, '性能响应', 1, 100,
            help='最小等待时间等于此数值 × 性能检查间隔；自主性能控制时可能不适用。')
PHYSICAL_META = {ADVANCED_ALIASES.get(key, key): value for key, value in SETTINGS_META.items()}
# Present the two independent scheduling controls directly, without a hidden
# coupled short-thread write from the common page.
SETTINGS_META['scheduling']['advanced'] = True
SETTINGS_META['scheduling_long']['advanced'] = False
SETTINGS_META['scheduling_short']['advanced'] = False
# Windows 11 power-mode overlays (Settings > Power > Power mode). The overlay
# is applied to the current supply only and is also observed by NVIDIA
# Dynamic Boost (nvtopps PowerSlider events).
POWER_MODES = [
    {'guid': '961cc777-2547-4f9d-8174-7d86181b8a7a', 'label': '最佳能效'},
    {'guid': None, 'label': '平衡'},
    {'guid': 'ded574b5-45a0-4f42-8737-46345c09c238', 'label': '最佳性能'},
]
_api_instance = None


class PowerError(RuntimeError):
    pass


class GUID(C.Structure):
    _fields_ = [('Data1', W.DWORD), ('Data2', W.WORD), ('Data3', W.WORD),
                ('Data4', W.BYTE * 8)]


def _guid(value):
    return GUID.from_buffer_copy(uuid.UUID(value).bytes_le)


class _Windows:
    def __init__(self):
        self.dll = C.WinDLL('powrprof', use_last_error=True)
        self.kernel = C.WinDLL('kernel32', use_last_error=True)
        pointer = C.POINTER(GUID)
        self.dll.PowerGetActiveScheme.argtypes = [W.HKEY, C.POINTER(pointer)]
        self.dll.PowerGetActiveScheme.restype = W.DWORD
        self.dll.PowerSetActiveScheme.argtypes = [W.HKEY, pointer]
        self.dll.PowerSetActiveScheme.restype = W.DWORD
        self.dll.PowerGetEffectiveOverlayScheme.argtypes = [pointer]
        self.dll.PowerGetEffectiveOverlayScheme.restype = W.DWORD
        self.dll.PowerSetActiveOverlayScheme.argtypes = [GUID]
        self.dll.PowerSetActiveOverlayScheme.restype = W.DWORD
        for prefix in ('AC', 'DC'):
            read = getattr(self.dll, f'PowerRead{prefix}ValueIndex')
            read.argtypes = [W.HKEY, pointer, pointer, pointer, C.POINTER(W.DWORD)]
            read.restype = W.DWORD
            write = getattr(self.dll, f'PowerWrite{prefix}ValueIndex')
            write.argtypes = [W.HKEY, pointer, pointer, pointer, W.DWORD]
            write.restype = W.DWORD
        self.kernel.LocalFree.argtypes = [W.HLOCAL]
        self.kernel.LocalFree.restype = W.HLOCAL

    def active(self):
        pointer = C.POINTER(GUID)()
        code = self.dll.PowerGetActiveScheme(None, C.byref(pointer))
        if code:
            raise PowerError(f'无法读取当前电源计划（{code}）。')
        try:
            return str(uuid.UUID(bytes_le=bytes(pointer.contents)))
        finally:
            self.kernel.LocalFree(C.cast(pointer, W.HLOCAL))

    def overlay(self):
        value = GUID()
        code = self.dll.PowerGetEffectiveOverlayScheme(C.byref(value))
        if code:
            raise PowerError(f'无法确认当前电源模式（{code}），停止修改以免被覆盖。')
        result = str(uuid.UUID(bytes_le=bytes(value)))
        return None if result == '00000000-0000-0000-0000-000000000000' else result

    def activate_overlay(self, overlay):
        code = self.dll.PowerSetActiveOverlayScheme(_guid(overlay or '00000000-0000-0000-0000-000000000000'))
        if code:
            raise PowerError(f'无法重新应用当前电源模式（{code}）。')

    def overlay_read(self, overlay, scope, key):
        # PowerRead*ValueIndex can return a fallback default for an absent
        # overlay entry. Require an explicit per-side override before using it.
        import winreg
        if key in EXTRA_SETTINGS:
            return None
        root = r'SYSTEM\CurrentControlSet\Control\Power'
        paths = [root + rf'\User\PowerSchemes\{overlay}\{SUBGROUP}\{SETTINGS[key]}',
                 root + rf'\PowerSettings\{SUBGROUP}\{SETTINGS[key]}\DefaultPowerSchemeValues\{overlay}']
        names = [scope.upper() + 'SettingIndex', 'Prov' + scope.title() + 'SettingIndex']
        for path in paths:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as handle:
                    for name in names:
                        try:
                            _, kind = winreg.QueryValueEx(handle, name)
                            if kind != winreg.REG_DWORD:
                                raise PowerError('电源模式覆盖值类型不正确。')
                            return self.read(overlay, scope, key)
                        except FileNotFoundError:
                            pass
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise PowerError('无法确认电源模式覆盖来源：' + str(exc)) from exc
        return None

    def read(self, plan, scope, key):
        subgroup = EXTRA_SETTINGS.get(key, (SUBGROUP,))[0]
        values = [_guid(value) for value in (plan, subgroup, SETTINGS[key])]
        output = W.DWORD()
        function = getattr(self.dll, f'PowerRead{scope.upper()}ValueIndex')
        code = function(None, *(C.byref(value) for value in values), C.byref(output))
        if code in (2, 3):
            return None
        if code:
            raise PowerError(f'无法读取 {scope}/{key}（{code}）。')
        return int(output.value)

    def write(self, plan, scope, key, value):
        subgroup = EXTRA_SETTINGS.get(key, (SUBGROUP,))[0]
        values = [_guid(item) for item in (plan, subgroup, SETTINGS[key])]
        function = getattr(self.dll, f'PowerWrite{scope.upper()}ValueIndex')
        code = function(None, *(C.byref(item) for item in values), value)
        if code:
            raise PowerError(f'无法写入 {scope}/{key}（{code}）。')

    def activate(self, plan):
        value = _guid(plan)
        code = self.dll.PowerSetActiveScheme(None, C.byref(value))
        if code:
            raise PowerError(f'无法应用处理器设置（{code}）。')


def _api():
    global _api_instance
    if _api_instance is None:
        _api_instance = _Windows()
    return _api_instance


def get_overlay_guid():
    """Read only the current Windows power-mode overlay GUID."""
    return _api().overlay()


def set_power_mode(overlay_guid):
    """Switch the Windows power mode of the current supply and verify readback."""
    if isinstance(overlay_guid, str):
        overlay_guid = overlay_guid.lower()
        if overlay_guid == '00000000-0000-0000-0000-000000000000':
            overlay_guid = None
    labels = {item['guid']: item['label'] for item in POWER_MODES}
    if overlay_guid not in labels:
        raise PowerError('只支持最佳能效、平衡、最佳性能三种 Windows 电源模式。')
    api = _api()
    if not hasattr(api, 'activate_overlay'):
        raise PowerError('当前系统不支持切换 Windows 电源模式。')
    before = api.overlay()
    if before != overlay_guid:
        api.activate_overlay(overlay_guid)
    actual = api.overlay()
    if actual != overlay_guid:
        raise PowerError('Windows 电源模式切换后读回不一致；当前电源计划可能锁定了电源模式'
                         '（请使用“平衡”电源计划）。')
    return {'operation': 'power_mode', 'overlay_guid': actual, 'previous_guid': before,
            'label': labels[actual], 'changed': before != actual}


def _scope(value):
    if value not in ('ac', 'dc'):
        raise PowerError('请选择电池或接通电源。')
    return value


def _path(plan, scope):
    return BACKUPS / f'{plan}_{scope}.json'


def _load(plan, scope):
    path = _path(plan, scope)
    if not path.exists():
        return {'version': 1, 'plan_guid': plan, 'scope': scope, 'entries': {}, 'pending': None}
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        if (state['version'] != 1 or state['plan_guid'] != plan
                or state['scope'] != scope or not isinstance(state['entries'], dict)):
            raise ValueError('identity')
        for key, entry in state['entries'].items():
            if key not in SETTINGS or not isinstance(entry, dict):
                raise ValueError('setting')
            for name in ('original', 'expected'):
                if not _valid_value(key, entry[name]):
                    raise ValueError('value')
            if type(entry['managed']) is not bool:
                raise ValueError('ownership')
        pending = state.get('pending')
        if pending is not None:
            if not isinstance(pending, dict) or set(pending) != {'before', 'target'}:
                raise ValueError('pending')
            if not all(isinstance(pending[name], dict) for name in ('before', 'target')):
                raise ValueError('pending maps')
            if set(pending['before']) != set(pending['target']):
                raise ValueError('pending keys')
            for name in ('before', 'target'):
                for key, value in pending[name].items():
                    if key not in state['entries'] or not _valid_value(key, value):
                        raise ValueError('pending values')
        return state
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise PowerError(f'处理器设置备份不可用，请保留文件并检查：{path}') from error


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_values(plan, scope):
    return {key: _api().read(plan, scope, key) for key in SETTINGS}


def _parse_cpu_sets(data):
    """SDK SYSTEM_CPU_SET_INFORMATION: Size 0, Type 4, Group 12, Core 15, Class 18."""
    classes, seen, offset = {}, {}, 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError('CPU-set header is truncated')
        size, kind = struct.unpack_from('<II', data, offset)
        if size < 8 or size > len(data) - offset:
            raise ValueError('CPU-set record has an invalid size')
        if kind == 0:  # CpuSetInformation; ignore future unrelated record types.
            if size < 32:
                raise ValueError('CPU-set record is shorter than the SDK structure')
            group, logical, core = struct.unpack_from('<HBB', data, offset + 12)
            efficiency = data[offset + 18]
            logical_id, core_id = (group, logical), (group, core)
            identity = (efficiency, core_id)
            if logical_id in seen and seen[logical_id] != identity:
                raise ValueError('CPU-set logical processor has conflicting identities')
            seen[logical_id] = identity
            physical, threads = classes.setdefault(efficiency, (set(), set()))
            physical.add(core_id)
            threads.add(logical_id)
        offset += size
    return tuple((efficiency, len(physical), len(threads))
                 for efficiency, (physical, threads) in sorted(classes.items()))


@lru_cache(maxsize=1)
def _core_class_counts():
    """Read topology once per process; absence/failure never blocks power settings."""
    try:
        function = C.WinDLL('kernel32', use_last_error=True).GetSystemCpuSetInformation
        function.argtypes = [C.c_void_p, W.ULONG, C.POINTER(W.ULONG), W.HANDLE, W.ULONG]
        function.restype = W.BOOL
        needed = W.ULONG()
        if not function(None, 0, C.byref(needed), None, 0) and C.get_last_error() != 122:
            return ()
        for _ in range(2):
            if not 1 <= needed.value <= 1024 * 1024:
                return ()
            buffer = C.create_string_buffer(needed.value)
            if function(buffer, len(buffer), C.byref(needed), None, 0):
                if needed.value > len(buffer):
                    return ()
                return _parse_cpu_sets(buffer.raw[:needed.value])
            if C.get_last_error() != 122:
                return ()
    except (AttributeError, OSError, ValueError):
        pass
    return ()


def snapshot():
    plan = _api().active()
    values = {scope: _read_values(plan, scope) for scope in ('ac', 'dc')}
    for items in values.values():
        items.update({alias: items[key] for alias, key in ADVANCED_ALIASES.items()})
    available, warnings = {}, []
    for scope in ('ac', 'dc'):
        try:
            state = _load(plan, scope)
            available[scope] = bool(state.get('pending')) or any(
                entry['managed'] for entry in state['entries'].values())
        except PowerError as error:
            available[scope] = False
            warnings.append(str(error))
    capabilities = {scope: {key: value is not None for key, value in items.items()}
                    for scope, items in values.items()}
    for scope, items in values.items():
        capabilities[scope]['scheduling'] = (
            items['scheduling'] is not None and items['scheduling_short'] is not None)
    record = {'plan_guid': plan, 'values': values, 'capabilities': capabilities,
            'boost_options': BOOST_OPTIONS, 'sync_class1': SYNC_CLASS1,
            'scheduling_options': SCHEDULING_OPTIONS,
            'settings_meta': SETTINGS_META,
            'core_classes': [{'efficiency_class': efficiency, 'physical_cores': physical,
                              'logical_processors': logical}
                             for efficiency, physical, logical in _core_class_counts()],
            'restore_available': available, 'warnings': warnings,
            'note': '这是当前电源计划的设置；Windows 电源模式或厂商策略可能覆盖实际行为。'}
    if hasattr(_api(), 'overlay'):
        import power_effective
        power_effective.enrich(record)
    return record


def _validate(values, current):
    if not isinstance(values, dict) or not values:
        raise PowerError('没有需要应用的处理器设置。')
    result = {}

    def assign(key, value):
        if key in result and result[key] != value:
            raise PowerError(f'{key} 收到相互冲突的设置；常用同步项与高级独立项请保持一致。')
        result[key] = value

    for key, value in values.items():
        physical = ADVANCED_ALIASES.get(key, key)
        if physical not in SETTINGS:
            raise PowerError(f'不支持的处理器设置：{key}。')
        if not _valid_value(physical, value):
            meta = PHYSICAL_META[physical]
            raise PowerError(f'{key} 必须符合 {meta["min"]}–{meta["max"]} 的整数或列出的选项。')
        if current[physical] is None:
            raise PowerError(f'当前系统不支持 {key}。')
        if key == 'scheduling' and (value not in (2, 4, 5)
                                      or current['scheduling_short'] is None):
            raise PowerError('调度偏好仅支持自动、偏高效、偏高性能，且长短线程设置必须均可用。')
        assign(physical, value)
        sibling = SYNC_CLASS1.get(key)
        if sibling and current[sibling] is not None:
            assign(sibling, value)
        if key == 'scheduling':
            assign('scheduling_short', value)
    _validate_restored_ranges(current | result, changed=result)
    return result


def _limit(key):
    return PHYSICAL_META[ADVANCED_ALIASES.get(key, key)]['max']


def _valid_value(key, value):
    key = ADVANCED_ALIASES.get(key, key)
    meta = PHYSICAL_META[key]
    if type(value) is not int or not meta['min'] <= value <= meta['max']:
        return False
    if meta['options'] and value not in {item['value'] for item in meta['options']}:
        return False
    if (key.startswith('frequency') or key == 'short_threshold') and 0 < value < 100:
        return False
    return True


def _active_plan(expected=None):
    plan = _api().active()
    if expected is not None and plan.lower() != str(expected).lower():
        raise PowerError('当前电源计划已改变，请刷新后重试。')
    return plan


def _transaction(plan, scope, before, target, previous, updated, operation):
    """Journal before mutation, verify each write, and roll back only owned values."""
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    archive = BACKUPS / f'{plan}_{scope}_{stamp}_{uuid.uuid4().hex[:6]}.json'
    record = {'operation': operation, 'plan_guid': plan, 'scope': scope,
              'before': before, 'target': target, 'previous_state': previous}
    pending = updated | {'pending': {'before': before, 'target': target}}
    try:
        _save(archive, record)
        _save(_path(plan, scope), pending)
    except OSError as error:
        raise PowerError('无法保存处理器设置备份；没有写入电源设置。') from error
    attempted = []
    try:
        _active_plan(plan)
        for key, value in target.items():
            if _api().read(plan, scope, key) != before[key]:
                raise PowerError(f'{key} 已被其他程序修改，请刷新后重试。')
            attempted.append(key)
            _api().write(plan, scope, key, value)
            if _api().read(plan, scope, key) != value:
                raise PowerError(f'{key} 写入读回不一致。')
        _active_plan(plan)
        _api().activate(plan)
        for key, value in target.items():
            if _api().read(plan, scope, key) != value:
                raise PowerError(f'{key} 应用后被其他策略更改。')
        _save(_path(plan, scope), updated | {'pending': None})
    except (PowerError, OSError) as error:
        failures = []
        for key in reversed(attempted):
            try:
                actual = _api().read(plan, scope, key)
                if actual == target[key]:
                    _api().write(plan, scope, key, before[key])
                elif actual != before[key]:
                    raise PowerError('已被其他程序修改')
                if _api().read(plan, scope, key) != before[key]:
                    raise PowerError('恢复读回不一致')
            except PowerError as rollback_error:
                failures.append(f'{key}: {rollback_error}')
        try:
            if _api().active() == plan:
                _api().activate(plan)
            if not failures:
                _save(_path(plan, scope), previous)
        except (PowerError, OSError) as rollback_error:
            failures.append(str(rollback_error))
        detail = ('已回滚本次修改。' if not failures else
                  '部分恢复未完成，备份已保留：' + '; '.join(failures))
        raise PowerError(f'{error} {detail}') from error
    return str(archive)


def apply(scope, values, plan_guid=None, overlay_guid='unchecked'):
    if hasattr(_api(), 'overlay'):
        import power_effective
        return power_effective.apply(scope, values, plan_guid, overlay_guid)
    return _apply_base(scope, values, plan_guid)


def _apply_base(scope, values, plan_guid=None):
    scope = _scope(scope)
    plan = _active_plan(plan_guid)
    current = _read_values(plan, scope)
    requested = _validate(values, current)
    previous = _load(plan, scope)
    if previous.get('pending'):
        raise PowerError('上一次处理器设置未完成，请先点击恢复设置。')
    entries = {key: dict(value) for key, value in previous['entries'].items()}
    # An explicit user adjustment starts from what Windows reports now, even if
    # another tool changed it; restore() stays strict about external changes.
    target = {key: value for key, value in requested.items() if value != current[key]}
    for key, value in target.items():
        entry = entries.get(key)
        original = entry['original'] if entry and entry['managed'] else current[key]
        if not _valid_value(key, original):
            raise PowerError(f'{key} 当前原值不在已验证范围，保留原值，不写入。')
        entries[key] = {'original': original, 'expected': value, 'managed': value != original}
    result = {'operation': 'apply', 'scope': scope, 'plan_guid': plan,
              'changed': target, 'backup': None, 'warnings': []}
    if target:
        updated = previous | {'entries': entries}
        result['backup'] = _transaction(plan, scope,
            {key: current[key] for key in target}, target, previous, updated, 'apply')
    return result


def restore(scope, plan_guid=None, overlay_guid='unchecked'):
    if hasattr(_api(), 'overlay'):
        import power_effective
        return power_effective.restore(scope, plan_guid, overlay_guid)
    return _restore_base(scope, plan_guid)


def _restore_base(scope, plan_guid=None):
    scope = _scope(scope)
    plan = _active_plan(plan_guid)
    previous = _load(plan, scope)
    current = _read_values(plan, scope)
    entries = {key: dict(value) for key, value in previous['entries'].items()}
    target, conflicts = {}, {}
    pending = previous.get('pending') or {}
    for key, entry in entries.items():
        if not entry['managed'] and key not in pending.get('before', {}):
            continue
        actual = current[key]
        accepted = [entry['expected']]
        if key in pending.get('before', {}):
            accepted.append(pending['before'][key])
        if actual == entry['original']:
            entry['managed'] = False
        elif actual not in accepted:
            conflicts[key] = '已被其他程序修改，保留当前值。'
        else:
            target[key] = entry['original']
            entry['expected'] = entry['original']
            entry['managed'] = False
    _validate_restored_ranges(current | target, changed=target)
    updated = previous | {'entries': entries, 'pending': None}
    result = {'operation': 'restore', 'scope': scope, 'plan_guid': plan,
              'changed': target, 'conflicts': conflicts, 'backup': None, 'warnings': []}
    if target:
        result['backup'] = _transaction(plan, scope,
            {key: current[key] for key in target}, target, previous, updated, 'restore')
    elif previous['entries']:
        _save(_path(plan, scope), updated)
    return result


def _validate_restored_ranges(values, changed=None):
    pairs = [
        ('min', 'max', '最低处理器状态不能高于最高状态'),
        ('min1', 'max1', '第 1 类最低处理器状态不能高于最高状态'),
        ('parking', 'parking_max0', '最低不停车比例不能高于最高不停车比例'),
        ('parking1', 'parking_max1', '第 1 类最低不停车比例不能高于最高不停车比例'),
        ('decrease_threshold0', 'increase_threshold0', '降低阈值不能高于提升阈值'),
        ('decrease_threshold1', 'increase_threshold1', '第 1 类降低阈值不能高于提升阈值'),
    ]
    for low, high, message in pairs:
        if changed is not None and not ({low, high} & set(changed)):
            continue
        left, right = values.get(low), values.get(high)
        if left is not None and right is not None and left > right:
            raise PowerError(message + '；请检查同类配对参数，未写入。')

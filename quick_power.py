"""One-click Windows CPU preferences using cpu_power's existing backup/restore.

Only changes the selected AC/DC side of the current plan. No OEM hardware,
services, background worker, or firmware writes are involved here.
"""
import ctypes as C
from ctypes import wintypes as W
import threading

import cpu_power

_LOCK = threading.RLock()
_UNSET = object()


# Tuned for AMD Ryzen AI 9 HX 370: Windows class 1 = 4x Zen 5 (8T, high
# clocks), class 0 = 8x Zen 5c (16T). CPPC v2 autonomous control is active, so
# EPP/boost/min/max/parking/scheduling are the settings that actually matter;
# traditional P-state thresholds are ignored by the firmware.
#   values      : written to the selected supply (AC or DC)
#   ac / dc     : per-supply overrides merged on top of values
#   power_mode  : Windows power mode switched first when the selected supply is
#                 the live supply (overlay only applies to the current supply).
PRESETS = {
    'performance': {'label': '游戏 / 性能', 'power_mode': 'ded574b5-45a0-4f42-8737-46345c09c238',
        'values': {'boost': 2, 'epp': 10, 'min': 5, 'max': 100, 'parking': 100,
                   'frequency0': 0, 'frequency1': 0,
                   # Prefer the 4 Zen 5 cores for heavy game threads but let
                   # extra threads spill onto the Zen 5c cluster (value 1
                   # would trap them on 4 cores); short bursts go automatic so
                   # background work stops pre-empting game threads.
                   'scheduling_long': 2, 'scheduling_short': 5,
                   'pcie_aspm': 0}},
    'daily': {'label': '日常均衡', 'power_mode': None,
        'values': {'boost': 5, 'epp': 45, 'min': 5, 'max': 100, 'parking': 100,
                   'frequency0': 0, 'frequency1': 0,
                   'scheduling_long': 5, 'scheduling_short': 5},
        'ac': {'pcie_aspm': 0}, 'dc': {'pcie_aspm': 1}},
    'battery': {'label': '离电续航', 'power_mode': '961cc777-2547-4f9d-8174-7d86181b8a7a',
        'values': {'boost': 0, 'epp': 80, 'min': 5, 'max': 100, 'parking': 0,
                   'frequency0': 0, 'frequency1': 0,
                   'scheduling_long': 4, 'scheduling_short': 5, 'pcie_aspm': 2}},
    # Keep existing maximum-state/frequency limits. This profile targets input
    # hints and autonomous CPPC, rather than making already-low caps less strict.
    'light': {'label': '轻载省电', 'power_mode': '961cc777-2547-4f9d-8174-7d86181b8a7a',
        'values': {'boost': 0, 'epp': 100, 'min': 0,
        'parking': 0, 'autonomous': 1, 'scheduling_long': 4, 'scheduling_short': 4,
        'latency_perf0': 0, 'latency_perf1': 0,
        'latency_epp0': 100, 'latency_epp1': 100,
        'latency_unpark0': 0, 'latency_unpark1': 0, 'pcie_aspm': 2}},
}
SCOPE_LABELS = {'ac': '插电', 'dc': '电池'}
POWER_MODES = cpu_power.POWER_MODES
_power_status = None


def preset_values(name, scope):
    preset = PRESETS[name]
    return dict(preset['values']) | dict(preset.get(scope, {}))


class QuickPowerError(RuntimeError):
    pass


class _PowerStatus(C.Structure):
    _fields_ = [(name, W.BYTE) for name in ('ac', 'flags', 'percent', 'saver')] + [
        ('seconds', W.DWORD), ('full_seconds', W.DWORD)]


def _current_scope():
    """One cached Kernel32 binding; no battery device/driver polling."""
    global _power_status
    if _power_status is None:
        function = C.WinDLL('kernel32', use_last_error=True).GetSystemPowerStatus
        function.argtypes = [C.POINTER(_PowerStatus)]
        function.restype = W.BOOL
        _power_status = function
    status = _PowerStatus()
    if not _power_status(C.byref(status)):
        raise QuickPowerError('无法读取当前供电状态，请明确选择电池或插电。')
    return {0: 'dc', 1: 'ac'}.get(status.ac)


def _scope(value):
    value = _current_scope() if value is None else value
    if value not in SCOPE_LABELS:
        raise QuickPowerError('供电状态未知，请明确选择电池或插电。')
    return value


def current_scope():
    """Live supply ('ac'/'dc') or None; never raises (UI default only)."""
    try:
        return _current_scope()
    except (OSError, QuickPowerError):
        return None


def settings_text(scope, mode, values):
    if scope not in SCOPE_LABELS:
        return '当前供电未知'
    parts = [SCOPE_LABELS[scope] + '供电', mode]
    if values.get('epp') is not None:
        parts.append(f"节能偏好 {values['epp']}")
    if values.get('max') is not None:
        parts.append(f"最高处理器状态 {values['max']}%")
    return ' · '.join(filter(None, parts))


def current_settings_text():
    import power_effective
    scope = _current_scope()
    if scope not in SCOPE_LABELS:
        return '当前供电未知'
    api = cpu_power._api()
    overlay = api.overlay()
    values, _ = power_effective.resolve(api.active(), scope, overlay, ('epp', 'max'))
    return settings_text(scope, power_effective.MODE_NAMES.get(overlay, '自定义电源模式'), values)


def _summary(values):
    boost = {item['value']: item['label'] for item in cpu_power.BOOST_OPTIONS}
    scheduling = {item['value']: item['label'] for item in cpu_power.FULL_SCHEDULING_OPTIONS}
    text = []
    for key, value in values.items():
        if key == 'boost':
            text.append(boost[value])
        elif key == 'epp':
            text.append(f'节能偏好 {value}')
        elif key == 'max':
            text.append(f'最高处理器状态 {value}%')
        elif key == 'min':
            text.append(f'最低处理器状态 {value}%')
        elif key == 'autonomous':
            text.append('自主性能控制' + ('开启' if value else '关闭'))
        elif key == 'latency_perf0':
            text.append('取消交互提示的额外性能请求' if value == 0 else f'交互性能请求 {value}%')
        elif key == 'latency_epp0':
            text.append(f'交互节能偏好 {value}')
        elif key == 'latency_unpark0':
            text.append('取消交互提示的额外核心唤醒下限' if value == 0 else f'交互不停车比例 {value}%')
        elif key == 'parking':
            text.append('允许核心停车' if value == 0 else f'最低不停车比例 {value}%')
        elif key == 'frequency0':
            text.append('清除频率上限' if value == 0 else f'频率上限 {value} MHz')
        elif key == 'pcie_aspm':
            text.append('PCIe 链路节能：' + ('关闭', '中等', '最大')[value])
        elif key == 'scheduling_long':
            text.append('长任务：' + scheduling[value])
        elif key == 'scheduling_short':
            text.append('短任务：' + scheduling[value])
        elif key == 'scheduling':
            text.append('核心调度：' + scheduling[value])
    return '；'.join(text)


def _supported(record, scope, values):
    capabilities = record['capabilities'][scope]
    return {key: value for key, value in values.items() if capabilities.get(key)}


def snapshot():
    record = cpu_power.snapshot()
    try:
        scope = _current_scope()
        error = None if scope else '供电状态未知，请明确选择电池或插电。'
    except (OSError, QuickPowerError) as exc:
        scope, error = None, str(exc)
    presets = []
    for name, preset in PRESETS.items():
        values = preset_values(name, scope or 'ac')
        presets.append({'name': name, 'label': preset['label'], 'values': values,
                        'power_mode': preset.get('power_mode'),
                        'summary': _summary(values),
                        'supported_values': {side: _supported(record, side, preset_values(name, side))
                                             for side in SCOPE_LABELS}})
    return {**record, 'scope': scope, 'presets': presets, 'error': error,
            'power_modes': POWER_MODES}


def _feedback(operation, scope, result, **extra):
    try:
        readback, error = snapshot(), None
    except Exception as exc:
        readback, error = None, str(exc)
    return {'operation': operation, 'scope': scope, 'result': result,
            'readback': readback, 'readback_error': error, **extra}


def set_power_mode(overlay_guid):
    """Switch the Windows power mode (current supply) and return fresh readback."""
    with _LOCK:
        result = cpu_power.set_power_mode(overlay_guid)
        return _feedback('power_mode', current_scope(), result,
                         summary='Windows 电源模式：' + result['label'] + '（当前供电，已读回）')


def apply_preset(name, scope=None, switch_power_mode=True):
    if not isinstance(name, str) or name not in PRESETS:
        raise QuickPowerError('请选择游戏、日常、续航或轻载省电方案。')
    with _LOCK:
        scope = _scope(scope)
        preset = PRESETS[name]
        initial_live = current_scope()
        previous_overlay = _UNSET
        mode_note = ''
        mode_switched = False
        if switch_power_mode and 'power_mode' in preset and scope == initial_live:
            try:
                previous_overlay = cpu_power.get_overlay_guid()
            except Exception:
                previous_overlay = _UNSET
            try:
                if previous_overlay == _UNSET or previous_overlay != preset['power_mode']:
                    mode = cpu_power.set_power_mode(preset['power_mode'])
                    mode_switched = True
                else:
                    label = next((m['label'] for m in POWER_MODES
                                  if m['guid'] == preset['power_mode']), preset['power_mode'])
                    mode = {'label': label}
                mode_note = f"Windows 电源模式 {mode['label']}；"
            except cpu_power.PowerError as exc:
                raise QuickPowerError('Windows 电源模式切换失败，未写入处理器设置：' + str(exc)) from exc
        record = cpu_power.snapshot()
        if current_scope() != initial_live:
            if mode_switched and previous_overlay is not _UNSET:
                try:
                    cpu_power.set_power_mode(previous_overlay)
                except Exception:
                    pass
            raise QuickPowerError('供电状态在操作中已变化，未写入处理器设置，请重新选择供电。')
        wanted = preset_values(name, scope)
        requested = _supported(record, scope, wanted)
        if not requested:
            if mode_switched and previous_overlay is not _UNSET:
                try:
                    cpu_power.set_power_mode(previous_overlay)
                except Exception:
                    pass
            raise QuickPowerError('当前电源计划没有可用的处理器调节项。')
        extra = {'overlay_guid': record['overlay_guid']} if 'overlay_guid' in record else {}
        try:
            result = cpu_power.apply(scope, requested, plan_guid=record['plan_guid'], **extra)
        except Exception as exc:
            rollback_note = ''
            if mode_switched and previous_overlay is not _UNSET:
                try:
                    cpu_power.set_power_mode(previous_overlay)
                    rollback_note = '；已恢复原 Windows 电源模式。'
                except Exception as rollback_error:
                    rollback_note = f'；原 Windows 电源模式恢复失败：{rollback_error}'
            raise QuickPowerError(str(exc) + rollback_note) from exc
        return _feedback('apply', scope, result, preset=name, requested=requested,
                         skipped=[key for key in wanted if key not in requested],
                         summary=f'{SCOPE_LABELS[scope]} · {preset["label"]}：' + mode_note + _summary(requested)
                         + ('；配置已读回核对。' if result.get('verification') else ''))


def restore(scope=None):
    with _LOCK:
        scope = _scope(scope)
        record = cpu_power.snapshot()
        result = cpu_power.restore(scope, plan_guid=record['plan_guid'])
        summary = f'{SCOPE_LABELS[scope]}：已恢复可确认的首次原值。'
        if result.get('conflicts'):
            summary += '外部修改的项目保留当前值。'
        return _feedback('restore', scope, result, summary=summary,
                         conflicts=result.get('conflicts', {}))

"""On-demand PCIe link and GPU power-profile checks for SO6110 cut/restore.

Runs only around explicit cut and restore operations.  Reads the Razer EC
profile, Windows PnP PCIe link properties, NVIDIA NVML power limits and the
GPP9 configuration space; performs no writes and starts no polling threads.
"""
import ctypes as C
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
import uuid

PCI_LINK_GUID = '3ab22e31-8264-4b4e-9af5-a8d2d8e33e62'
PCI_LINK_PIDS = {'current_gen': 9, 'current_width': 10, 'max_gen': 11, 'max_width': 12}
GEN_LABELS = {1: '1.0', 2: '2.0', 3: '3.0', 4: '4.0', 5: '5.0', 6: '6.0'}
# Razer Blade 16 (2025) Performance mode: 135 W base TGP + up to 25 W Dynamic Boost.
# Keep a margin below the nominal 135 W reading to avoid rounding false positives.
PERFORMANCE_LIMIT_FLOOR_W = {2: 125.0, 7: 125.0}
POWER_RECHECK_DELAYS_S = (1, 2, 4, 4)
BASELINE_SCAN_LIMIT = 20


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _positive_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _error_text(part):
    if not isinstance(part, dict):
        return '不可用'
    return str(part.get('error') or part.get('skipped') or '不可用')


def ac_online():
    """Return True on AC, False on battery, or None if unknown."""
    class PowerStatus(C.Structure):
        _fields_ = [('ac_line', C.c_ubyte), ('battery_flag', C.c_ubyte),
                    ('battery_percent', C.c_ubyte), ('saved', C.c_ubyte),
                    ('battery_time', C.c_uint32), ('battery_full_time', C.c_uint32)]

    try:
        status = PowerStatus()
        if not C.windll.kernel32.GetSystemPowerStatus(C.byref(status)) or status.ac_line == 255:
            return None
        return status.ac_line == 1
    except Exception:
        return None


def read_profile():
    """Read the Razer EC thermal/performance profile without changing it."""
    try:
        import blade_control
    except Exception as exc:
        return {'available': False, 'error': str(exc)}
    controller = getattr(blade_control, '_controller', None)
    if controller is None:
        return {'available': False, 'error': '原厂性能模式控制器不可用。'}
    names = getattr(blade_control, 'READABLE_PERFORMANCE_MODES', {})
    try:
        lock = getattr(controller, '_lock', None)
        if lock is not None:
            lock.acquire()
        try:
            thermal = controller._thermal()
        finally:
            if lock is not None:
                lock.release()
        mode = thermal.get('mode')
        fan_mode = thermal.get('fan_mode')
        return {
            'available': True,
            'mode': mode,
            'name': names.get(mode, f'模式 {mode}'),
            'fan_mode': fan_mode,
            'fan_name': {0: '自动', 1: '手动'}.get(fan_mode, str(fan_mode)),
        }
    except Exception as exc:
        return {'available': False, 'error': str(exc)}
    finally:
        try:
            blade_control.release_channel()
        except Exception:
            pass


def _nvidia_instance():
    try:
        import device_identity
        import gpu_runtime
        identity = device_identity.get_identity()
        matches = [item for item in (identity.get('nvidia_functions') or [])
                   if gpu_runtime.pci_identity(item) == gpu_runtime.NVIDIA]
        return matches[0] if len(matches) == 1 else None
    except Exception:
        return None


def read_pnp_link(instance=None):
    """Read Windows' reported PCIe link generation/width for the dGPU node."""
    instance = instance or _nvidia_instance()
    if not instance:
        return {'available': False, 'error': '未找到唯一的 NVIDIA 设备实例。'}
    try:
        import device_identity
        import gpu_runtime
        api = gpu_runtime.WindowsDevices()
        dev = api._locate(instance)
        key = device_identity.Key()
        C.memmove(C.byref(key), uuid.UUID(PCI_LINK_GUID).bytes_le, 16)
        result = {'available': True, 'source': 'Windows PnP'}
        for name, pid in PCI_LINK_PIDS.items():
            key.pid = pid
            value, kind, size = C.c_uint(), C.c_uint(), C.c_uint(4)
            code = api.cm.CM_Get_DevNode_PropertyW(
                dev, C.byref(key), C.byref(kind), C.byref(value), C.byref(size), 0)
            if code or kind.value not in (6, 7) or size.value != 4:
                raise RuntimeError(f'PCIe 链路属性 {pid} 读取失败（CONFIGRET=0x{code:X}）。')
            result[name] = value.value
        return result
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


def read_nvml_power(instance=None):
    """Read NVML power limits and link state; opens and closes NVML once."""
    instance = instance or _nvidia_instance()
    if not instance:
        return {'available': False, 'error': '未找到唯一的 NVIDIA 设备实例。'}
    try:
        import gpu_runtime
        import system_monitor
        sensor = system_monitor.GpuSensor()
        sensor.api = gpu_runtime.WindowsDevices()
        sensor.instance = instance
    except Exception as exc:
        return {'available': False, 'error': str(exc)}
    try:
        sensor._open()
        dll, handle = sensor.dll, sensor.handle

        def read(name, result_type=C.c_uint):
            function = getattr(dll, 'nvmlDeviceGet' + name, None)
            if function is None:
                return None
            function.argtypes = [C.c_void_p, C.POINTER(result_type)]
            function.restype = C.c_uint
            value = result_type()
            return value.value if function(handle, C.byref(value)) == 0 else None

        def watts(milliwatts):
            return round(milliwatts / 1000.0, 2) if milliwatts is not None else None

        result = {'available': True, 'source': 'NVIDIA NVML'}
        values = {
            'current_limit_w': read('PowerManagementLimit'),
            'enforced_limit_w': read('EnforcedPowerLimit'),
            'default_limit_w': read('PowerManagementDefaultLimit'),
            'power_draw_w': read('PowerUsage'),
        }
        for key, value in values.items():
            if value is not None:
                result[key] = watts(value)
        try:
            minimum, maximum = C.c_uint(), C.c_uint()
            function = dll.nvmlDeviceGetPowerManagementLimitConstraints
            function.argtypes = [C.c_void_p, C.POINTER(C.c_uint), C.POINTER(C.c_uint)]
            function.restype = C.c_uint
            if function(handle, C.byref(minimum), C.byref(maximum)) == 0:
                result['min_limit_w'] = watts(minimum.value)
                result['max_limit_w'] = watts(maximum.value)
        except Exception:
            pass
        width = read('CurrPcieLinkWidth')
        generation = read('CurrPcieLinkGeneration')
        if width is not None:
            result['link_width'] = width
        if generation is not None:
            result['link_gen'] = generation
        return result
    except Exception as exc:
        return {'available': False, 'error': str(exc)}
    finally:
        try:
            sensor.close()
        except Exception:
            pass


def _gpp9_summary(telemetry):
    if not isinstance(telemetry, dict) or telemetry.get('available') is not True:
        error = None
        if isinstance(telemetry, dict):
            error = telemetry.get('error') or telemetry.get('skipped')
            if not error and telemetry.get('errors'):
                error = telemetry['errors'][0]
        return {'available': False, 'error': str(error or 'GPP9 遥测不可用')}
    gpp9 = telemetry.get('gpp9') or {}
    status = gpp9.get('link_status') or {}
    control = gpp9.get('link_control') or {}
    capabilities = gpp9.get('link_capabilities') or {}
    slot = gpp9.get('slot_control') or {}
    tpnv = telemetry.get('tpnv') or {}
    return {
        'available': True,
        'backend': telemetry.get('backend'),
        'link_up': bool(status.get('link_up')),
        'link_training': bool(status.get('link_training')),
        'dllla': bool(status.get('dllla')),
        'width': _positive_int(status.get('width_code')),
        'speed_code': _positive_int(status.get('speed_code')),
        'speed_gen': GEN_LABELS.get(status.get('speed_code')),
        'max_width': _positive_int(capabilities.get('max_width')),
        'max_speed_code': _positive_int(capabilities.get('max_speed_code')),
        'max_speed_gen': GEN_LABELS.get(capabilities.get('max_speed_code')),
        'link_disable': control.get('link_disable'),
        'retrain': control.get('retrain'),
        'slot_dll_state_changed_enable': slot.get('dll_state_changed_enable'),
        'ptof': tpnv.get('ptof'),
        'timings_ms': tpnv.get('effective_ms'),
    }


def _width_sources(sample):
    widths = {}
    gpp9 = sample.get('gpp9') or {}
    pnp = sample.get('pnp') or {}
    nvml = sample.get('nvml') or {}
    for name, value in (('gpp9', gpp9.get('width')),
                        ('windows_pnp', pnp.get('current_width')),
                        ('nvml', nvml.get('link_width'))):
        value = _positive_int(value)
        if value is not None:
            widths[name] = value
    return widths


def _primary_width(sample):
    """GPP9 is the hardware link truth; driver-cached PnP/NVML values only fill gaps."""
    gpp9 = sample.get('gpp9') or {}
    if gpp9.get('available') is True:
        width = _positive_int(gpp9.get('width'))
        if width is not None:
            return width
    widths = _width_sources(sample)
    return min(widths.values()) if widths else None


def _link_telemetry(identity=None, root_instance=None, telemetry=None):
    if telemetry is not None:
        return telemetry
    try:
        import rail_telemetry
        return rail_telemetry.read_gpp9(identity=identity, root_instance=root_instance)
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


def capture_baseline(*, instance=None, identity=None, telemetry=None):
    """Capture link width/speed and the original Razer profile before power-off."""
    try:
        profile = read_profile()
        on_ac = ac_online()
        pnp = read_pnp_link(instance) if instance else {'available': False, 'skipped': 'no_instance'}
        nvml = read_nvml_power(instance) if instance else {'available': False, 'skipped': 'no_instance'}
        # NVML/PnP first wake the GPU so the GPP9 hardware link is readable.
        if telemetry is None:
            try:
                import device_identity
                identity = identity or device_identity.get_identity()
            except Exception:
                pass
            telemetry = _link_telemetry(identity=identity)
        gpp9 = _gpp9_summary(telemetry)
        sample = {'gpp9': gpp9, 'pnp': pnp, 'nvml': nvml}
        widths = _width_sources(sample)
        expected = _positive_int(gpp9.get('max_width'))
        return {
            'available': True,
            'time_utc': _now_iso(),
            'ac_online': on_ac,
            'profile': profile,
            'gpp9': gpp9,
            'pnp': pnp,
            'nvml': nvml,
            'observed_width': _primary_width(sample),
            'expected_width': expected,
            'width_sources': widths,
        }
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


def _source_text(widths):
    labels = {'gpp9': 'GPP9', 'windows_pnp': 'Windows', 'nvml': 'NVML'}
    return '，'.join(f'{labels.get(name, name)} x{value}' for name, value in widths.items())


def _power_reading(sample):
    nvml = sample.get('nvml') or {}
    profile = sample.get('profile') or {}
    reading = {
        'time_utc': sample.get('time_utc'), 'ac_online': sample.get('ac_online'),
        'mode': profile.get('mode') if profile.get('available') is True else None,
        'fan_mode': profile.get('fan_mode'), 'limit_source': None, 'limit_w': None,
    }
    if nvml.get('available') is True:
        for source in ('enforced', 'current'):
            value = nvml.get(source + '_limit_w')
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                reading.update(limit_source=source, limit_w=value)
                break
    return reading


def _power_sample(base, sample):
    """Compare like-for-like only. An AC floor can also stand alone without a baseline."""
    row = _power_reading(sample)
    mode, ac, limit = row['mode'], row['ac_online'], row['limit_w']
    floor = PERFORMANCE_LIMIT_FLOOR_W.get(mode) if ac is True and type(mode) is int else None
    row.update(expected_min_w=floor, threshold_w=None, status='unverified', reason=None)
    if limit is None:
        nvml = sample.get('nvml') or {}
        row['reason'] = ('未能读取 NVIDIA 功率上限，' + _error_text(nvml)
                         if nvml.get('available') is not True else 'NVML 未返回有效功率上限')
    elif type(ac) is not bool or type(mode) is not int:
        row['reason'] = '无法确认供电状态或雷蛇性能档位'
    elif not base:
        row['threshold_w'] = floor
        if floor is None:
            row['reason'] = '缺少关闭前的功率基线'
    elif base['ac_online'] is not ac:
        row['reason'] = '供电状态变化或原供电状态未知'
    elif type(base['mode']) is not int or base['mode'] != mode:
        row['reason'] = '性能档位变化或原档位未知'
    elif base['fan_mode'] != row['fan_mode']:
        row['reason'] = '风扇模式变化'
    elif base['limit_source'] != row['limit_source']:
        row['reason'] = 'NVML 功率上限读数类型变化或基线不可用'
    else:
        row['threshold_w'] = max(floor or 0, round(base['limit_w'] * 0.9, 3))
    if row['threshold_w'] is not None:
        row['status'] = 'ok' if limit >= row['threshold_w'] else 'low'
    return row


def _recheck_power(baseline, after, instance):
    """Retry a measured drop only. Reuse the original PCIe snapshot, never reopen the mapper."""
    base = _power_reading(baseline) if baseline else None
    samples = [_power_sample(base, after)]
    if not base or not instance or samples[0]['status'] != 'low':
        return samples
    after['link_time_utc'] = after['time_utc']
    for delay in POWER_RECHECK_DELAYS_S:
        time.sleep(delay)
        profile = read_profile()
        on_ac = ac_online()
        try:
            nvml = read_nvml_power(instance)
        except Exception as exc:
            # A failed retry must not discard the original link check or early readings.
            nvml = {'available': False, 'error': str(exc)}
        after.update(time_utc=_now_iso(), profile=profile, ac_online=on_ac, nvml=nvml)
        row = _power_sample(base, after)
        samples.append(row)
        if row['status'] == 'unverified' or row['status'] == samples[-2]['status'] == 'ok':
            break
    return samples


def assess(baseline, after, *, power_samples=None):
    """Compare a restore sample with the saved baseline and build warnings."""
    baseline = baseline if isinstance(baseline, dict) else {}
    after = after if isinstance(after, dict) else {}
    base_gpp = baseline.get('gpp9') or {}
    after_gpp = after.get('gpp9') or {}
    pnp = after.get('pnp') or {}
    nvml = after.get('nvml') or {}
    base_profile = baseline.get('profile') or {}
    after_profile = after.get('profile') or {}
    warnings = []
    headline = None

    def add(text, head=None):
        nonlocal headline
        text = str(text or '').strip()
        if text and text not in warnings:
            warnings.append(text)
        if head and headline is None:
            headline = str(head)

    # --- PCIe link width / readiness -------------------------------------
    widths = _width_sources(after)
    gpp9_available = after_gpp.get('available') is True
    gpp9_width = _positive_int(after_gpp.get('width')) if gpp9_available else None
    observed = gpp9_width if gpp9_width is not None else _primary_width(after)
    if observed is None:
        observed = _positive_int(after.get('observed_width'))
    before = (_primary_width(baseline)
              or _positive_int(baseline.get('observed_width'))
              or _positive_int((baseline.get('pnp') or {}).get('current_width'))
              or _positive_int((baseline.get('nvml') or {}).get('link_width')))
    expected = (_positive_int(after_gpp.get('max_width'))
                or _positive_int(base_gpp.get('max_width'))
                or _positive_int(after.get('expected_width'))
                or _positive_int(baseline.get('expected_width')))
    link_ready = None
    if not gpp9_available:
        add('未能读取 GPP9 链路状态：' + _error_text(after_gpp) + '。')
    else:
        link_ready = bool(after_gpp.get('link_up')) and not after_gpp.get('link_training')
        if after_gpp.get('link_training') is True:
            link_ready = False
            add('GPP9 链路仍在训练（Link Training=1）。',
                'GPP9 PCIe 链路仍在训练，请稍后复查或重启。')
        elif after_gpp.get('link_up') is not True:
            link_ready = False
            add('GPP9 链路未就绪（DLLLA 未置位）。',
                'GPP9 PCIe 链路未就绪，请稍后复查或重启。')
    link_ok = None
    if gpp9_width is not None and expected is not None and observed is not None:
        link_ok = observed >= expected
        if not link_ok:
            before_text = f'恢复前 x{before} → ' if before is not None else ''
            generation = after_gpp.get('max_speed_gen') or base_gpp.get('max_speed_gen')
            gen_text = f'（PCIe {generation}）' if generation else ''
            full = (f'PCIe 链路宽度降级：{before_text}恢复后 x{observed}'
                    f'（{_source_text(widths) or "宽度未知"}）；本机 GPP9 最高 x{expected}{gen_text}。'
                    '带宽与独显功率释放会受限，请重启电脑恢复后再测功率。')
            add(full, f'PCIe 链路降为 x{observed}（本机最高 x{expected}），请重启电脑恢复后再测功率。')
        elif before is not None and observed < before:
            add(f'PCIe 链路宽度由恢复前 x{before} 降为 x{observed}。',
                f'PCIe 链路宽度由 x{before} 降为 x{observed}，请重启电脑后再测功率。')
    if gpp9_available and link_ready is False:
        link_ok = False

    # --- Razer performance profile ---------------------------------------
    profile_ok = None
    if after_profile.get('available') is not True:
        add('未能读取雷蛇性能档位：' + _error_text(after_profile) + '。')
    elif base_profile.get('available') is True:
        profile_ok = (base_profile.get('mode') == after_profile.get('mode')
                      and base_profile.get('fan_mode') == after_profile.get('fan_mode'))
        if base_profile.get('mode') != after_profile.get('mode'):
            profile_ok = False
            add(f'Razer 性能档位在断电/恢复期间发生变化：'
                f'{base_profile.get("name")}（{base_profile.get("mode")}） → '
                f'{after_profile.get("name")}（{after_profile.get("mode")}）。',
                f'Razer 性能档位由 {base_profile.get("name")} 变为 {after_profile.get("name")}。')
        elif base_profile.get('fan_mode') != after_profile.get('fan_mode'):
            profile_ok = False
            add(f'Razer 风扇模式发生变化：{base_profile.get("fan_name")} → {after_profile.get("fan_name")}。')

    # --- NVIDIA power limit vs Razer profile / AC ------------------------
    base = _power_reading(baseline) if baseline else None
    samples = power_samples or [_power_sample(base, after)]
    last = samples[-1]
    limit, on_ac = last['limit_w'], last['ac_online']
    expected_min = last['expected_min_w']
    status = last['status']
    power_ok = {'ok': True, 'low': False, 'unverified': None}[status]
    power_note = None
    if len(samples) > 1:
        if status == 'unverified':
            status = 'interrupted'
            power_note = '功率复查中断，' + last['reason'] + '，无法确认功率上限是否恢复。'
            add(power_note, power_note)
        elif status == samples[-2]['status'] == 'ok':
            status = 'recovered'
            power_note = (f'NVIDIA 功率上限首读 {samples[0]["limit_w"]:g} W，'
                          f'复查连续两次达标，末次 {limit:g} W。')
        elif all(row['status'] == 'low' for row in samples):
            status = 'persistent_low'
            power_note = (f'NVIDIA 功率上限持续偏低，关闭前 {base["limit_w"]:g} W，'
                          f'复查后 {limit:g} W，低于检查阈值 {last["threshold_w"]:g} W。')
            add(power_note, power_note)
        else:
            status, power_ok = 'unstable', None
            power_note = (f'NVIDIA 功率上限波动，末次 {limit:g} W，'
                          '复查未连续两次达标，无法确认恢复。')
            add(power_note, power_note)
    elif status == 'unverified':
        power_note = last['reason'] + '，未比较功率基线。'
        if limit is None:
            add(power_note, 'NVIDIA 功率上限未能读取，请稍后复查。')
        elif base and base['limit_source'] != last['limit_source']:
            add(power_note, 'NVML 功率上限与关闭前无法比较。')
        elif on_ac is False and last['mode'] in PERFORMANCE_LIMIT_FLOOR_W:
            power_note = '电池供电，未校验性能模式基础功率。' + power_note
    elif status == 'low':
        if expected_min is not None and limit < expected_min:
            add(f'NVIDIA 功率上限偏低，当前 {limit:g} W，低于性能模式 135 W 基础功率。',
                f'功率上限仅 {limit:g} W，低于性能模式 135 W 基线。')
        else:
            detail = f'NVIDIA 功率上限由关闭前 {base["limit_w"]:g} W 降至 {limit:g} W。'
            add(detail, detail)

    link = {
        'ok': link_ok,
        'expected_width': expected,
        'observed_width': observed,
        'before_width': before,
        'sources': widths,
        'link_ready': link_ready,
        'link_up': after_gpp.get('link_up') if gpp9_available else None,
        'link_training': after_gpp.get('link_training') if gpp9_available else None,
        'speed_gen': after_gpp.get('speed_gen'),
        'max_speed_gen': after_gpp.get('max_speed_gen') or base_gpp.get('max_speed_gen'),
        'ptof': after_gpp.get('ptof') if after_gpp.get('ptof') is not None else base_gpp.get('ptof'),
    }
    return {
        'available': True,
        'ok': not warnings,
        'degraded': link_ok is False,
        'headline': headline,
        'warnings': warnings,
        'link': link,
        'profile': {
            'ok': profile_ok,
            'before': {key: base_profile.get(key) for key in ('available', 'mode', 'name', 'fan_mode', 'fan_name', 'error')
                       if key in base_profile} or None,
            'after': {key: after_profile.get(key) for key in ('available', 'mode', 'name', 'fan_mode', 'fan_name', 'error')
                      if key in after_profile} or None,
        },
        'power': {
            'ok': power_ok,
            'status': status,
            'baseline': base,
            'samples': samples,
            'threshold_w': last['threshold_w'],
            'limit_w': limit,
            'limit_source': last['limit_source'],
            'enforced_limit_w': nvml.get('enforced_limit_w'),
            'current_limit_w': nvml.get('current_limit_w'),
            'default_limit_w': nvml.get('default_limit_w'),
            'max_limit_w': nvml.get('max_limit_w'),
            'min_limit_w': nvml.get('min_limit_w'),
            'expected_min_w': expected_min,
            'power_draw_w': nvml.get('power_draw_w'),
            'on_ac': on_ac,
            'note': power_note,
        },
    }


def verify(record, *, instance=None, telemetry=None):
    """Capture post-restore state and compare it with the cut baseline."""
    record = record if isinstance(record, dict) else {}
    baseline = record.get('performance_baseline')
    if not isinstance(baseline, dict):
        baseline = None
    instance = instance or _nvidia_instance()
    profile = read_profile()
    on_ac = ac_online()
    pnp = read_pnp_link(instance) if instance else {'available': False, 'error': '未找到唯一的 NVIDIA 设备实例。'}
    nvml = read_nvml_power(instance) if instance else {'available': False, 'error': '未找到唯一的 NVIDIA 设备实例。'}
    # NVML/PnP first wake the GPU so the GPP9 hardware link is readable.
    if telemetry is None:
        telemetry = _link_telemetry(identity=record.get('identity'),
                                    root_instance=record.get('root_instance'))
    after = {
        'time_utc': _now_iso(),
        'ac_online': on_ac,
        'profile': profile,
        'pnp': pnp,
        'nvml': nvml,
        'gpp9': _gpp9_summary(telemetry),
    }
    power_samples = _recheck_power(baseline, after, instance)
    widths = _width_sources(after)
    expected = _positive_int(after['gpp9'].get('max_width'))
    if expected is None:
        expected = _positive_int(((baseline or {}).get('gpp9') or {}).get('max_width'))
    if expected is None:
        expected = _positive_int((baseline or {}).get('expected_width'))
    after['width_sources'] = widths
    after['observed_width'] = _primary_width(after)
    after['expected_width'] = expected
    check = assess(baseline, after, power_samples=power_samples)
    check.update(baseline=baseline, after=after, generated_utc=after['time_utc'])
    return check


def load_baseline(cut_record_path=None, op_id=None, folder=None, scan_limit=BASELINE_SCAN_LIMIT):
    """Find the newest cut baseline, preferring the record matching op_id."""
    folder = Path(folder) if folder is not None else Path(__file__).with_name('gpio_backups')
    candidates = []
    if cut_record_path:
        candidates.append(Path(cut_record_path))
    try:
        candidates.extend(sorted(folder.glob('*_cut.json'), reverse=True)[:max(0, int(scan_limit))])
    except OSError:
        pass
    seen, fallback = set(), None
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        baseline = data.get('performance_baseline')
        if not isinstance(baseline, dict) or baseline.get('available') is not True:
            continue
        if op_id and data.get('op_id') and str(data.get('op_id')) != str(op_id):
            continue
        entry = dict(baseline, source_record=key)
        if not op_id or str(data.get('op_id')) == str(op_id):
            return entry
        if fallback is None:
            fallback = entry
    return fallback

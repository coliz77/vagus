"""Windows runtime GPIO40/GPIO9 control for SO6110.

Uses an installed, verified GPIO backend.  It does not install a
driver, enable test signing, or change Secure Boot.  The existing ``gpu_power``
report remains read-only; explicit ``cut`` and ``restore`` calls perform the
GPIO sequence.
"""
import ctypes as C
import json
import os
from pathlib import Path
import threading
import uuid
from datetime import datetime, timezone

import device_identity
import display_paths
import gpio_signed
import gpu_domain
import gpu_power_state
import gpu_runtime

U32 = C.c_uint32
GPU_DEVICE = 'VEN_10DE&DEV_2C58'
AUDIO_DEVICE = 'VEN_10DE&DEV_22E9'
_LOCK = threading.RLock()


def functions_snapshot(identity):
    """Traverse the actual GPP9 subtree, including audio and unknown functions."""
    if identity.get('target_root_identity') != 'CONFIRMED' or len(identity.get('target_root', [])) != 1:
        return {'known': False, 'functions': [], 'error': 'GPP9 身份未确认。'}
    api = gpu_runtime.WindowsDevices()
    for name in ('CM_Get_Child', 'CM_Get_Sibling'):
        getattr(api.cm, name).argtypes = [C.POINTER(U32), U32, U32]
        getattr(api.cm, name).restype = U32
    root = api._locate(identity['target_root'][0]['InstanceId'])
    rows, seen = [], set()

    def walk(parent, depth, parent_id=''):
        if depth > 16:
            raise ValueError('设备树过深。')
        dev = U32()
        code = api.cm.CM_Get_Child(C.byref(dev), parent, 0)
        while code == 0:
            if dev.value in seen or len(seen) >= 256:
                raise ValueError('设备树循环或过大。')
            seen.add(dev.value)
            name = C.create_unicode_buffer(1024)
            api._check(api.cm.CM_Get_Device_IDW(dev, name, len(name), 0), '读取子设备实例')
            row = {'instance_id': name.value, 'depth': depth, 'parent_id': parent_id,
                   'name': api._text(dev, 14) or api._text(dev, 2) or name.value}
            row.update(api._status(dev))
            rows.append(row)
            walk(dev.value, depth + 1, name.value)
            next_dev = U32()
            code = api.cm.CM_Get_Sibling(C.byref(next_dev), dev, 0)
            dev = next_dev
        if code != 13:  # CR_NO_SUCH_DEVNODE: normal end of a child/sibling list
            api._check(code, '枚举子设备')

    try:
        root_id = identity['target_root'][0]['InstanceId']
        walk(root.value, 0, root_id)
        return {'known': True, 'functions': rows}
    except Exception as exc:
        return {'known': False, 'functions': rows, 'error': str(exc)}


def security_snapshot():
    import winreg

    class CI(C.Structure):
        _fields_ = [('length', U32), ('options', U32)]

    value = CI(8, 0)
    query = C.WinDLL('ntdll').NtQuerySystemInformation
    query.argtypes = [U32, C.c_void_p, U32, C.c_void_p]
    query.restype = C.c_int32
    status = query(103, C.byref(value), 8, None)
    result = {'test_signing': bool(value.options & 2) if status == 0 else None}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\SecureBoot\State') as key:
            result['secure_boot_registry'] = bool(winreg.QueryValueEx(key, 'UEFISecureBootEnabled')[0])
    except OSError:
        result['secure_boot_registry'] = None
    return result


def _display_state(display):
    active = [p for p in display.get('paths', []) if p.get('active')]
    amd_internal = any(
        p.get('internal') and
        gpu_runtime.pci_identity(gpu_runtime._adapter_instance(p.get('adapter_device_path'))) == gpu_runtime.AMD
        for p in active)
    all_amd = bool(active) and all(
        gpu_runtime.pci_identity(gpu_runtime._adapter_instance(p.get(key))) == gpu_runtime.AMD
        for p in active for key in ('adapter_device_path', 'source_adapter_device_path'))
    nvidia = any(
        'VEN_10DE&' in str(p.get(key) or '').upper()
        for p in active for key in ('adapter_device_path', 'source_adapter_device_path'))
    return active, amd_internal, all_amd, nvidia


def classify_gpio(gpio):
    """Classify GPIO9/40 control bytes: low / high / mixed / unknown."""
    gpio = gpio if isinstance(gpio, dict) else {}
    g9, g40 = gpio.get('gpio9'), gpio.get('gpio40')
    available = gpio.get('available') is True

    states = (gpio_signed.pin_state(g9), gpio_signed.pin_state(g40))
    if not available or 'unknown' in states:
        state = 'unknown'
    elif states[0] == states[1]:
        state = states[0]
    else:
        state = 'mixed'
    return {
        'state': state,
        'low': True if state == 'low' else None if state == 'unknown' else False,
        'high': True if state == 'high' else None if state == 'unknown' else False,
        'gpio9': g9, 'gpio40': g40, 'available': gpio.get('available') is True,
        'error': gpio.get('error'),
    }


def assess(identity, functions, display, gpio, security):
    blockers, warnings = [], []
    if identity.get('target_root_identity') != 'CONFIRMED':
        blockers.append('GPP9 根端口身份未确认。')
    if gpio.get('available') is not True:
        blockers.append('GPIO 驱动不可用：' + str(gpio.get('error') or '设备未打开'))
    labels = {True: '开启', False: '关闭', None: '未知'}
    if security.get('test_signing') is not False:
        blockers.append('测试签名未关闭（当前：' + labels[security.get('test_signing')] + '）。')
    if security.get('secure_boot_registry') is not True:
        blockers.append('安全启动未开启（当前：' + labels[security.get('secure_boot_registry')] + '）。')

    active, amd_internal, all_amd, nvidia_display = _display_state(display)
    if display.get('active_paths_known') is not True or not active:
        blockers.append('当前活动显示路径未确认。')
    elif nvidia_display:
        blockers.append('独显仍在输出画面；请先在 NVIDIA 控制面板切换 Optimus。')
    elif not amd_internal or not all_amd:
        blockers.append('尚未确认全部活动显示路径由 AMD 输出且内屏正常。')

    rows = functions.get('functions') or []
    if functions.get('known') is not True:
        blockers.append('无法完整枚举 GPP9 下的 PCI 功能。')
    pci = [r for r in rows if str(r.get('instance_id', '')).upper().startswith('PCI\\')]
    gpu = [r for r in pci if GPU_DEVICE in str(r.get('instance_id', '')).upper()]
    gpu_running = [r for r in gpu if not gpu_runtime._disabled(r)]
    if gpu_running:
        blockers.append('独显驱动仍在运行；请点击“关闭独显”，由完整流程先释放占用并停用驱动。')
    audio = [r for r in pci if AUDIO_DEVICE in str(r.get('instance_id', '')).upper()]
    audio_running = [r for r in audio if not gpu_runtime._disabled(r)]
    if audio_running:
        warnings.append('GPP9 音频功能仍在运行；关电前会正常停用并记录原状态，上电后恢复。')
    if not (gpio.get('gpio9') is not None and gpio.get('gpio40') is not None):
        blockers.append('GPIO9/40 控制字节未读取。')
    if not blockers:
        warnings.append('GPIO 控制位读回不等于物理电源轨测量。')

    info = classify_gpio(gpio)
    if info['state'] in ('unknown', 'mixed'):
        blockers.append('GPIO 状态不确定，未允许关电。')
    low, high = info['low'], info['high']
    return {'can_cut': not blockers, 'can_restore': bool(info['state'] in ('low', 'high') and
            identity.get('target_root_identity') == 'CONFIRMED'),
            'mutations_performed': False, 'physical_rail': 'NOT_MEASURED',
            'selected_route': 'signed_inpoutx64' if gpio.get('available') else 'unavailable',
            'required_policy': {'secure_boot': True, 'test_signing': False},
            'blocking_reasons': blockers, 'warnings': warnings,
            'pci_functions': pci, 'gpu_function': gpu, 'audio_function': audio,
            'gpio': gpio, 'security': security, 'identity': identity, 'functions': functions,
            'display': display, 'active_display': active,
            'amd_display_confirmed': bool(display.get('active_paths_known') and amd_internal and all_amd),
            'gpio_state': info['state'], 'gpio_low': low, 'gpio_high': high}


def _pin_text(value):
    if not isinstance(value, int):
        return '未读取'
    state = '高' if value & 0x40 else '低'
    enabled = '输出使能' if value & 0x80 else '输入/未使能'
    return f'0x{value:02X}（{state}，{enabled}）'


def summary(report):
    lines = ['Windows GPIO 运行时控制（' + report.get('selected_route', 'unavailable') + '）',
             '固定条件：安全启动开启、测试签名关闭；不安装新驱动、不改启动配置。']
    gpio = report['gpio']
    driver = gpio.get('driver') or {}
    lines.append('驱动：' + ('设备已打开' if gpio.get('available') else '不可用：' + str(gpio.get('error') or '状态未知')) +
                 ('；Authenticode 有效' if driver.get('signed') else '；签名未确认'))
    lines.append('GPIO40（REST）：' + _pin_text(gpio.get('gpio40')))
    lines.append('GPIO9（PWEN）：' + _pin_text(gpio.get('gpio9')))
    state_label = {'low': '两路控制位均低', 'high': '两路控制位均高',
                   'mixed': '两路状态不一致', 'unknown': 'GPIO 状态未知'}
    lines.append('GPIO 综合状态：' + state_label.get(report.get('gpio_state'), '未知'))
    for row in report.get('pci_functions', []):
        state = '驱动已停用' if gpu_runtime._disabled(row) else '运行中' if row.get('started') else '状态未确认'
        lines.append(f'{row.get("name", "PCI 功能")}：{state}')
    labels = {True: '开启', False: '关闭', None: '未知'}
    security = report['security']
    lines.append('安全启动：' + labels[security.get('secure_boot_registry')] +
                 '；测试签名：' + labels[security.get('test_signing')])
    lines.append('Windows 关电：' + ('可用' if report['can_cut'] else '不可用'))
    if report['blocking_reasons']:
        lines.extend('  - ' + reason for reason in report['blocking_reasons'])
    lines.append('Windows 上电：' + ('可用' if report['can_restore'] else '不可用'))
    if report.get('warnings'):
        lines.extend('  - ' + warning for warning in report['warnings'])
    power = report.get('device_power') or {}
    states = [power.get('root') or {}] + power.get('functions', [])
    if any(row.get('instance_id') for row in states):
        lines.append('Windows 最近报告的设备电源状态：')
        lines.extend('  - ' + str(row.get('name') or '设备') + '：' +
                     str(row.get('most_recent') or '未知') for row in states if row.get('instance_id'))
        lines.append('D3 不区分 D3hot/D3cold，不能据此判断物理断电。')
    domain = report.get('domain') or {}
    if domain.get('pending'):
        lines.append('存在供电域恢复记录；上电后恢复本程序停用的端口/音频。')
    lines.extend('  - ' + str(warning) for warning in domain.get('warnings', []))
    lines.append('控制位读回不等于物理电源轨测量；运行时关电仅对本次 Windows 会话有效。')
    return '\n'.join(lines)


def preflight(record):
    """Check close-readiness from an already-collected GPU snapshot (no file writes)."""
    blockers = []
    labels = {True: '开启', False: '关闭', None: '未知'}
    record = record if isinstance(record, dict) else {}
    if not gpio_signed.supported(identity=record.get('root_identity') or {}):
        return {'ok': False, 'blockers': [gpio_signed.UNSUPPORTED], 'gpio_state': 'unknown'}
    if record.get('cut_supported') is False:
        return {'ok': False, 'blockers': [record.get('cut_driver_reason') or gpio_signed.UNSUPPORTED],
                'gpio_state': 'unknown'}
    if record.get('admin') is not True:
        blockers.append('需要管理员权限；请以管理员身份运行本程序。')
    gate = record.get('eco_gate') or {}
    if gate.get('allowed') is not True:
        blockers.append(str(gate.get('reason') or 'Eco/混合模式状态未确认，请先刷新状态。'))
    if record.get('available') is not True or not record.get('target_instance_id'):
        blockers.append('未确认唯一的本机 RTX 5090 及 GPP9 父设备。')
    if record.get('nvidia_state') not in ('enabled', 'disabled'):
        blockers.append('独显驱动状态异常，无法执行关闭流程。')
    display = record.get('display') or {}
    paths = [p for p in (display.get('paths') or []) if p.get('active')]
    if display.get('active_paths_known') is not True or not paths:
        blockers.append('当前活动显示路径未确认。')
    elif any('VEN_10DE&' in str(p.get(key) or '').upper() for p in paths
             for key in ('adapter_device_path', 'source_adapter_device_path')):
        blockers.append('独显仍在输出画面；请先在 NVIDIA 控制面板切换 Optimus。')
    elif not all('VEN_1002&' in str(p.get(key) or '').upper() for p in paths
                 for key in ('adapter_device_path', 'source_adapter_device_path')):
        blockers.append('尚未确认全部活动显示路径由 AMD 输出。')
    elif not any(p.get('internal') is True and p.get('available') is True for p in paths):
        blockers.append('尚未确认活动内屏已连接且可用。')
    try:
        security = security_snapshot()
    except Exception as exc:
        security = {}
        blockers.append('无法读取系统策略：' + str(exc))
    if security.get('test_signing') is not False:
        blockers.append('测试签名未关闭（当前：' + labels[security.get('test_signing')] + '）。')
    if security.get('secure_boot_registry') is not True:
        blockers.append('安全启动未开启（当前：' + labels[security.get('secure_boot_registry')] + '）。')
    try:
        gpio = gpio_signed.snapshot()
        info = classify_gpio(gpio)
    except Exception as exc:
        gpio = {'available': False, 'error': str(exc)}
        info = classify_gpio(gpio)
    if info['state'] in ('unknown', 'mixed'):
        blockers.append('GPIO9/40 控制字节不可用或状态未知：' + str(gpio.get('error') or '读数不完整'))
    try:
        import gpu_domain
        session = gpu_domain.read_session()
        if session.get('error'):
            blockers.append('供电域恢复记录读取失败：' + session['error'])
        elif session.get('pending') is True and info['state'] != 'low':
            blockers.append('供电域尚有恢复记录；请先点击“恢复独显”完成上电和设备恢复。')
    except Exception as exc:
        blockers.append('供电域恢复记录读取失败：' + str(exc))
    return {'ok': not blockers, 'blockers': blockers, 'gpio_state': info['state']}


def _rail_telemetry(*, identity=None, root_instance=None):
    """Read-only SO6110 GPP9 link telemetry; never affects the operation."""
    try:
        import rail_telemetry
        return rail_telemetry.read_gpp9(identity=identity, root_instance=root_instance)
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


def _wait_link_down(identity=None):
    """An available observation must agree with the control path before cut."""
    try:
        import rail_telemetry
        return rail_telemetry.wait_link_down(identity=identity)
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


def _gpp9_link():
    return gpio_signed.Gpp9LinkControl()


def _diagnose(persist=False):
    identity = device_identity.get_identity()
    supported = gpio_signed.supported(identity=identity or {})
    problem = gpio_signed.backend_problem() if supported else gpio_signed.UNSUPPORTED

    def read(function, fallback):
        try:
            return function()
        except Exception as exc:
            return dict(fallback, error=str(exc))

    functions = read(lambda: functions_snapshot(identity), {'known': False, 'functions': []})
    display = read(display_paths.snapshot, {'active_paths_known': False, 'paths': []})
    gpio = (read(gpio_signed.snapshot, {'available': False, 'error': 'GPIO 读取失败'})
            if not problem else {'available': False, 'error': problem})
    security = read(security_snapshot, {})
    report = assess(identity, functions, display, gpio, security)
    report['device_power'] = read(lambda: gpu_power_state.snapshot(identity, report['pci_functions']), {})
    # Reconciliation may read the pins from an old pending journal.
    report['domain'] = read(gpu_domain.snapshot, {}) if not problem else {}
    if problem:
        skipped = 'gpio_backend_unavailable' if supported else 'so6110_identity_unconfirmed'
        report['rail_telemetry'] = {'available': False, 'skipped': skipped}
    else:
        report['rail_telemetry'] = read(lambda: _rail_telemetry(identity=identity), {'available': False})
    if report['domain'].get('error'):
        report['blocking_reasons'].append('供电域恢复记录读取失败：' + report['domain']['error'])
        report['can_cut'] = False
    # Reasserting low GPIO after resume must retain an existing domain journal.
    # The GPIO-only path separately rechecks that every present child is stopped.
    report['can_cut_gpio_only'] = report['can_cut']
    report['gpio_only_blocking_reasons'] = list(report['blocking_reasons'])
    if report['domain'].get('pending') and not report['gpio_low']:
        report['blocking_reasons'].append('供电域尚有恢复记录；请先点击“恢复独显”完成上电和设备恢复。')
        report['can_cut'] = False
    report['summary'] = summary(report)
    report['time_utc'] = datetime.now(timezone.utc).isoformat()
    if persist:
        folder = Path(__file__).with_name('gpio_diagnostics')
        try:
            folder.mkdir(exist_ok=True)
            path = folder / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '.json')
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            report['log_path'] = str(path)
            records = sorted(folder.glob('*.json'))
            for old in records[:-40]:
                old.unlink()
        except OSError as exc:
            report['log_error'] = str(exc)
    return report


def _save_record(kind, record, path=None):
    folder = Path(__file__).with_name('gpio_backups')
    folder.mkdir(exist_ok=True)
    path = path or folder / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ_') +
                            uuid.uuid4().hex[:8] + '_' + kind + '.json')
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return path


def _latest_cut():
    folder = Path(__file__).with_name('gpio_backups')
    try:
        paths = sorted(folder.glob('*_cut.json'))
        return paths[-1] if paths else None
    except OSError:
        return None


def snapshot():
    return _diagnose(persist=False)


def diagnose():
    """Explicit diagnostic run; writes a rotating report under gpio_diagnostics."""
    return _diagnose(persist=True)


def _confirmed_link(link, up):
    status = link.read_state()
    key = 'link_up' if up else 'link_down'
    expected_disable = not up
    if (status.get('link_disable') is not expected_disable
            or (status.get('link_status') or {}).get(key) is not True):
        raise RuntimeError('GPP9 最终链路状态不符，已停止操作。')
    return status


def _check_up(result, link):
    retry = result.get('width_retry')
    if retry and (retry.get('poll_down') or {}).get('reached') is not True:
        raise RuntimeError('GPP9 重试断链超时，保留恢复记录。')
    if ((retry or result).get('poll_up') or {}).get('reached') is not True:
        raise RuntimeError('GPP9 链路未恢复，保留恢复记录。')
    state = _confirmed_link(link, True)
    if not state['link_status'].get('width_code'):
        raise RuntimeError('GPP9 恢复后的链路宽度无效，保留恢复记录。')
    return state


def _save_failure(kind, record, path, error):
    try:
        _save_record(kind, record, path)
    except Exception as log_error:
        error.add_note('保存失败记录时出错：' + str(log_error))
        record['log_error'] = str(log_error)


def _reassert_owner(session):
    active = gpu_runtime._op_store().read() or {}
    if (session.get('pending') is not True or not session.get('op_id')
            or active.get('op_id') != session['op_id']
            or active.get('action') != 'cut' or active.get('status') != 'completed'
            or active.get('pending_restore') is not True or active.get('restore_stage')):
        raise RuntimeError('没有匹配的已完成关电操作，禁止补拉。')
    return session['op_id']


def _prepare_cut(gpio_only, op_id, performance_baseline):
    gate = gpu_runtime._firmware_gate()
    if not gate.get('allowed'):
        raise RuntimeError(gate.get('reason'))
    report = _diagnose()
    allowed = report['can_cut_gpio_only'] if gpio_only else report['can_cut']
    reasons = report['gpio_only_blocking_reasons'] if gpio_only else report['blocking_reasons']
    if not allowed:
        raise RuntimeError('；'.join(reasons) or '当前状态不允许 Windows GPIO 关电。')
    record = {'version': 2, 'operation': 'gpio-only-cut' if gpio_only else 'cut', 'status': 'preparing',
              'time_utc': datetime.now(timezone.utc).isoformat(),
              'driver': report['gpio'].get('driver'),
              'identity': report['identity'], 'security': report['security'],
              'pci_functions': report['pci_functions'], 'device_power': report.get('device_power'),
              'physical_rail': 'NOT_MEASURED'}
    if gpio_only:
        session = gpu_domain.read_session()
        if session.get('error'):
            raise RuntimeError(session['error'])
        op_id = _reassert_owner(session)
        report['op_id'] = op_id
        if classify_gpio(report.get('gpio'))['state'] != 'high':
            raise RuntimeError('补拉要求两路 GPIO 均为高，已停止。')
    elif report.get('gpio_low'):
        raise RuntimeError('GPIO 已为低，未重复操作。')
    if op_id:
        record['op_id'] = str(op_id)
    if performance_baseline is None and not gpio_only:
        try:
            import gpu_performance
            performance_baseline = gpu_performance.capture_baseline()
        except Exception as exc:
            performance_baseline = {'available': False, 'error': str(exc)}
    if performance_baseline is not None:
        record['performance_baseline'] = performance_baseline
    if report.get('rail_telemetry') is not None:
        record['rail_telemetry'] = {'diagnose': report['rail_telemetry']}
    path = _save_record('cut', record)
    return report, record, path, op_id


def cut(*, gpio_only=False, op_id=None, performance_baseline=None):
    import gpu_modes
    with gpu_modes.operation_lock(), _LOCK:
        try:
            report, record, path, op_id = _prepare_cut(gpio_only, op_id, performance_baseline)
        except Exception as exc:
            # No link, PnP domain or GPIO writes have started in this phase.
            error = RuntimeError(str(exc))
            error.gpio_attempted = False
            raise error from exc
        gpio_attempted, domain_changed, domain_restored = False, False, False
        link_disabled_by_us = False
        link_safe = True
        try:
            domain = (gpu_domain.validate_gpio_only(report) if gpio_only
                      else gpu_domain.prepare(report, op_id=op_id))
            domain_changed = True
            record.update(domain=domain, status='prepared')
            record.setdefault('rail_telemetry', {})['after_domain_stop'] = _rail_telemetry(
                identity=report.get('identity'))
            # Stopping a parent can remove its children. Recheck the display
            # and GPIO without requiring those children to remain enumerated.
            display = display_paths.snapshot()
            active, internal, all_amd, nv_output = _display_state(display)
            if not (display.get('active_paths_known') and active and internal and all_amd and not nv_output):
                raise RuntimeError('准备后显示路径已变化，未写入 GPIO。')
            if gpio_only:
                gpu_domain.validate_gpio_only(report)
            with _gpp9_link() as gpp9:
                before_link = gpp9.read_state()
                record['gpp9_link'] = {'before': before_link}
                link_safe = False
                result = gpp9.disable_link(timeout=0.5)
                record['gpp9_link']['cut_disable'] = result
                write = result.get('write') or {}
                link_disabled_by_us = (write.get('link_disable') is True
                                       and type(write.get('before')) is int
                                       and not (write['before'] & gpio_signed.GPP9_LINK_DISABLE_BIT))
                if (result.get('poll_down') or {}).get('reached') is not True:
                    raise RuntimeError('GPP9 断链超时，未执行 GPIO 关电。')
                wait = _wait_link_down(report.get('identity'))
                record.setdefault('rail_telemetry', {})['link_wait'] = wait
                if wait.get('available') is True:
                    control = (wait.get('gpp9') or {}).get('link_control') or {}
                    if (wait.get('timed_out') or wait.get('link_down') is not True
                            or control.get('link_disable') is not True):
                        raise RuntimeError('GPP9 遥测与断链状态不符，未执行 GPIO 关电。')
                record['status'] = 'gpio_pending'
                _save_record('cut', record, path)
                gpu_domain.mark_power_phase(op_id, 'cutting')
                with gpio_signed.InpOutGpio() as gpio:
                    record['gpp9_link']['before_gpio'] = _confirmed_link(gpp9, False)
                    gpio_attempted = True
                    result = gpio.cut()
            record.setdefault('rail_telemetry', {})['after_cut'] = _rail_telemetry(identity=report.get('identity'))
            record.update(gpio=result, status='applied')
            _save_record('cut', record, path)
            gpu_domain.mark_power_phase(op_id, 'off_confirmed')
        except Exception as exc:
            record.update(status='recovery_needed' if gpio_attempted else 'failed', error=str(exc))
            if getattr(exc, 'report', None):
                record['failure_readback'] = exc.report
            if not gpio_attempted and link_disabled_by_us:
                try:
                    with _gpp9_link() as gpp9:
                        rb_release = gpp9.set_link_disable(False)
                        rb_poll = gpp9.poll_link(expect_up=True, timeout=0.5)
                        record.setdefault('gpp9_link', {})['rollback'] = {
                            'release': rb_release, 'poll_up': rb_poll}
                        if rb_poll.get('reached') is not True:
                            raise RuntimeError('GPP9 回滚升链超时。')
                        _confirmed_link(gpp9, True)
                    link_safe = True
                except Exception as link_rb_exc:
                    record.setdefault('gpp9_link', {})['rollback_error'] = str(link_rb_exc)
            if not link_safe:
                record['status'] = 'recovery_needed'
            if not gpio_attempted and not gpio_only and domain_changed and link_safe:
                try:
                    record['rollback'] = gpu_domain.restore()
                    domain_restored = True
                except Exception as rollback:
                    record['rollback_error'] = str(rollback)
            error = RuntimeError(str(exc) + ' 记录：' + str(path))
            error.gpio_attempted = gpio_attempted
            error.domain_changed = domain_changed or bool(getattr(exc, 'domain_changed', False))
            error.domain_restored = domain_restored or bool(getattr(exc, 'domain_restored', False))
            error.log_path = str(path)
            error.record = record
            _save_failure('cut', record, path, error)
            raise error from exc
        text = ('Windows GPIO 关电完成。\n'
                f'GPIO40：0x{result["before"][40]:02X} → 0x{result["after"][40]:02X}\n'
                f'GPIO9：0x{result["before"][9]:02X} → 0x{result["after"][9]:02X}\n'
                '随后 0.25 秒、1 秒的两次控制位与引脚状态读回均为低；物理电源轨未测量。\n'
                '需要恢复时点击“恢复独显”，会依次上电并恢复驱动。')
        if gpio_only:
            text += '\n已单独重新拉低 GPIO；未启停驱动、端口或服务，原恢复记录保留。'
        if domain.get('root_stopped'):
            text += '\nGPP9 根端口已通过 Windows 正常停用。'
        for warning in domain.get('warnings', []):
            text += '\n' + str(warning)
        return {'summary': text, 'gpio': result, 'log_path': str(path), 'record': record,
                'gpio_attempted': True, 'domain_changed': domain_changed,
                'domain_restored': False, 'op_id': op_id}


def cut_gpio_only():
    """Manual or resume recovery for GPIO reassertion after sleep/hibernate; no PnP writes."""
    return cut(gpio_only=True)


def has_pending_resume_session(*, session_path=None, boot_id_provider=None, for_reassert=False):
    """Fast local-only check (no driver/MMIO IO) before resume reassertion."""
    path = Path(session_path or gpu_domain._controller.path)
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if (not isinstance(record, dict) or record.get('version') != 1
            or record.get('pending') is not True
            or record.get('root_stopped') is not True):
        return False
    if for_reassert and (record.get('power_phase') != 'off_confirmed'
                         or record.get('status') != 'prepared' or not record.get('op_id')):
        return False
    saved_boot = record.get('boot_id')
    if not isinstance(saved_boot, str) or not saved_boot:
        return False
    try:
        if boot_id_provider is None:
            import gpu_modes
            boot_id_provider = gpu_modes.boot_id
        current_boot = boot_id_provider()
    except Exception:
        return False
    return bool(current_boot) and current_boot == saved_boot


def read_gpio_state(*, session_path=None, boot_id_provider=None, gpio_provider=None):
    """Lightweight read-only GPIO/session summary for the runtime GPU card."""
    has_session = has_pending_resume_session(
        session_path=session_path, boot_id_provider=boot_id_provider)
    gpio = (gpio_provider or gpio_signed.snapshot)()
    available = gpio.get('available') is True
    g9, g40 = gpio.get('gpio9'), gpio.get('gpio40')
    info = classify_gpio(gpio)
    return {
        'available': available,
        'has_session': has_session,
        'can_reassert': bool(has_session and info['high'] and has_pending_resume_session(
            session_path=session_path, boot_id_provider=boot_id_provider, for_reassert=True)),
        'gpio9': g9,
        'gpio40': g40,
        'gpio_state': info['state'],
        'gpio_low': info['low'],
        'gpio_high': info['high'],
        'error': gpio.get('error'),
    }


def runtime_status(*, gate_provider=None, secure_boot_provider=None):
    """Fast runtime status without scanning EFI db/dbx, ESP, or BootOrder."""
    if secure_boot_provider is None:
        sb_active = security_snapshot().get('secure_boot_registry')
    else:
        sb_active = secure_boot_provider()
    try:
        gate = (gate_provider or gpu_runtime._firmware_gate)()
    except Exception as exc:
        gate = {'allowed': False, 'reason': '运行状态读取失败：' + str(exc)}
    allowed = isinstance(gate, dict) and gate.get('allowed') is True
    reason = '' if allowed else str((gate or {}).get('reason') or '当前不是已生效的标准模式。')
    return {
        'secure_boot_active': sb_active,
        'port_settings': {'disabled_requested': False if allowed else None},
        'gpu_modes': {
            'current': 'standard' if allowed else 'unknown',
            'configured': 'standard' if allowed else 'unknown',
            'pending': None,
            'runtime_allowed': allowed,
            'can_switch': False,
            'title': 'Windows 运行时控制' if allowed else '当前模式待确认',
            'message': '' if allowed else reason,
        },
        'runtime_gate': gate,
    }


def reassert_after_resume(*, session_path=None, boot_id_provider=None,
                          gpio_provider=None, cut_fn=None):
    """Re-pull GPIO9/40 low after resume only if this boot still owns a stopped domain."""
    if gpio_provider is None:
        if not has_pending_resume_session(session_path=session_path, boot_id_provider=boot_id_provider):
            return {'action': 'skipped', 'reason': 'no_pending_session'}
        if not gpio_signed.backend_present():
            return {'action': 'skipped', 'reason': 'gpio_backend_unavailable'}
    gpio = (gpio_provider or gpio_signed.snapshot)()
    info = classify_gpio(gpio)
    state = info['state']
    if state == 'low':
        return {'action': 'skipped', 'reason': 'already_low', 'gpio': gpio, 'gpio_state': state}
    if state == 'unknown':
        if gpio.get('available') is not True:
            reason = 'gpio_unavailable'
            error = str(gpio.get('error') or 'GPIO 驱动不可用')
        else:
            reason = 'gpio_unknown'
            error = 'GPIO9/40 读数不完整或输出未启用'
        return {'action': 'retryable', 'reason': reason, 'error': error,
                'gpio': gpio, 'gpio_state': state}
    if state == 'mixed':
        return {'action': 'error', 'reason': 'gpio_mixed',
                'error': 'GPIO9/40 两路状态不一致，未自动写入。', 'gpio': gpio, 'gpio_state': state}
    if not has_pending_resume_session(session_path=session_path, for_reassert=True,
                                      boot_id_provider=boot_id_provider):
        return {'action': 'skipped', 'reason': 'no_pending_session', 'gpio': gpio, 'gpio_state': state}
    try:
        result = (cut_fn or cut_gpio_only)()
    except Exception as exc:
        msg = str(exc)
        if '当前活动显示路径未确认' in msg or 'GPIO 驱动不可用' in msg:
            return {'action': 'retryable', 'reason': 'resume_not_ready', 'error': msg,
                    'gpio_state': state}
        return {'action': 'error', 'reason': 'cut_failed', 'error': msg, 'gpio_state': state}
    return {'action': 'cut', 'reason': 'reasserted_low', 'result': result, 'gpio_state': state}


def record_restore_checks(power, checks, failed_stage):
    """Append orchestration results separately from the GPIO readback status."""
    record = power['record']
    record['windows_restore'] = dict(checks=checks, failed_stage=failed_stage,
                                     finished_utc=datetime.now(timezone.utc).isoformat())
    _save_record('restore', record, Path(power['log_path']))


def restore(*, expected_op_id=None):
    import gpu_modes
    with gpu_modes.operation_lock(), _LOCK:
        gate = gpu_runtime._firmware_gate()
        if not gate.get('allowed'):
            raise RuntimeError(gate.get('reason'))
        target = gpu_domain.verify_restore_target()
        if not gpio_signed.supported(root_instance=target.get('root_instance') or ''):
            raise RuntimeError(gpio_signed.UNSUPPORTED)
        active = gpu_runtime._op_store().read() or {}
        if active and (active.get('action') != 'cut' or not active.get('op_id')):
            raise RuntimeError('活动记录不属于有效的供电操作，未执行上电。')
        op_id = expected_op_id or active.get('op_id') or target.get('op_id')
        if ((active and active.get('op_id') != op_id)
                or (target.get('has_pending') and target.get('op_id') != op_id)):
            raise RuntimeError('供电域与关闭记录不属于同一轮操作，未修改硬件。')
        if target.get('has_pending'):
            gpu_domain.mark_power_phase(op_id, 'restoring')
        problem = gpio_signed.backend_problem()
        if problem:
            raise RuntimeError(problem)
        current = gpio_signed.snapshot()
        info = classify_gpio(current)
        if current.get('available') is not True:
            raise RuntimeError('GPIO 驱动不可用：' + str(current.get('error') or '设备未打开'))
        if info['state'] not in ('high', 'low'):
            raise RuntimeError('GPIO 状态未知或不一致，禁止复位，请核对供电状态。')
        cut_record = _latest_cut()
        record = {'version': 2, 'operation': 'restore', 'status': 'restoring',
                  'time_utc': datetime.now(timezone.utc).isoformat(), 'driver': current.get('driver'),
                  'cut_record': str(cut_record) if cut_record else None,
                  'root_instance': target.get('root_instance'),
                  'physical_rail': 'NOT_MEASURED'}
        if op_id:
            record['op_id'] = op_id
        try:
            import gpu_performance
            baseline = gpu_performance.load_baseline(cut_record, op_id=op_id)
        except Exception as exc:
            baseline = None
            record['performance_baseline_error'] = str(exc)
        if baseline:
            record['performance_baseline'] = baseline
        root_instance = target.get('root_instance')
        if root_instance:
            record['rail_telemetry'] = {'before_power_on': _rail_telemetry(root_instance=root_instance)}
        path = _save_record('restore', record)
        expected_width = ((baseline or {}).get('expected_width')
                          or ((baseline or {}).get('gpp9') or {}).get('max_width')
                          or 8)
        try:
            result = None
            if info['state'] == 'high':
                record.update(gpio=None, status='power_high_already')
            else:
                gpu_domain.require_stopped_for_power(target)
                with gpio_signed.InpOutGpio() as gpio:
                    result = gpio.restore()
                record.update(gpio=result, status='power_high')
            with _gpp9_link() as gpp9:
                state = gpp9.read_state()
                state_link_disable = state.get('link_disable') is True
                state_link_up = (state.get('link_status') or {}).get('link_up') is True
                if state_link_disable or result is not None or not state_link_up:
                    if result is None:
                        gpu_domain.require_stopped_for_power(target)
                    link_res = gpp9.enable_link(
                        timeout=0.5, expected_width=expected_width, retry_degraded=True)
                    record['gpp9_link'] = link_res
                    final = _check_up(link_res, gpp9)
                    width = final['link_status'].get('width_code')
                    if width and width < expected_width:
                        record.setdefault('warnings', []).append(
                            f'GPP9 链路仅为 ×{width}，预期 ×{expected_width}。')
                    cedr_warn = link_res.get('cedr_warning') if isinstance(link_res, dict) else None
                    if isinstance(cedr_warn, str) and cedr_warn:
                        record.setdefault('warnings', []).append(cedr_warn)
                else:
                    record['gpp9_link'] = {'before': state, 'skipped': 'already_high_and_link_enabled'}
            if root_instance:
                record.setdefault('rail_telemetry', {})['after_power_on'] = _rail_telemetry(
                    root_instance=root_instance)
            _save_record('restore', record, path)
            record['domain'] = gpu_domain.restore()
            if root_instance:
                record.setdefault('rail_telemetry', {})['after_domain_restore'] = _rail_telemetry(
                    root_instance=root_instance)
            record['status'] = 'applied'
            _save_record('restore', record, path)
        except Exception as exc:
            record.update(status='recovery_needed', error=str(exc))
            error = RuntimeError(str(exc) + ' 上电/恢复记录：' + str(path))
            _save_failure('restore', record, path, error)
            raise error from exc
        if result is None:
            text = 'GPIO 控制位已均为高，未重复执行供电序列。\n'
        else:
            text = ('Windows GPIO 上电完成。\n'
                    f'GPIO40：0x{result["before"][40]:02X} → 0x{result["after"][40]:02X}\n'
                    f'GPIO9：0x{result["before"][9]:02X} → 0x{result["after"][9]:02X}\n')
        text += ('控制位与引脚状态已读回，本程序停用的端口/音频已恢复原状态；物理电源轨未测量。\n'
                 '完整“恢复独显”流程将继续恢复独显驱动。')
        warnings = [str(w) for w in (record.get('warnings') or []) if w]
        if warnings:
            text += '\n' + '\n'.join(warnings)
        return {'summary': text, 'gpio': result, 'log_path': str(path), 'record': record,
                'op_id': op_id, 'gpio_state': info['state'], 'warnings': warnings}


if __name__ == '__main__':
    print(json.dumps(snapshot(), ensure_ascii=True, indent=2))

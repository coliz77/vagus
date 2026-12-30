"""Conservative, explicit PnP driver control for the reviewed SO6110 GPUs.

Disabling a device is NOT a power-rail switch or an Eco replacement. No firmware,
GPIO, registry, shell, driver installation, or process termination writes.
Power-domain recovery can explicitly reenumerate the verified GPP9 bus.
The disable flag is deliberately non-persistent; reboot restores normal PnP use.
"""
import ctypes as C
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid
from datetime import datetime, timezone


DISPLAY_CLASS = '{4d36e968-e325-11ce-bfc1-08002be10318}'
NVIDIA = ('10DE', '2C58', '300E1A58')
AMD = ('1002', '150E', '300E1A58')
GPP9 = ('1022', '150B', '300E1A58')
CR_NO_SUCH_DEVNODE = 0x0000000D
CR_REMOVE_VETOED = 0x00000017
DN_STARTED = 0x00000008
DN_NEED_RESTART = 0x00000100
DN_HAS_PROBLEM = 0x00000400
DN_DISABLEABLE = 0x00002000
CM_DISABLE_UI_NOT_OK = 0x00000004
CM_PROB_DISABLED = 22
POWER_NOTE = '此功能仅停用或恢复 Windows 独显驱动，不保证独显断电或降低功耗；启动 Eco 仍需重启。'
OCCUPIED = '仍有应用或其他进程使用独显，请保存并退出后重新检查；PID 4 系统内存记录不单独阻止停用。'
_LOCK = threading.RLock()


class GpuError(RuntimeError):
    def __init__(self, message, report=None, *, configret=None):
        super().__init__(message)
        self.report = report
        self.configret = configret


def pci_identity(instance):
    """Recognize a complete PCI hardware identity, including its subsystem."""
    value = str(instance).upper()
    if not value.startswith('PCI\\'):
        return None
    fields = value.split('\\', 2)[1].split('&')
    result = {}
    for field in fields:
        if '_' in field:
            key, data = field.split('_', 1)
            result[key] = data
    identity = tuple(result.get(key, '') for key in ('VEN', 'DEV', 'SUBSYS'))
    return identity if all(re.fullmatch(pattern, part) for pattern, part in
                           zip((r'[0-9A-F]{4}', r'[0-9A-F]{4}', r'[0-9A-F]{8}'), identity)) else None


def _adapter_instance(path):
    value = str(path or '')
    if value.startswith('\\\\?\\'):
        value = value[4:]
    parts = value.split('#')
    return '\\'.join(parts[:3]).upper() if len(parts) >= 3 and parts[0].upper() == 'PCI' else None


def _healthy(device):
    return bool(device and device.get('status_known') is True and
                device.get('problem_code') == 0 and device.get('started') is True and
                not device.get('has_problem') and not device.get('needs_restart'))


def _disabled(device):
    return bool(device and device.get('status_known') is True and
                device.get('problem_code') == CM_PROB_DISABLED and device.get('has_problem') is True and
                device.get('started') is False and not device.get('needs_restart'))


class WindowsDevices:
    """Read present Display-class devices and use CM APIs for explicit actions."""
    def __init__(self):
        from device_identity import U32, Key, key
        self.U32, self.Key, self.key = U32, Key, key
        self.cm = C.WinDLL('cfgmgr32', use_last_error=True)
        specs = {
            'CM_Get_Device_ID_List_SizeW': [C.POINTER(U32), C.c_wchar_p, U32],
            'CM_Get_Device_ID_ListW': [C.c_wchar_p, C.c_wchar_p, U32, U32],
            'CM_Locate_DevNodeW': [C.POINTER(U32), C.c_wchar_p, U32],
            'CM_Get_DevNode_Status': [C.POINTER(U32), C.POINTER(U32), U32, U32],
            'CM_Get_DevNode_PropertyW': [U32, C.POINTER(Key), C.POINTER(U32), C.c_void_p, C.POINTER(U32), U32],
            'CM_Get_Parent': [C.POINTER(U32), U32, U32],
            'CM_Get_Device_IDW': [U32, C.c_wchar_p, U32, U32],
            'CM_Disable_DevNode': [U32, U32],
            'CM_Enable_DevNode': [U32, U32],
            'CM_Reenumerate_DevNode': [U32, U32],
        }
        for name, args in specs.items():
            function = getattr(self.cm, name)
            function.argtypes, function.restype = args, U32

    @staticmethod
    def _check(code, operation):
        if code:
            raise GpuError(f'{operation}失败，CONFIGRET=0x{code:08X}。', configret=int(code))

    def _locate(self, instance):
        dev = self.U32()
        self._check(self.cm.CM_Locate_DevNodeW(C.byref(dev), instance, 0), '定位设备')
        value = C.create_unicode_buffer(1024)
        self._check(self.cm.CM_Get_Device_IDW(dev, value, len(value), 0), '核对设备实例')
        if value.value.upper() != instance.upper():
            raise GpuError('设备实例已改变，停止操作。')
        return dev

    def _text(self, dev, pid, multi=False):
        propkey, size, kind = self.key(pid), self.U32(), self.U32()
        code = self.cm.CM_Get_DevNode_PropertyW(dev, C.byref(propkey), C.byref(kind), None, C.byref(size), 0)
        if code != 26 or not 0 < size.value <= 65536:
            return None
        buffer = C.create_string_buffer(size.value)
        code = self.cm.CM_Get_DevNode_PropertyW(dev, C.byref(propkey), C.byref(kind), buffer, C.byref(size), 0)
        if code or kind.value != (0x2012 if multi else 0x12):
            return None
        value = buffer.raw[:size.value].decode('utf-16-le').rstrip('\0')
        return value.split('\0') if multi else value

    def _status(self, dev):
        status, problem = self.U32(), self.U32()
        code = self.cm.CM_Get_DevNode_Status(C.byref(status), C.byref(problem), dev, 0)
        self._check(code, '读取设备状态')
        return {'status_known': True, 'status': status.value,
                'raw_problem_code': problem.value,
                'problem_code': problem.value if status.value & DN_HAS_PROBLEM else 0,
                'has_problem': bool(status.value & DN_HAS_PROBLEM),
                'started': bool(status.value & DN_STARTED),
                'disableable': bool(status.value & DN_DISABLEABLE),
                'needs_restart': bool(status.value & DN_NEED_RESTART)}

    def snapshot(self):
        from device_identity import get_identity
        flags = 0x200 | 0x100  # CM_GETIDLIST_FILTER_CLASS | PRESENT
        for attempt in range(3):
            size = self.U32()
            self._check(self.cm.CM_Get_Device_ID_List_SizeW(C.byref(size), DISPLAY_CLASS, flags), '枚举显卡数量')
            if not 0 < size.value <= 1024 * 1024:
                raise GpuError('显卡枚举长度异常。')
            buffer = C.create_unicode_buffer(size.value)
            code = self.cm.CM_Get_Device_ID_ListW(DISPLAY_CLASS, buffer, size, flags)
            if code == 26 and attempt < 2:
                continue
            self._check(code, '枚举显卡')
            break
        result = []
        for instance in C.wstring_at(buffer, size.value).rstrip('\0').split('\0'):
            if not instance:
                continue
            row = {'instance_id': instance, 'pci_identity': pci_identity(instance)}
            try:
                dev = self._locate(instance)
                row.update(self._status(dev))
                row['name'] = self._text(dev, 14) or self._text(dev, 2) or instance
                row['location_paths'] = self._text(dev, 37, True)
                parent = self.U32()
                self._check(self.cm.CM_Get_Parent(C.byref(parent), dev, 0), '读取显卡父设备')
                name = C.create_unicode_buffer(1024)
                self._check(self.cm.CM_Get_Device_IDW(parent, name, len(name), 0), '读取显卡父实例')
                row['parent_id'] = name.value
            except (GpuError, OSError) as exc:
                row.update(status_known=False, error=str(exc))
            result.append(row)
        return {'devices': result, 'root_identity': get_identity()}

    def is_admin(self):
        shell = C.WinDLL('shell32')
        shell.IsUserAnAdmin.argtypes, shell.IsUserAnAdmin.restype = [], C.c_int
        return bool(shell.IsUserAnAdmin())

    def set_enabled(self, instance, enabled):
        # Re-locate immediately before the call; DEVINST handles are never saved.
        dev = self._locate(instance)
        before = self._status(dev)
        if enabled:
            if not _disabled(before):
                raise GpuError('独显已不是可恢复的驱动停用状态，停止操作。')
            return int(self.cm.CM_Enable_DevNode(dev, 0))
        if not _healthy(before) or before.get('disableable') is not True:
            raise GpuError('独显驱动状态已改变，停止操作。')
        # SDK cfgmgr32.h: 1 is ABSOLUTE (force), 4 is UI_NOT_OK. Never force.
        return int(self.cm.CM_Disable_DevNode(dev, CM_DISABLE_UI_NOT_OK))

    def reenumerate(self, instance):
        """Recovery-only rescan of the reviewed GPP9; never scan the whole PC."""
        if pci_identity(instance) != GPP9 or not self.is_admin():
            raise GpuError('重新枚举需要管理员权限及已确认的 GPP9 根端口。')
        dev = self._locate(instance)
        paths = self._text(dev, 37, True) or []
        if ('PCIROOT(0)#PCI(0301)' not in [str(path).upper() for path in paths]
                or not _healthy(self._status(dev))):
            raise GpuError('GPP9 路径或运行状态未确认，未执行重新枚举。')
        parent = self.U32()
        self._check(self.cm.CM_Get_Parent(C.byref(parent), dev, 0), '读取 GPP9 父设备')
        name = C.create_unicode_buffer(1024)
        self._check(self.cm.CM_Get_Device_IDW(parent, name, len(name), 0), '核对 GPP9 父设备')
        if name.value.upper() != r'ACPI\PNP0A08\0':
            raise GpuError('GPP9 父设备身份不匹配，未执行重新枚举。')
        # CM_REENUMERATE_NORMAL: no retry-installation, force or restart flags.
        # A successful request still needs a separate wait for child arrival.
        return int(self.cm.CM_Reenumerate_DevNode(dev, 0))


def _firmware_gate():
    import gpu_modes
    return gpu_modes.runtime_gate()


def _display_snapshot():
    import display_paths
    return display_paths.snapshot()


def _activity_snapshot(adapter_luid=None):
    import gpu_activity
    return gpu_activity.snapshot(adapter_luid=adapter_luid)


def _system_display_contexts(processes):
    import gpu_process_identity
    return gpu_process_identity.classify(processes)


def _has_stopped_op_services(op_id):
    if not op_id:
        return False
    try:
        import gpu_services
        saved = gpu_services.load()
        return any(isinstance(entry, dict) and entry.get('op_id') == op_id for entry in saved.values())
    except Exception:
        return False


class Controller:
    _supports_op_store = True

    def __init__(self, activity_provider=None, eco_gate=None, devices=None,
                 display_provider=None, backup_dir=None, sleep=None, firmware_gate=None,
                 system_process_provider=None, *, shell_probe=None,
                 dxcore_provider=None, smbios_provider=None, profiles=None,
                 op_store=None, cut_preflight=None):
        self._production_devices = devices is None
        self.devices = devices
        self.activity_provider = activity_provider or _activity_snapshot
        self.eco_gate = eco_gate
        # The UI gate is additional. It never overrides the fresh native read.
        # firmware_gate exists for test fixtures; production leaves it unset.
        self.firmware_gate = firmware_gate or _firmware_gate
        self.display_provider = display_provider or _display_snapshot
        self.backup_dir = Path(backup_dir or Path(__file__).parent / 'gpu_backups')
        self.sleep = sleep or time.sleep
        self.system_process_provider = system_process_provider or _system_display_contexts
        if self._production_devices and shell_probe is None:
            from desktop_guard import shell_snapshot
            shell_probe = shell_snapshot
        self.shell_probe = shell_probe
        self.dxcore_provider = dxcore_provider
        self.smbios_provider = smbios_provider
        self.profiles = profiles
        self.op_store = op_store
        self.cut_preflight = cut_preflight

    def _devices(self):
        if self.devices is None:
            self.devices = WindowsDevices()
        return self.devices

    def _op_store(self):
        if self.op_store is None:
            import gpu_capabilities
            self.op_store = gpu_capabilities.ActiveOpStore(self.backup_dir / 'active_op.json')
        return self.op_store

    def _gate(self):
        gate = self.firmware_gate()
        if not isinstance(gate, dict) or gate.get('allowed') is not True:
            return gate
        return self.eco_gate() if self.eco_gate is not None else gate

    def _dxcore_snapshot(self, pnp_rows, display):
        if self.dxcore_provider is not None:
            return list(self.dxcore_provider() or [])
        if self._production_devices:
            import gpu_capabilities
            return gpu_capabilities.probe_dxcore_adapters()
        import display_paths, gpu_capabilities
        luid_by_instance = {}
        for path in (display or {}).get('paths') or []:
            inst = display_paths.adapter_instance_from_path(path.get('adapter_device_path'))
            if inst and path.get('adapter_luid') is not None:
                luid_by_instance.setdefault(inst, tuple(path['adapter_luid']))
        adapters = []
        for idx, row in enumerate(pnp_rows or [], 1):
            pci = gpu_capabilities.parse_pnp_pci(row.get('instance_id'))
            if not pci or not _healthy(row):
                continue
            ven = pci['vendor_id']
            if ven in gpu_capabilities.SOFTWARE_VENDORS:
                continue
            adapters.append({
                'luid': luid_by_instance.get(str(row['instance_id']).upper(), (9000 + idx, 0)),
                'vendor_id': ven,
                'device_id': pci['device_id'],
                'subsys_id': pci['subsys_id'] or '00000000',
                'revision': pci['revision'] or '00',
                'is_hardware': True,
                'is_integrated': ven in ('1002', '8086'),
                'is_detachable': False,
                'driver_version': '',
                'description': row.get('name') or row['instance_id'],
            })
        return adapters

    def restore_sample(self, instance, *, check_display):
        """Read PnP/DXCore and optionally the current desktop. No board, PDH or NVML probes."""
        import display_paths, gpu_capabilities
        snapshot = self._devices().snapshot()
        rows = snapshot['devices']
        display = None
        if check_display:
            display = (display_paths.snapshot(active_only=True)
                       if self.display_provider is _display_snapshot else self.display_provider())
        mapped = gpu_capabilities.map_adapters_to_pnp(self._dxcore_snapshot(rows, display), rows)
        target = mapped['target'] or {}
        if (not instance or mapped['dgpu_state'] != 'enabled' or not mapped['adapter_luid']
                or target.get('instance_id', '').upper() != instance.upper()):
            raise GpuError(mapped['target_reason'] or '独显设备实例或驱动状态尚未稳定。')
        if not mapped['igpu_ready']:
            raise GpuError(mapped['igpu_reason'] or '核显驱动尚未就绪。')
        root = snapshot.get('root_identity') or {}
        ports = root.get('target_root') or []
        parent = target.get('parent_id', '')
        if (root.get('target_root_identity') != 'CONFIRMED' or len(ports) != 1
                or pci_identity(parent) != GPP9
                or parent.upper() != ports[0].get('InstanceId', '').upper()):
            raise GpuError('独显与 GPP9 根端口的连接尚未确认。')
        # LUIDs are meaningful only within this short observation window.
        adapters = (mapped['adapter_luid'], mapped['igpu']['luid'])
        if not check_display:
            return adapters
        active = [p for p in display.get('paths', []) if p.get('active')]
        if not active or display.get('active_paths_known') is not True:
            raise GpuError('活动显示路径尚未就绪。')
        known_luids = {dev['instance_id'].upper(): dev['luid'] for dev in (target, mapped['igpu'])}
        routes = []
        for path in active:
            size = tuple(path.get('source_size') or ())
            if (not path.get('available') or not path.get('source') or len(size) != 2 or min(size) <= 0
                    or not path.get('source_adapter_device_path') or not path.get('adapter_device_path')):
                raise GpuError('活动显示器或当前分辨率尚未就绪。')
            expected_luid = known_luids.get(_adapter_instance(path['adapter_device_path']))
            if expected_luid and tuple(path.get('adapter_luid') or ()) != expected_luid:
                raise GpuError('Windows 显示路径与当前显卡实例尚未同步。')
            routes.append((path['source'], path['source_adapter_device_path'], path['adapter_device_path'],
                           tuple(path.get('identity') or ()), size,
                           tuple(path.get('refresh_rate') or ()), path.get('monitor_device_path') or ''))
        return adapters, tuple(sorted(routes))

    def _check_so6110_cut_ready(self, record, mapped, data, include_activity):
        """SO6110-only power-cut verification (isolated behind cut_verified profiles)."""
        target = mapped.get('target')
        igpu = mapped.get('igpu')
        dgpu_state = mapped.get('dgpu_state')
        root = data.get('root_identity') or {}
        root_rows = root.get('target_root') or []
        root_id = root_rows[0].get('InstanceId', '') if len(root_rows) == 1 else ''
        blockers = []

        if root.get('target_root_identity') != 'CONFIRMED' or not root_id:
            blockers.append('未确认本机 SO6110 GPP9 根端口。')
        elif dgpu_state in ('enabled', 'disabled'):
            raw_dgpu = next((d for d in (data.get('devices') or [])
                             if target and d.get('instance_id', '').upper() == target['instance_id'].upper()), None)
            if (tuple((raw_dgpu or {}).get('pci_identity') or ()) != NVIDIA
                    or not igpu or (igpu['vendor_id'], igpu['device_id'], igpu['subsys_id']) != AMD
                    or str((raw_dgpu or {}).get('parent_id') or '').upper() != root_id.upper()):
                blockers.append('未确认本机 RTX 5090、890M 与 GPP9 拓扑匹配。')

        try:
            gate = self._gate()
            record['eco_gate'] = gate
            if not isinstance(gate, dict) or gate.get('allowed') is not True:
                blockers.append((gate.get('reason') if isinstance(gate, dict) else None)
                                or 'Eco 状态未确认，保留独显当前状态。')
        except Exception as exc:
            blockers.append('Eco 状态读取失败：' + str(exc))

        if record.get('admin') is not True:
            blockers.append('需要管理员权限；请以管理员身份运行本程序。')
        facts = record.get('facts') or {}
        if facts.get('outputs_on_igpu') is not True or facts.get('internal_on_igpu') is not True:
            blockers.append(facts.get('display_reason') or '尚未确认活动内屏由本机 AMD 核显输出。')

        if record.get('cut_driver_reason'):
            # Retain the firmware gate for service/display-only recovery.
            return False, record['cut_driver_reason']
        if self.cut_preflight is not None:
            try:
                pf = self.cut_preflight(record) or {}
                if not pf.get('ok'):
                    blockers.extend(pf.get('blockers') or ['专属断电预检未通过。'])
            except Exception as exc:
                blockers.append('专属断电预检失败：' + str(exc))
        elif self._production_devices and not blockers and dgpu_state in ('enabled', 'disabled'):
            if include_activity:
                try:
                    import gpu_power
                    pf = gpu_power.preflight(record)
                    record['cut_preflight'] = pf
                    if not pf.get('ok'):
                        blockers.extend(pf.get('blockers') or ['专属断电条件未满足。'])
                except Exception as exc:
                    blockers.append('专属断电预检失败：' + str(exc))
            else:
                try:
                    import gpu_power, gpu_domain
                    sec = gpu_power.security_snapshot()
                    if sec.get('test_signing') is not False:
                        blockers.append('测试签名未关闭，不支持 GPIO 断电。')
                    elif sec.get('secure_boot_registry') is not True:
                        blockers.append('安全启动未开启，不支持 GPIO 断电。')
                    sess = gpu_domain.read_session()
                    if sess.get('error'):
                        blockers.append('供电域恢复记录读取失败：' + sess['error'])
                except Exception as exc:
                    blockers.append('GPIO 断电预检异常：' + str(exc))

        unique = list(dict.fromkeys(b for b in blockers if b))
        return not unique, '；'.join(unique)

    def snapshot(self, include_activity=True):
        import display_paths, gpu_capabilities, gpu_profiles
        record = {
            'available': False, 'devices': [], 'nvidia_state': 'unknown', 'target_state': 'unknown',
            'can_enable': False, 'can_disable': False, 'can_prepare_disable': False,
            'can_prepare_off': False, 'can_restore': False, 'restore_action': None,
            'cut_supported': False, 'cut_driver_reason': '', 'cut_restore_blocked': False,
            'action': 'blocked', 'action_reason': '',
            'activity_deferred': False, 'power_note': POWER_NOTE,
            'requires_disable_acknowledgement': True, 'target_instance_id': None,
            'nvidia_adapter_luid': None, 'adapter_luid': None,
            'target_name': '', 'igpu_name': '', 'igpu_instance_id': None,
            'profile': None, 'profile_id': None, 'facts': {}, 'active_op': None,
            'reasons': {'enable': [], 'disable': []},
        }
        reasons = record['reasons']
        try:
            data = self._devices().snapshot()
            rows = data['devices']
            record.update(devices=rows, root_identity=data.get('root_identity'))

            display = None
            display_err = ''
            try:
                display = self.display_provider()
                record['display'] = display
            except Exception as exc:
                display_err = '显示归属读取失败：' + str(exc)

            dx_adapters = self._dxcore_snapshot(rows, display)
            mapped = gpu_capabilities.map_adapters_to_pnp(dx_adapters, rows)
            target = mapped['target']
            igpu = mapped['igpu']
            dgpu_state = mapped['dgpu_state']
            luid = mapped['adapter_luid']

            record.update(
                target_state=dgpu_state,
                nvidia_state=dgpu_state,
                target_instance_id=target['instance_id'] if target else None,
                nvidia_adapter_luid=luid,
                adapter_luid=luid,
                target_name=(target or {}).get('name') or '',
                igpu_name=(igpu or {}).get('name') or '',
                igpu_instance_id=(igpu or {}).get('instance_id'),
                available=bool(mapped['target_known']),
            )

            smbios = (self.smbios_provider or gpu_profiles.read_smbios)()
            profile = gpu_profiles.match_profile(
                smbios, target, igpu,
                profiles=self.profiles,
                allow_missing_dgpu=(dgpu_state == 'missing'),
            )
            profile_summary = gpu_profiles.summarize_profile(profile)
            record['profile'] = profile_summary
            record['profile_id'] = (profile_summary or {}).get('profile_id')
            caps = (profile or {}).get('capabilities') or {}
            pnp_verified = caps.get('pnp_verified') is True
            cut_verified = (caps.get('cut_verified') is True
                            and caps.get('power_backend') == 'so6110_gpio')
            # The profile describes hardware. Both lightweight and full snapshots
            # must also confirm a usable backend before offering a physical cut.
            if cut_verified and self._production_devices:
                try:
                    import gpio_signed
                    record['cut_driver_reason'] = gpio_signed.backend_problem()
                except Exception:
                    record['cut_driver_reason'] = 'GPIO 驱动核验失败，已禁用物理断电。'
            record['cut_supported'] = cut_verified and not record['cut_driver_reason']

            if display is not None:
                out_eval = display_paths.evaluate_outputs(
                    display,
                    igpu['instance_id'] if igpu else None,
                    target['instance_id'] if target else None,
                    target['vendor_id'] if target else '10DE',
                )
            else:
                out_eval = {
                    'outputs_known': False,
                    'outputs_on_igpu': False,
                    'internal_on_igpu': False,
                    'dgpu_outputs': [],
                    'display_reason': display_err or '显示归属未确认。',
                }

            if dgpu_state != 'enabled':
                activity = {'known': True, 'processes': [], 'reason': '独显当前未启用。'}
            elif not luid:
                activity = {'known': False, 'processes': [], 'reason': '适配器 LUID 未确认。'}
            elif include_activity is False:
                record['activity_deferred'] = True
                activity = {'known': False, 'deferred': True, 'processes': [],
                            'reason': '尚未查询占用，展开查看。'}
            else:
                try:
                    activity = self.activity_provider(adapter_luid=luid)
                except Exception as exc:
                    activity = {'known': False, 'processes': [], 'reason': str(exc)}
            record['activity'] = activity

            activity_known = False
            activity_reason = ''
            blocking = []
            display_contexts = []
            system = []
            if record['activity_deferred']:
                activity_reason = '尚未查询占用。'
            elif not isinstance(activity, dict) or activity.get('known') is not True:
                activity_reason = str((activity or {}).get('reason') or 'GPU 占用未知，不能停用独显。')
            elif 'processes' not in activity or not isinstance(activity['processes'], list):
                activity_reason = 'GPU 占用结果不完整，不能停用独显。'
            else:
                activity_known = True
                system = [row for row in activity['processes']
                          if isinstance(row, dict) and type(row.get('pid')) is int and row['pid'] == 4]
                others = [row for row in activity['processes'] if row not in system]
                if others and out_eval.get('outputs_on_igpu'):
                    try:
                        identities = self.system_process_provider(others)
                        allowed_pids = {row.get('pid') for row in others if isinstance(row, dict)}
                        display_contexts = [
                            row for row in identities.get('confirmed', [])
                            if isinstance(row, dict) and row.get('identity_confirmed') is True
                            and row.get('system_display_context') is True and row.get('pid') in allowed_pids
                        ]
                        record['system_process_identity_errors'] = identities.get('errors', [])
                    except Exception as exc:
                        record['system_process_identity_errors'] = [str(exc)]
                context_pids = {row['pid'] for row in display_contexts}
                blocking = [row for row in others if not isinstance(row, dict) or row.get('pid') not in context_pids]

            record['system_gpu_processes'] = system
            record['system_display_processes'] = display_contexts
            record['blocking_gpu_processes'] = blocking

            record['admin'] = self._devices().is_admin()

            # Read action-isolated recovery state (ignore our own in-flight op_id)
            store = self._op_store()
            active_op = store.read()
            record['active_op'] = active_op if isinstance(active_op, dict) else None
            effective_op = active_op
            if (isinstance(active_op, dict) and active_op.get('status') == 'in_progress'
                    and store.is_in_flight(active_op.get('op_id'))):
                effective_op = None
            stopped_svcs = False
            if isinstance(effective_op, dict) and effective_op.get('op_id') and self._production_devices:
                stopped_svcs = _has_stopped_op_services(effective_op.get('op_id'))
            gpio_pending = False
            if cut_verified and self._production_devices:
                try:
                    import gpu_power
                    gpio_pending = bool(gpu_power.has_pending_resume_session())
                    if record['cut_driver_reason'] and not gpio_pending:
                        import gpu_domain
                        session = gpu_domain.read_session()
                        gpio_pending = bool(session.get('pending') or session.get('error'))
                except Exception:
                    gpio_pending = bool(record['cut_driver_reason'])

            recovery = gpu_capabilities.inspect_recovery_state(
                effective_op, dgpu_state,
                stopped_services_for_op=stopped_svcs,
                gpio_session_pending=gpio_pending,
                cut_verified=record['cut_supported'] or (cut_verified and (
                    dgpu_state == 'missing' or bool((effective_op or {}).get('corrupt')))),
                pnp_verified=pnp_verified,
            )
            # A lost driver must never turn a recorded power cut into a PnP
            # enable. A display/services retry on a running GPU needs no GPIO.
            if record['cut_driver_reason'] and recovery['restore_action'] == 'cut':
                op = effective_op or {}
                no_power_needed = dgpu_state == 'enabled' and (
                    op.get('restore_stage') in ('display', 'driver', 'services')
                    or op.get('power_backend', 'so6110_gpio') is None)
                if not no_power_needed:
                    record['cut_restore_blocked'] = True
                    recovery.update(can_restore=False, recovery_pending=True,
                                    recovery_reason=record['cut_driver_reason'] +
                                    '供电状态尚未确认，请恢复原有可信驱动后刷新。')
                    reasons['enable'].append(recovery['recovery_reason'])

            pnp_reason = ''
            pnp_ready = True
            if not record['admin']:
                pnp_ready = False
                pnp_reason = '需要管理员权限；请以管理员身份运行本程序。'
            elif dgpu_state != 'enabled':
                pnp_ready = False
                pnp_reason = '独显驱动尚未正常启动或需要重启，不能停用。'
            elif not target or target.get('disableable') is not True:
                pnp_ready = False
                pnp_reason = 'Windows 未报告此独显可被停用，保留当前状态。'

            facts = {
                'admin': bool(record['admin']),
                'dgpu_state': dgpu_state,
                'target_known': bool(mapped['target_known']),
                'target_reason': mapped['target_reason'],
                'dgpu_count': mapped['dgpu_count'],
                'igpu_ready': bool(mapped['igpu_ready']),
                'igpu_reason': mapped['igpu_reason'],
                'outputs_known': bool(out_eval['outputs_known']),
                'outputs_on_igpu': bool(out_eval['outputs_on_igpu']),
                'internal_on_igpu': bool(out_eval['internal_on_igpu']),
                'dgpu_outputs': list(out_eval['dgpu_outputs']),
                'display_reason': out_eval['display_reason'],
                'activity_known': bool(activity_known),
                'activity_deferred': bool(record['activity_deferred']),
                'activity_reason': activity_reason,
                'has_blocking_processes': bool(blocking or (isinstance(activity, dict) and activity.get('busy') is True)),
                'pnp_ready': bool(pnp_ready),
                'pnp_reason': pnp_reason,
                'cut_ready': False,
                'cut_reason': '',
                'recovery_pending': bool(recovery['recovery_pending']),
                'recovery_reason': recovery['recovery_reason'],
                'can_restore': bool(recovery['can_restore']),
                'restore_action': recovery['restore_action'],
                'stale_completed_op': bool(recovery['stale_completed_op']),
            }
            record['facts'] = facts

            if cut_verified:
                cut_ok, cut_msg = self._check_so6110_cut_ready(record, mapped, data, include_activity)
                facts['cut_ready'] = bool(cut_ok)
                facts['cut_reason'] = cut_msg

            action, action_reason = gpu_capabilities.choose_action(
                facts, profile, allow_deferred_activity=bool(record['activity_deferred']))
            record['action'] = action
            record['action_reason'] = action_reason
            record['can_restore'] = bool(recovery['can_restore'])
            record['restore_action'] = recovery['restore_action']

            # Populate compatibility fields & human-readable disable/enable reasons
            if facts['recovery_pending']:
                rec_msg = facts['recovery_reason'] or '存在未完成的独显恢复记录，请先恢复独显。'
                if rec_msg not in reasons['disable']:
                    reasons['disable'].append(rec_msg)
            if not facts['target_known']:
                reasons['disable'].append(facts['target_reason'] or '无法唯一确认目标独显设备。')
                if dgpu_state != 'missing':
                    reasons['enable'].append(facts['target_reason'] or '无法唯一确认目标独显设备。')
            if dgpu_state != 'disabled' and not (dgpu_state == 'enabled' and recovery['recovery_pending']):
                reasons['enable'].append('仅能恢复设备管理器错误码 22 的本机独显；当前无需恢复或状态异常。')
            if not facts['igpu_ready']:
                reasons['disable'].append(facts['igpu_reason'])
            if not facts['outputs_on_igpu'] and facts['display_reason']:
                reasons['disable'].append(facts['display_reason'])
            if not facts['admin']:
                for values in reasons.values():
                    values.append('需要管理员权限；请以管理员身份运行本程序。')
            if cut_verified and facts['cut_reason']:
                for msg in facts['cut_reason'].split('；'):
                    if msg and msg not in reasons['disable'] and ('Eco' in msg or 'GPP9' in msg or 'SO6110' in msg):
                        reasons['disable'].append(msg)
            if dgpu_state == 'enabled':
                if not record['activity_deferred'] and not activity_known:
                    reasons['disable'].append(activity_reason or 'GPU 占用未知，不能停用独显。')
                elif facts['has_blocking_processes']:
                    reasons['disable'].append(OCCUPIED)
            elif dgpu_state != 'enabled':
                reasons['disable'].append('独显驱动尚未正常启动或需要重启，不能停用。')
            if dgpu_state == 'enabled' and target and target.get('disableable') is not True:
                reasons['disable'].append('Windows 未报告此独显可被停用，保留当前状态。')

            record['can_enable'] = (dgpu_state == 'disabled' and bool(record['admin'])
                                    and facts['target_known'] and not record['cut_restore_blocked'])
            record['can_disable'] = (
                not reasons['disable']
                and record.get('activity_deferred') is not True
                and action in ('disable', 'cut')
            )
            record['can_prepare_disable'] = (
                dgpu_state == 'enabled'
                and record.get('activity_deferred') is not True
                and action in ('disable', 'cut')
                and all(r == OCCUPIED for r in reasons['disable'])
            )
            record['can_prepare_off'] = action in ('release', 'disable', 'cut')
        except Exception as exc:
            for values in reasons.values():
                values.append('读取显卡设备失败：' + str(exc))
            record['action'] = 'blocked'
            record['action_reason'] = '读取显卡设备失败：' + str(exc)
        return record

    def _save(self, path, record):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix('.tmp')
        with temp.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def _wait_for(self, instance, enabled, attempts=3):
        latest = None
        for attempt in range(attempts):
            try:
                data = self._devices().snapshot()
            except (GpuError, OSError):
                if not enabled or attempt + 1 == attempts:
                    raise
                self.sleep(0.15)
                continue
            matches = [d for d in data['devices'] if d['instance_id'].upper() == instance.upper()]
            latest = matches[0] if len(matches) == 1 else None
            correct = _healthy(latest) if enabled else _disabled(latest)
            if correct:
                return True, latest
            if attempt < attempts - 1:
                self.sleep(0.15)
        return False, latest

    def pnp_set_enabled(self, instance, enabled, *, igpu_instance_id=None, verify_outputs=True):
        """Standard cross-model PnP disable/enable (no GPIO, no Explorer recycle, no Eco gate)."""
        import gpu_modes
        if type(enabled) is not bool:
            raise GpuError('enabled 必须是布尔值。')
        instance = str(instance or '').strip()
        if not instance:
            raise GpuError('未确认目标独显 PnP 设备实例。')
        with gpu_modes.operation_lock(), _LOCK:
            current = self.snapshot(include_activity=not enabled)
            if current.get('admin') is not True:
                raise GpuError('需要管理员权限；请以管理员身份运行本程序。', current)
            target_id = current.get('target_instance_id') or ''
            if target_id.upper() != instance.upper():
                raise GpuError('目标独显设备实例已变化，停止操作。', current)
            state = current.get('target_state') or current.get('nvidia_state')
            report = {
                'version': 1, 'operation': 'pnp_enable' if enabled else 'pnp_disable',
                'instance_id': instance, 'before': current,
                'started_utc': datetime.now(timezone.utc).isoformat(),
                'applied': False, 'persistent': False, 'status': 'pending', 'rollback': None,
            }
            path = self.backup_dir / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ_') + uuid.uuid4().hex[:8] + '.json')
            self._save(path, report)
            attempted = False
            try:
                if not enabled:
                    if state != 'enabled':
                        raise GpuError('独显驱动当前未正常运行，无法执行标准停用。', current)
                    facts = current.get('facts') or {}
                    if verify_outputs and facts.get('outputs_on_igpu') is not True:
                        raise GpuError(facts.get('display_reason') or '活动屏幕未确认均由核显输出，停止停用。', current)
                    if facts.get('has_blocking_processes'):
                        raise GpuError(OCCUPIED, current)
                    code = self._devices().set_enabled(instance, False)
                    attempted = True
                    report['configret'] = code
                    if code:
                        raise GpuError(f'Windows 拒绝显卡停用，CONFIGRET=0x{code:08X}。', configret=code)
                    verified, after = self._wait_for(instance, False, attempts=10)
                    report['after'] = after
                    if not verified:
                        raise GpuError('独显未进入已停用状态（代码 22）或需要重启。')
                    checked = self.snapshot(include_activity=False)
                    report['after_snapshot'] = checked
                    c_facts = checked.get('facts') or {}
                    expected_igpu = str(igpu_instance_id or checked.get('igpu_instance_id') or '').upper()
                    actual_igpu = str(checked.get('igpu_instance_id') or '').upper()
                    if (checked.get('target_state') != 'disabled'
                            or checked.get('target_instance_id', '').upper() != instance.upper()
                            or c_facts.get('igpu_ready') is not True
                            or (expected_igpu and actual_igpu != expected_igpu)
                            or (verify_outputs and c_facts.get('outputs_on_igpu') is not True)):
                        raise GpuError('停用后核显状态或显示输出未确认，开始恢复原独显驱动。')
                else:
                    if state == 'enabled':
                        report.update(status='already_enabled', applied=True, after_snapshot=current)
                        self._save(path, report)
                        return report
                    if state != 'disabled':
                        raise GpuError('仅能恢复设备管理器错误码 22 的目标独显；当前状态不允许启用。', current)
                    code = self._devices().set_enabled(instance, True)
                    attempted = True
                    report['configret'] = code
                    if code:
                        raise GpuError(f'Windows 拒绝显卡启用，CONFIGRET=0x{code:08X}。', configret=code)
                    verified, after = self._wait_for(instance, True, attempts=10)
                    report['after'] = after
                    if not verified:
                        raise GpuError('独显驱动未恢复到正常启用状态。')
                    report['after_snapshot'] = self.snapshot(include_activity=False)
                report.update(status='applied', applied=True)
                self._save(path, report)
                return report
            except Exception as exc:
                report.update(status='failed', error=str(exc), applied=False)
                if attempted and not enabled:
                    try:
                        data = self._devices().snapshot()
                        matches = [d for d in data['devices'] if d['instance_id'].upper() == instance.upper()]
                        if len(matches) == 1 and _disabled(matches[0]):
                            rb_code = self._devices().set_enabled(instance, True)
                            restored, after = self._wait_for(instance, True, attempts=10)
                            report['rollback'] = {'attempted': True, 'configret': rb_code,
                                                  'restored': rb_code == 0 and restored, 'after': after}
                            if rb_code or not restored:
                                report['status'] = 'recovery_needed'
                        elif len(matches) == 1 and _healthy(matches[0]):
                            report['rollback'] = {'attempted': False, 'restored': True, 'reason': '设备仍在运行。'}
                        else:
                            report.update(status='recovery_needed', rollback={'attempted': False, 'reason': '目标状态异常，未追加写入。'})
                    except Exception as rollback_error:
                        report.update(status='recovery_needed', rollback={'attempted': False, 'error': str(rollback_error)})
                try:
                    self._save(path, report)
                except OSError as log_error:
                    report['log_error'] = str(log_error)
                raise GpuError(str(exc) + f' 诊断记录：{path}', report) from exc

    def set_enabled(self, enabled, acknowledged=False, *, expected_instance=None):
        import gpu_modes
        if type(enabled) is not bool:
            raise GpuError('enabled 必须是布尔值。')
        if not enabled and acknowledged is not True:
            raise GpuError('停用独显驱动前必须明确确认：这不保证断电，未保存的图形工作可能受影响。')
        with gpu_modes.operation_lock(), _LOCK:
            current = self.snapshot(include_activity=not enabled)
            action = 'enable' if enabled else 'disable'
            if expected_instance and (current.get('target_instance_id') or '').upper() != expected_instance.upper():
                raise GpuError('独显设备实例已变化，未修改驱动。', current)
            if not current['can_' + action]:
                msg = ('；'.join(current['reasons'][action])
                       or current.get('action_reason')
                       or f'当前状态不允许执行独显{"启用" if enabled else "停用"}操作。')
                raise GpuError(msg, current)
            if not enabled and current.get('action') == 'disable':
                return self.pnp_set_enabled(current['target_instance_id'], False,
                                            igpu_instance_id=current.get('igpu_instance_id'))
            if enabled and not current.get('cut_supported'):
                return self.pnp_set_enabled(current['target_instance_id'], True)
            instance = current['target_instance_id']
            report = {'version': 1, 'operation': action, 'instance_id': instance,
                      'acknowledged': bool(acknowledged), 'before': current,
                      'started_utc': datetime.now(timezone.utc).isoformat(),
                      'applied': False, 'persistent': False, 'power_note': POWER_NOTE,
                      'status': 'pending', 'rollback': None}
            path = self.backup_dir / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ_') + uuid.uuid4().hex[:8] + '.json')
            self._save(path, report)  # Durable restore identity before CM mutation.
            attempted = False
            try:
                if not enabled:
                    # Windows owns shell context migration. Never evict Explorer
                    # or retry a veto by closing the taskbar or shell hosts.
                    if self.shell_probe:
                        shell = report['desktop'] = {'before': self.shell_probe()}
                        if not shell['before'].get('alive'):
                            raise GpuError('桌面和任务栏未同时响应，未停用独显。')
                    t0 = time.monotonic()
                    attempted = True
                    code = self._devices().set_enabled(instance, False)
                    report['disable_elapsed_ms'] = round((time.monotonic() - t0) * 1000)
                    report['configret'] = code
                    verified, after = self._wait_for(instance, False) if code == 0 else (False, None)
                    report['after'] = after
                    # A shell thread can briefly be busy during device removal.
                    # Check again after the PnP readback, before any power cut.
                    if self.shell_probe:
                        for attempt in range(5):
                            if attempt:
                                self.sleep(0.15)
                            shell['after'] = self.shell_probe()
                            shell['after_samples'] = attempt + 1
                            if shell['after'].get('alive'):
                                break
                        shell['same_pid'] = shell['before']['pid'] == shell['after']['pid']
                        if not code and (not shell['after'].get('alive') or not shell['same_pid']):
                            raise GpuError('停用后桌面或任务栏状态异常，已中止断电，尝试恢复独显驱动。')
                    if code == CR_REMOVE_VETOED:
                        raise GpuError('Windows 拒绝停用独显（CONFIGRET=0x00000017），已保留桌面。'
                                       '请保存工作并退出占用独显的应用后重试。')
                else:
                    code = self._devices().set_enabled(instance, True)
                    attempted = True
                    # PCI children can still be starting after CM_Enable_DevNode returns.
                    # Wait for readback only. Never issue a second enable on timeout.
                    verified, after = self._wait_for(instance, True, attempts=21) if code == 0 else (False, None)
                    report['configret'] = code
                    report['after'] = after
                if code:
                    raise GpuError(f'Windows 拒绝显卡操作，CONFIGRET=0x{code:08X}。')
                if not verified:
                    if enabled and not (after or {}).get('needs_restart'):
                        raise GpuError('Windows 尚未确认驱动启动，已保留供电，请稍后点击“恢复独显”。')
                    raise GpuError('设备未达到预期状态或需要重启；不能报告操作成功。')
                if not enabled:
                    checked = self.snapshot(include_activity=False)
                    report['after_snapshot'] = checked
                    igpu_id = str(checked.get('igpu_instance_id') or '').upper()
                    display = checked.get('display') or {}
                    active = [p for p in display.get('paths', []) if p.get('active')]
                    if (not checked['can_enable'] or checked['target_instance_id'] != instance or
                            not (checked.get('facts') or {}).get('igpu_ready') or not igpu_id or not active or
                            display.get('active_paths_known') is not True or
                            any(not _adapter_instance(p.get('adapter_device_path')) or
                                not _adapter_instance(p.get('source_adapter_device_path')) or
                                'VEN_10DE&' in str(p.get('adapter_device_path') or '').upper() or
                                'VEN_10DE&' in str(p.get('source_adapter_device_path') or '').upper()
                                for p in active) or
                            not any(p.get('internal') is True and p.get('available') is True and
                                    _adapter_instance(p.get('adapter_device_path')) == igpu_id
                                    for p in active)):
                        raise GpuError('停用后的 AMD 内屏或设备状态未确认，开始尝试恢复原独显驱动。')
                report.update(status='applied', applied=True)
                self._save(path, report)
                return report
            except Exception as exc:
                report.update(status='failed', error=str(exc), applied=False)
                # Only undo our disable by re-enabling the exact instance. An
                # enable failure never cuts power to a potentially active GPU.
                if attempted and not enabled:
                    try:
                        data = self._devices().snapshot()
                        matches = [d for d in data['devices'] if d['instance_id'].upper() == instance.upper()]
                        if len(matches) == 1 and _disabled(matches[0]):
                            gate = self._gate()
                            if not isinstance(gate, dict) or gate.get('allowed') is not True:
                                raise GpuError('Eco 状态变化，未执行自动恢复；请保留日志并使用原恢复流程。')
                            rollback_code = self._devices().set_enabled(instance, True)
                            restored, after = self._wait_for(instance, True)
                            report['rollback'] = {'attempted': True, 'configret': rollback_code,
                                                  'restored': rollback_code == 0 and restored, 'after': after}
                            if rollback_code or not restored:
                                report['status'] = 'recovery_needed'
                        elif len(matches) == 1 and matches[0].get('problem_code') == CM_PROB_DISABLED:
                            report.update(status='recovery_needed', rollback={'attempted': False,
                                'reason': '独显停用后状态不明确或需要重启，未追加写入；请保存工作并重启恢复。'})
                        else:
                            report['rollback'] = {'attempted': False, 'reason': '目标不再是错误码 22，未追加写入。'}
                    except Exception as rollback_error:
                        report.update(status='recovery_needed', rollback={'attempted': False, 'error': str(rollback_error)})
                try:
                    self._save(path, report)
                except OSError as log_error:
                    report['log_error'] = str(log_error)
                raise GpuError(str(exc) + f' 诊断记录：{path}', report) from exc


_controller = Controller()


def snapshot(include_activity=True):
    return _controller.snapshot(include_activity=include_activity)


def set_enabled(enabled, acknowledged=False, *, expected_instance=None):
    return _controller.set_enabled(enabled, acknowledged, expected_instance=expected_instance)


def restore_sample(instance, *, check_display):
    return _controller.restore_sample(instance, check_display=check_display)


def pnp_set_enabled(instance, enabled, *, igpu_instance_id=None, verify_outputs=True):
    return _controller.pnp_set_enabled(
        instance, enabled, igpu_instance_id=igpu_instance_id, verify_outputs=verify_outputs)


def _op_store():
    return _controller._op_store()

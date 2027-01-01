"""Stop/restore the reviewed dGPU audio and GPP9 through normal Windows PnP.

This is a GPIO preparation step, not a D3cold or PCIe-L2 claim.  It does not
write GPIO, PCI configuration, firmware variables, or persistent disable flags.
Only devices changed by this session are restored, after GPIO power is high.
"""
import json
import os
from pathlib import Path
import threading
import time
from datetime import datetime, timezone

import device_identity
import gpu_runtime


ROOT = gpu_runtime.GPP9
GPU = gpu_runtime.NVIDIA
AUDIO = ('10DE', '22E9', '000010DE')
_LOCK = threading.RLock()
RESTORE_NAMES = {'root': 'GPP9 根端口', 'audio': 'NVIDIA 音频', 'audio_child': 'NVIDIA 音频子端点'}
CHILD_WAIT_ATTEMPTS = 51
CHILD_WAIT_INTERVAL = 0.2


def _boot_id():
    try:
        import gpu_modes
        return gpu_modes.boot_id()
    except Exception:
        return None


def _default_audio_release():
    import gpu_services
    info = {}
    try:
        info['audio_graph'] = gpu_services.recycle_audio_graph()
    except Exception as exc:
        info['audio_graph_error'] = str(exc)
    return info


def _now():
    return datetime.now(timezone.utc).isoformat()


def _functions(identity):
    import gpu_power
    return gpu_power.functions_snapshot(identity)


def _gpio():
    import gpio_signed
    return gpio_signed.snapshot()


def _root(identity):
    rows = identity.get('target_root') or []
    if identity.get('target_root_identity') != 'CONFIRMED' or len(rows) != 1:
        raise RuntimeError('未确认唯一 GPP9 根端口，未修改供电域设备。')
    row = rows[0]
    instance = row.get('InstanceId', '')
    if (gpu_runtime.pci_identity(instance) != ROOT or
            'PCIROOT(0)#PCI(0301)' not in [str(p).upper() for p in row.get('LocationPaths', [])] or
            row.get('parent_instance', '').upper() != r'ACPI\PNP0A08\0'):
        raise RuntimeError('GPP9 硬件或路径不匹配，未修改供电域设备。')
    return instance


class Controller:
    def __init__(self, devices=None, identity_provider=None, functions_provider=None,
                 gpio_provider=None, firmware_gate=None, path=None, sleep=None,
                 boot_id_provider=None, audio_release=None):
        self._production_devices = devices is None
        self.devices = devices
        self.identity_provider = identity_provider or device_identity.get_identity
        self.functions_provider = functions_provider or _functions
        self.gpio_provider = gpio_provider or _gpio
        self.firmware_gate = firmware_gate or gpu_runtime._firmware_gate
        self.path = Path(path or Path(__file__).with_name('gpio_domain') / 'session.json')
        self.sleep = sleep or time.sleep
        self.boot_id_provider = boot_id_provider or (_boot_id if self._production_devices else (lambda: None))
        self.audio_release = audio_release or (_default_audio_release if self._production_devices else None)

    def _api(self):
        if self.devices is None:
            self.devices = gpu_runtime.WindowsDevices()
        return self.devices

    def _status(self, instance):
        api = self._api()
        return api._status(api._locate(instance))

    def _save(self, record):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def _load(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise RuntimeError('供电域恢复记录无法读取：' + str(exc)) from exc
        if (not isinstance(value, dict) or value.get('version') != 1 or
                type(value.get('pending')) is not bool or not isinstance(value.get('devices'), list)):
            raise RuntimeError('供电域恢复记录格式不正确，未修改设备。')
        return value

    def _reconcile_stale_record(self, record):
        """Clear a non-persistent pending journal once reboot/OS already restored all owned devices."""
        if not record or not record.get('pending'):
            return record
        try:
            pins = self.gpio_provider()
        except Exception:
            return record
        gpio_high = (pins.get('available') is True and all(
            type(pins.get(name)) is int and 0 <= pins[name] < 0xFF and (pins[name] & 0xC1) == 0xC1
            for name in ('gpio9', 'gpio40')))
        if not gpio_high:
            return record
        root = record.get('root_instance')
        if not root:
            return record
        try:
            if not gpu_runtime._healthy(self._status(root)):
                return record
        except Exception:
            return record
        attempted = [item for item in record.get('devices', []) if item.get('attempted')]
        if not attempted:
            return record
        for item in attempted:
            kind = item.get('kind')
            inst = item.get('resolved_instance_id') or item.get('instance_id')
            if not inst:
                return record
            try:
                st = self._status(inst)
            except Exception as exc:
                if kind == 'audio_child' and getattr(exc, 'configret', None) == gpu_runtime.CR_NO_SUCH_DEVNODE:
                    continue
                return record
            if not gpu_runtime._healthy(st):
                return record
        gpu_inst = record.get('gpu_instance')
        if gpu_inst:
            try:
                gpu_st = self._status(gpu_inst)
                if not gpu_st.get('status_known'):
                    return record
            except Exception:
                return record
        current_boot = self.boot_id_provider()
        reason = ('reboot_restored' if current_boot and record.get('boot_id')
                  and current_boot != record.get('boot_id') else 'os_already_active')
        updated = {**record, 'pending': False, 'status': 'reconciled_active',
                   'reconciled_utc': _now(), 'reconciled_reason': reason}
        updated.pop('restore_error', None)
        self._save(updated)
        return updated

    def snapshot(self):
        with _LOCK:
            record = self._reconcile_stale_record(self._load())
            if record is None:
                return {'pending': False, 'status': 'idle', 'devices': [], 'warnings': []}
            return {**record, 'log_path': str(self.path)}

    def _wait(self, instance, enabled):
        latest = None
        for attempt in range(20):
            try:
                latest = self._status(instance)
                if (gpu_runtime._healthy(latest) if enabled else gpu_runtime._disabled(latest)):
                    return latest
            except Exception:
                # After restoring the parent, children can appear asynchronously.
                pass
            if attempt != 19:
                self.sleep(0.1)
        raise RuntimeError('设备未达到预期 PnP 状态：' + instance)

    def _restore_context(self, record):
        if not self._api().is_admin():
            raise RuntimeError('恢复供电域设备需要管理员权限。')
        gate = self.firmware_gate()
        if not isinstance(gate, dict) or gate.get('allowed') is not True:
            raise RuntimeError((gate or {}).get('reason') or 'Eco 状态未确认，未恢复供电域设备。')
        identity = self.identity_provider()
        if _root(identity).upper() != record.get('root_instance', '').upper():
            raise RuntimeError('当前 GPP9 与恢复记录不一致，未恢复供电域设备。')
        pins = self.gpio_provider()
        if (pins.get('available') is not True or any(
                type(pins.get(name)) is not int or not 0 <= pins[name] < 0xFF or pins[name] & 0xC1 != 0xC1
                for name in ('gpio9', 'gpio40'))):
            raise RuntimeError('请先完成 GPIO 上电并确认两个控制位均为高，再恢复供电域设备。')
        return identity

    def _rediscover_children(self, record):
        """Rescan only GPP9, then wait for asynchronously reported children."""
        root = record['root_instance']
        need_audio = any(item.get('kind') == 'audio' and item.get('attempted')
                         for item in record['devices'])
        missing = []
        for attempt in range(CHILD_WAIT_ATTEMPTS):
            identity = self._restore_context(record)
            if not gpu_runtime._healthy(self._status(root)):
                raise RuntimeError('GPP9 尚未恢复运行，未重新枚举子设备。')
            tree = self.functions_provider(identity)
            if tree.get('known') is not True:
                raise RuntimeError('无法完整读取 GPP9 子设备，未继续恢复。')
            pci = [row for row in tree.get('functions', [])
                   if str(row.get('instance_id', '')).upper().startswith('PCI\\')]
            if any(gpu_runtime.pci_identity(row['instance_id']) not in (GPU, AUDIO) for row in pci):
                raise RuntimeError('GPP9 下出现未识别的 PCI 功能，未继续恢复。')
            matches = {kind: [row for row in pci if gpu_runtime.pci_identity(row['instance_id']) == hardware]
                       for kind, hardware in (('gpu', GPU), ('audio', AUDIO))}
            if any(len(rows) > 1 for rows in matches.values()):
                raise RuntimeError('GPP9 下的独显或音频设备不唯一，未继续恢复。')
            missing = [label for kind, label in (('gpu', 'NVIDIA 独显'), ('audio', 'NVIDIA 音频'))
                       if (kind == 'gpu' or need_audio) and not matches[kind]]
            if not missing:
                resolved = {kind: rows[0]['instance_id'] for kind, rows in matches.items() if rows}
                record['rediscovered_devices'] = resolved
                self._save(record)
                return resolved
            # At most two bus queries per explicit restore, five seconds apart.
            if attempt in (0, 25):
                entry = {'root_instance': root, 'started_utc': _now(), 'missing': missing,
                         'status': 'pending'}
                record.setdefault('reenumeration_attempts', []).append(entry)
                self._save(record)
                code = self._api().reenumerate(root)
                entry.update(configret=code, status='requested' if code == 0 else 'failed')
                self._save(record)
                if code:
                    raise RuntimeError(f'Windows 拒绝重新枚举 GPP9，CONFIGRET=0x{code:08X}。')
            if attempt + 1 < CHILD_WAIT_ATTEMPTS:
                self.sleep(CHILD_WAIT_INTERVAL)
        raise RuntimeError('GPIO 控制位已上电，GPP9 已启用，但' + '、'.join(missing) +
            '在定向重扫并等待 10 秒后仍未重新枚举。请保存工作后重新启动电脑；恢复记录已保留。')

    def _valid_record_device(self, item):
        kind = item.get('kind')
        inst = str(item.get('instance_id') or '')
        if kind == 'root':
            return gpu_runtime.pci_identity(inst) == ROOT
        if kind == 'audio':
            return gpu_runtime.pci_identity(inst) == AUDIO
        if kind == 'audio_child':
            return inst.upper().startswith(('HDAUDIO\\', 'SWD\\MMDEVAPI\\'))
        return False

    def _restore_devices(self, record, *, rediscover=False):
        resolved = None
        for item in record['devices']:
            if not self._valid_record_device(item):
                raise RuntimeError('恢复记录的硬件身份不匹配，未修改该设备。')
        # The root must be running before its audio child and HDAUDIO endpoints can be located.
        order_key = lambda d: (0 if d['kind'] == 'root' else 1 if d['kind'] == 'audio'
                               else 2 + int(d.get('depth', 1)))
        for item in sorted(record['devices'], key=order_key):
            if not item.get('attempted') or item.get('restored') and not rediscover:
                continue
            instance = item['instance_id']
            label = RESTORE_NAMES[item['kind']]
            status = None
            missing_child_ok = False
            # A parent's successful start can precede its child's enumeration.
            max_attempts = 6 if item['kind'] == 'audio_child' else 20
            for attempt in range(max_attempts):
                try:
                    status = self._status(instance)
                    # A freshly enumerated controller may have no problem
                    # code yet still be waiting for DN_STARTED.
                    if (rediscover and item['kind'] in ('root', 'audio')
                            and status.get('problem_code') == 0 and not status.get('started')
                            and not status.get('needs_restart') and attempt + 1 < max_attempts):
                        self.sleep(0.1)
                        continue
                    break
                except Exception as exc:
                    if item['kind'] == 'audio_child' and (
                            getattr(exc, 'configret', None) == gpu_runtime.CR_NO_SUCH_DEVNODE
                            or 'missing' in str(exc).lower()):
                        if attempt + 1 == max_attempts:
                            missing_child_ok = True
                            break
                        self.sleep(0.1)
                        continue
                    if (rediscover and item['kind'] == 'audio' and
                            getattr(exc, 'configret', None) == gpu_runtime.CR_NO_SUCH_DEVNODE):
                        resolved = resolved or self._rediscover_children(record)
                        instance = resolved['audio']
                        item['resolved_instance_id'] = instance
                        if attempt == max_attempts - 1:
                            raise RuntimeError(label + '在重新枚举后再次消失，恢复记录已保留。') from exc
                        self.sleep(0.1)
                        continue
                    if attempt == max_attempts - 1:
                        raise RuntimeError(label + '恢复未完成：' + str(exc)) from exc
                    self.sleep(0.1)
            if missing_child_ok:
                item.update(restored=True, restore_note='音频子端点已随父设备自动管理或当前未连接。')
                self._save(record)
                continue
            if gpu_runtime._healthy(status):
                item.update(restored=True, restore_note='设备已经启用，未重复操作。')
            elif gpu_runtime._disabled(status):
                if rediscover:
                    self._restore_context(record)
                item.update(restored=False, restore_started_utc=_now())
                self._save(record)
                code = self._api().set_enabled(instance, True)
                item['restore_configret'] = code
                self._save(record)
                if code:
                    if item['kind'] == 'audio_child':
                        item.update(restored=True, restore_note=f'子端点由系统接管（0x{code:08X}）。')
                        self._save(record)
                        continue
                    raise RuntimeError(f'Windows 拒绝恢复{label}，CONFIGRET=0x{code:08X}。')
                item['after_restore'] = self._wait(instance, True)
                item['restored'] = True
            else:
                if item['kind'] == 'audio_child':
                    item.update(restored=True, restore_note='音频子端点当前无需手动恢复。')
                    self._save(record)
                    continue
                raise RuntimeError(label + '当前不是可恢复的停用状态：' + instance)
            self._save(record)
        # New journals retain the exact GPU identity even when audio was
        # already disabled and therefore has no owned restoration entry.
        if rediscover and record.get('gpu_instance'):
            if gpu_runtime.pci_identity(record['gpu_instance']) != GPU:
                raise RuntimeError('恢复记录的独显身份不匹配，未继续恢复。')
            try:
                self._status(record['gpu_instance'])
            except gpu_runtime.GpuError as exc:
                if exc.configret != gpu_runtime.CR_NO_SUCH_DEVNODE:
                    raise
                if resolved is None:
                    self._rediscover_children(record)

    def _confirm_stopped(self, record, functions):
        """Recheck the original nodes. Only a stopped parent may hide children."""
        if any(item.get('changed') for item in record['devices']):
            self.sleep(0.2)
        stopped = record['root_stopped']
        for row in functions:
            try:
                status = self._status(row['instance_id'])
            except gpu_runtime.GpuError as exc:
                if stopped and exc.configret == gpu_runtime.CR_NO_SUCH_DEVNODE:
                    continue
                raise
            if not gpu_runtime._disabled(status):
                raise RuntimeError('独显或 NVIDIA 音频停用状态已变化，未切断供电。')
        root = self._status(record['root_instance'])
        if not (gpu_runtime._disabled(root) if stopped else gpu_runtime._healthy(root)):
            raise RuntimeError('GPP9 根端口状态已变化，未切断供电。')
        record['root_after_settle'] = root

    def prepare(self, report, *, allow_unpowered_root=False, op_id=None):
        with _LOCK:
            # A second cut while already low must never wake or cycle a device.
            if report.get('gpio_low') is True and not allow_unpowered_root:
                return {**self.snapshot(), 'already_low': True}
            previous = self._reconcile_stale_record(self._load())
            if previous and previous.get('pending'):
                raise RuntimeError('存在未完成的供电域恢复记录，请先点击“恢复独显”完成上电。')
            api = self._api()
            if not api.is_admin():
                raise RuntimeError('停用供电域设备需要管理员权限。')
            gate = self.firmware_gate()
            if not isinstance(gate, dict) or gate.get('allowed') is not True:
                raise RuntimeError((gate or {}).get('reason') or 'Eco 状态未确认，未修改供电域设备。')
            identity = self.identity_provider()
            root = _root(identity)
            if root.upper() != _root(report.get('identity') or {}).upper():
                raise RuntimeError('GPP9 身份已变化，未修改设备。')
            tree = self.functions_provider(identity)
            if tree.get('known') is not True:
                raise RuntimeError('无法完整枚举 GPP9 子设备，未修改供电域设备。')
            pci = [r for r in tree.get('functions', [])
                   if str(r.get('instance_id', '')).upper().startswith('PCI\\')]
            if any(gpu_runtime.pci_identity(r['instance_id']) not in (GPU, AUDIO) for r in pci):
                raise RuntimeError('GPP9 下存在未识别的 PCI 功能，未修改供电域设备。')
            gpu = [r for r in pci if gpu_runtime.pci_identity(r['instance_id']) == GPU]
            audio = [r for r in pci if gpu_runtime.pci_identity(r['instance_id']) == AUDIO]
            root_status = self._status(root)
            root_disabled = gpu_runtime._disabled(root_status)
            unpowered = False
            if allow_unpowered_root:
                pins = self.gpio_provider()
                unpowered = pins.get('available') is True and all(
                    isinstance(pins.get(name), int) and pins[name] & 0xC1 == 0x80
                    for name in ('gpio9', 'gpio40'))
                if not unpowered:
                    raise RuntimeError('GPIO 已不再全低，未执行断电后的 GPP9 停用测试。')
            if len(gpu) > 1 or len(audio) > 1 or (not gpu and not root_disabled and not unpowered):
                raise RuntimeError('未确认唯一独显及其供电域，未修改设备。')
            if any(not gpu_runtime._disabled(r) for r in gpu):
                raise RuntimeError('请先停用独显驱动并确认错误码 22，再执行 GPIO 关电。')
            entries, warnings = [], []
            audio_released = False
            if audio:
                audio_children = [
                    r for r in tree.get('functions', [])
                    if str(r.get('instance_id', '')).upper().startswith(('HDAUDIO\\', 'SWD\\MMDEVAPI\\'))
                ]
                audio_children.sort(key=lambda r: -int(r.get('depth', 1)))
                for child in audio_children:
                    try:
                        c_status = self._status(child['instance_id'])
                    except Exception:
                        continue
                    if gpu_runtime._disabled(c_status):
                        continue
                    if gpu_runtime._healthy(c_status) and c_status.get('disableable') is True:
                        entries.append(dict(
                            kind='audio_child', instance_id=child['instance_id'],
                            depth=int(child.get('depth', 1)), before=c_status,
                            attempted=False, changed=False, restored=False))
            for row in audio:
                status = self._status(row['instance_id'])
                if gpu_runtime._disabled(status):
                    continue
                if (not gpu_runtime._healthy(status) or status.get('disableable') is not True) and self.audio_release:
                    self.audio_release()
                    audio_released = True
                    self.sleep(0.25)
                    status = self._status(row['instance_id'])
                if not gpu_runtime._healthy(status) or status.get('disableable') is not True:
                    raise RuntimeError('NVIDIA 音频无法正常停用，未切断供电。')
                entries.append(dict(kind='audio', instance_id=row['instance_id'], before=status,
                                    attempted=False, changed=False, restored=False))
            if not root_disabled:
                if not gpu_runtime._healthy(root_status):
                    raise RuntimeError('GPP9 根端口状态异常，未切断供电。')
                if root_status.get('disableable') is True:
                    entries.append(dict(kind='root', instance_id=root, before=root_status,
                                        attempted=False, changed=False, restored=False))
                else:
                    warnings.append('Windows 未报告 GPP9 可停用；仅停用音频，根端口低功耗仍未确认。')
            record = dict(version=1, pending=True, status='preparing', root_instance=root, op_id=op_id,
                          gpu_instance=gpu[0]['instance_id'] if gpu else None,
                          boot_id=self.boot_id_provider(),
                          started_utc=_now(), devices=entries, warnings=warnings,
                          root_stopped=root_disabled, d3cold_confirmed=False,
                          unpowered_root_test=unpowered)
            if self._production_devices and (not op_id or not record.get('boot_id')):
                raise RuntimeError('缺少操作编号或启动会话，已停止供电域准备。')
            self._save(record)
            try:
                for item in entries:
                    if any(not gpu_runtime._disabled(self._status(row['instance_id'])) for row in gpu):
                        raise RuntimeError('独显在准备过程中重新启用，未继续停止供电域设备。')
                    if item['kind'] == 'audio_child':
                        try:
                            cur = self._status(item['instance_id'])
                        except Exception:
                            item.update(attempted=False, changed=False, restored=True,
                                        stop_note='音频子端点已提前卸载。')
                            self._save(record)
                            continue
                        if gpu_runtime._disabled(cur):
                            item.update(attempted=False, changed=False, restored=True)
                            self._save(record)
                            continue
                    item.update(attempted=True, stop_started_utc=_now())
                    self._save(record)  # Recovery intent is durable before PnP changes.
                    code = api.set_enabled(item['instance_id'], False)
                    if code and item['kind'] in ('audio', 'audio_child') and self.audio_release and not audio_released:
                        record['audio_release'] = self.audio_release()
                        audio_released = True
                        self.sleep(0.25)
                        try:
                            cur = self._status(item['instance_id'])
                        except Exception:
                            cur = None
                        if cur and gpu_runtime._disabled(cur):
                            code = 0
                        elif cur and gpu_runtime._healthy(cur) and cur.get('disableable') is True:
                            code = api.set_enabled(item['instance_id'], False)
                    item['stop_configret'] = code
                    self._save(record)
                    if code:
                        if item['kind'] == 'audio_child':
                            item.update(attempted=False, changed=False, restored=True,
                                        stop_note=f'音频子端点将随父控制器一并停用（0x{code:08X}）。')
                            self._save(record)
                            continue
                        raise RuntimeError(f'Windows 拒绝停用 {item["kind"]}，CONFIGRET=0x{code:08X}。')
                    try:
                        item['after_stop'] = self._wait(item['instance_id'], False)
                    except Exception:
                        if item['kind'] in ('audio', 'audio_child') and self.audio_release and not audio_released:
                            record['audio_release'] = self.audio_release()
                            audio_released = True
                            self.sleep(0.25)
                            item['after_stop'] = self._wait(item['instance_id'], False)
                        elif item['kind'] == 'audio_child':
                            item.update(changed=True, stop_note='子端点在停用过程中已移除。')
                            self._save(record)
                            continue
                        else:
                            raise
                    item['changed'] = True
                    if item['kind'] == 'root':
                        record['root_stopped'] = True
                    self._save(record)
                if not unpowered:
                    self._confirm_stopped(record, gpu + audio)
                record.update(status='prepared', prepared_utc=_now())
                self._save(record)
                return {**record, 'log_path': str(self.path)}
            except Exception as exc:
                record.update(status='prepare_failed', error=str(exc))
                if unpowered:
                    # A failed empty-port test must not start a root while its
                    # child power control is low. Explicit power-on comes first.
                    record.update(status='recovery_needed',
                                  restore_error='请先 GPIO 上电，再恢复 GPP9。')
                else:
                    try:
                        self._restore_devices(record)
                        record.update(pending=False, status='rolled_back')
                    except Exception as rollback:
                        record.update(status='recovery_needed', restore_error=str(rollback))
                error = RuntimeError(str(exc) + ' 未执行 GPIO；供电域记录：' + str(self.path))
                try:
                    self._save(record)
                except Exception as journal_error:
                    error.add_note('供电域记录保存失败：' + str(journal_error))
                error.domain_changed = True
                error.domain_restored = record.get('pending') is False
                raise error from exc

    def mark_power_phase(self, op_id, phase):
        with _LOCK:
            record = self._load()
            if (not record or record.get('pending') is not True
                    or record.get('op_id') != op_id):
                raise RuntimeError('供电域记录已变化，已停止操作。')
            record['power_phase'] = phase
            self._save(record)

    def validate_gpio_only(self, report):
        """Recheck an already-stopped domain without any PnP writes."""
        with _LOCK:
            if not self._api().is_admin():
                raise RuntimeError('GPIO 关电需要管理员权限。')
            identity = self.identity_provider()
            root = _root(identity)
            if root.upper() != _root(report.get('identity') or {}).upper():
                raise RuntimeError('GPP9 身份已变化，未执行 GPIO 关电。')
            status = self._status(root)
            root_disabled = gpu_runtime._disabled(status)
            if not (root_disabled or gpu_runtime._healthy(status)):
                raise RuntimeError('GPP9 当前状态未确认，未执行 GPIO 关电。')
            tree = self.functions_provider(identity)
            if tree.get('known') is not True:
                raise RuntimeError('无法完整枚举 GPP9 子设备，未执行 GPIO 关电。')
            pci = [row for row in tree.get('functions', [])
                   if str(row.get('instance_id', '')).upper().startswith('PCI\\')]
            if any(gpu_runtime.pci_identity(row['instance_id']) not in (GPU, AUDIO) for row in pci):
                raise RuntimeError('GPP9 下存在未识别的 PCI 功能，未执行 GPIO 关电。')
            gpu = [row for row in pci if gpu_runtime.pci_identity(row['instance_id']) == GPU]
            audio = [row for row in pci if gpu_runtime.pci_identity(row['instance_id']) == AUDIO]
            if len(gpu) > 1 or len(audio) > 1:
                raise RuntimeError('供电域设备不唯一，未执行 GPIO 关电。')
            if any(not gpu_runtime._disabled(row) for row in gpu):
                raise RuntimeError('请先关闭独显驱动；GPIO 关电不会替你停用驱动。')
            previous = self._load()
            if (not root_disabled or not previous or previous.get('pending') is not True
                    or previous.get('root_stopped') is not True
                    or previous.get('status') != 'prepared'
                    or previous.get('power_phase') != 'off_confirmed'
                    or not previous.get('op_id') or previous['op_id'] != report.get('op_id')
                    or not previous.get('boot_id') or previous['boot_id'] != self.boot_id_provider()
                    or str(previous.get('root_instance', '')).upper() != root.upper()):
                raise RuntimeError('未确认同一轮已关电且端口已停用的记录，禁止补拉。')
            if any(not gpu_runtime._disabled(row) for row in audio):
                raise RuntimeError('NVIDIA 音频仍在运行，请先使用“关闭独显”完成停用。')
            return {**(previous or {}), 'root_stopped': root_disabled, 'gpio_only': True}

    def restore(self):
        import gpu_modes
        with gpu_modes.operation_lock(), _LOCK:
            record = self._load()
            if not record or not record.get('pending'):
                return {'pending': False, 'status': 'idle', 'devices': [], 'warnings': []}
            self._restore_context(record)
            record.update(status='restoring', power_phase='restoring', restore_started_utc=_now())
            self._save(record)
            try:
                self._restore_devices(record, rediscover=True)
                # Keep the recovery journal pending until all controllers
                # we changed are healthy together, including a remapped audio node.
                for item in record['devices']:
                    if item.get('attempted') and item['kind'] in ('root', 'audio'):
                        instance = item.get('resolved_instance_id') or item['instance_id']
                        item['after_restore'] = self._wait(instance, True)
                record.update(pending=False, status='restored', restored_utc=_now())
                record.pop('restore_error', None)
                self._save(record)
                return {**record, 'log_path': str(self.path)}
            except Exception as exc:
                record.update(status='recovery_needed', restore_error=str(exc))
                self._save(record)
                raise RuntimeError(str(exc) + ' 恢复记录已保留：' + str(self.path)) from exc


_controller = Controller()


def read_session(path=None):
    """Read-only pending/session state; never reconciles or writes."""
    path = Path(path or _controller.path)
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'exists': False, 'pending': False, 'root_instance': None, 'error': None}
    except (OSError, ValueError) as exc:
        return {'exists': False, 'pending': False, 'root_instance': None, 'error': str(exc)}
    if (not isinstance(value, dict) or value.get('version') != 1
            or type(value.get('pending')) is not bool or not isinstance(value.get('devices'), list)):
        return {'exists': True, 'pending': False, 'root_instance': None,
                'error': '供电域恢复记录格式不正确。'}
    return {'exists': True, 'pending': value.get('pending') is True,
            'root_instance': value.get('root_instance'), 'op_id': value.get('op_id'), 'error': None}


def mark_power_phase(op_id, phase):
    _controller.mark_power_phase(op_id, phase)


def verify_restore_target():
    """Verify this machine's unique GPP9 root and record ownership before power-on."""
    identity = device_identity.get_identity()
    root = _root(identity)
    record = _controller._load()
    if record and record.get('pending'):
        if (not record.get('root_instance') or not record.get('op_id')
                or not record.get('boot_id') or record.get('pending') is not True):
            raise RuntimeError('供电域记录不完整，未执行恢复。')
        if record['boot_id'] != _controller.boot_id_provider():
            raise RuntimeError('供电域记录来自其他启动会话，未重放硬件操作。')
    if record and record.get('root_instance'):
        if str(record.get('root_instance')).upper() != root.upper():
            raise RuntimeError('当前 GPP9 与恢复记录不一致，未执行上电恢复。')
        if record.get('pending'):
            for item in record.get('devices', []):
                if not _controller._valid_record_device(item):
                    raise RuntimeError('恢复记录的硬件身份不匹配，未执行上电恢复。')
    return {'root_instance': root, 'has_pending': bool(record and record.get('pending')),
            'op_id': record.get('op_id') if record and record.get('pending') else None,
            'identity': identity}


def require_stopped_for_power(target):
    # Recovery can tolerate an absent endpoint behind a stopped parent.
    identity = target['identity']
    root = _root(identity)
    state = _controller._status(root)
    stopped = gpu_runtime._disabled(state)
    if not (stopped or gpu_runtime._healthy(state)):
        raise RuntimeError('根端口状态未确认，禁止复位。')
    tree = _controller.functions_provider(identity)
    if tree.get('known') is not True:
        raise RuntimeError('无法确认 GPP9 子设备状态。')
    seen = set()
    for row in tree.get('functions', []):
        instance = str(row.get('instance_id', ''))
        if not instance.upper().startswith('PCI\\'):
            continue
        kind = gpu_runtime.pci_identity(instance)
        if kind not in (GPU, AUDIO) or kind in seen or not gpu_runtime._disabled(row):
            raise RuntimeError('GPP9 下存在运行中或未确认的设备，禁止复位。')
        seen.add(kind)
    if not stopped and GPU not in seen and not target['has_pending']:
        raise RuntimeError('缺少可信的停用或关电记录。')



def snapshot():
    return _controller.snapshot()


def prepare(report, *, allow_unpowered_root=False, op_id=None):
    return _controller.prepare(report, allow_unpowered_root=allow_unpowered_root, op_id=op_id)


def restore():
    return _controller.restore()


def validate_gpio_only(report):
    return _controller.validate_gpio_only(report)

"""Small, explicit Blade 16 (1532:02C6) hardware controls.

Packets follow OpenSynapse 1.5.3's blade-710 manifest and protocol readers.
No background polling, BIOS variables, kernel driver, or automatic writes.
"""
import copy
import json
import os
from pathlib import Path
import threading
import time
from datetime import datetime, timezone


class BladeError(RuntimeError):
    pass


PERFORMANCE_MODES = {0: '平衡', 2: '性能', 3: '电池省电', 4: '自定义', 5: '静音', 6: '电池平衡'}
# HyperBoost is selectable only with the cooling pad used by OpenSynapse's gate.
# Restoring an existing original mode retains its exact value.
READABLE_PERFORMANCE_MODES = {**PERFORMANCE_MODES, 7: 'HyperBoost（当前原厂模式）'}
CHARGE_CODES = {50: 0xB2, 55: 0xB7, 60: 0xBC, 65: 0xC1,
                70: 0xC6, 75: 0xCB, 80: 0xD0, 100: 0x50}
LOGO_MODES = ('off', 'static', 'breathing')
LOGO_MODE_LABELS = {'off': '关闭', 'static': '常亮', 'breathing': '呼吸'}
_LOGO_VARSTORE = 0x01
_LOGO_LED_ID = 0x04
_LOGO_EFFECT_CODES = {'static': 0x00, 'breathing': 0x02}
FEATURES = ('performance', 'levels', 'fans', 'charge_limit', 'keyboard_brightness', 'keyboard_effect', 'logo_lighting', 'logo_brightness')
# These controls use the onboard HID controller and do not enable/power the GPU.
ECO_SAFE_FEATURES = FEATURES
LABELS = dict(zip(FEATURES, ('原厂性能模式', 'CPU/GPU 档位', '风扇', '充电上限', '键盘亮度', '键盘灯效', '后盖 Logo 灯光', '后盖 Logo 亮度')))


def _integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise BladeError(f'{label}必须是 {minimum}～{maximum} 的整数。')
    return value


def _rpm(value):
    _integer(value, 0, 5100, '风扇目标')
    if value % 100:
        raise BladeError('固定转速的步长必须是 100 RPM。')
    return value


class Controller:
    MODE_SWITCH_MANUAL_FAN_DELAY = 0.25

    def __init__(self, transport=None, backup_dir=None):
        self._transport = transport
        self._custom_transport = transport is not None
        self._lighting = None
        self._fan_owner = None
        self._lock = threading.RLock()
        self.backup_dir = Path(backup_dir or Path(__file__).parent / 'blade_backups')

    def _channel(self):
        if self._transport is None:
            import razer_hid
            self._transport = razer_hid
        return self._transport

    def _device_info(self):
        getter = getattr(self._channel(), 'active_device', None)
        if callable(getter):
            try:
                info = getter()
                if isinstance(info, dict) and info.get('device_id'):
                    return info
            except Exception:
                pass
        return {
            'device_id': '1532:02C6',
            'display_label': 'Razer Blade 16 · 1532:02C6',
            'model_id': 'blade16_2025',
            'verified': True,
        }

    def close(self):
        """Release an existing HID handle; settings stay in firmware unchanged."""
        with self._lock:
            try:
                if self._lighting is not None:
                    self._lighting.close()
            finally:
                close = getattr(self._transport, 'close', None)
                if callable(close):
                    close()

    def release_channel(self):
        """Leaving the page must not discard a selected native effect."""
        with self._lock:
            if self._lighting is not None and self._lighting.active:
                return
            close = getattr(self._transport, 'close', None)
            if callable(close):
                close()

    def _lighting_controller(self):
        if self._lighting is None:
            import keyboard_lighting
            self._lighting = keyboard_lighting.Controller(self._query)
        return self._lighting

    def _query(self, cls, command, args, size=None, transaction=0x1F,
               wait=2, remaining=False):
        response = self._channel().query(
            cls, command, bytes(args), data_size=size,
            transaction_id=transaction, wait_ms=wait,
            allow_remaining_mismatch=remaining)
        if len(response) != 91 or response[6] < (size if size is not None else len(args)):
            raise BladeError('设备回复长度不正确。')
        return response[9:89]

    def _thermal(self):
        states = []
        for zone in (1, 2):
            args = self._query(0x0D, 0x82, (0, zone, 0, 0), 4)
            if args[1] != zone:
                raise BladeError('设备返回了不匹配的风扇分区。')
            states.append({'mode': args[2], 'fan_mode': args[3]})
        if states[0] != states[1]:
            raise BladeError('CPU/GPU 两个分区的模式不一致，保留当前值。')
        state = states[0]
        if state['mode'] not in READABLE_PERFORMANCE_MODES or state['fan_mode'] not in (0, 1):
            raise BladeError(f'设备返回未支持的模式 {state["mode"]}/{state["fan_mode"]}，保留当前值。')
        return state

    def _target(self, zone):
        args = self._query(0x0D, 0x81, (0, zone, 0), 3)
        if args[1] != zone:
            raise BladeError('设备返回了不匹配的风扇目标分区。')
        rpm = args[2] * 100
        # Preserve the complete firmware byte, including dormant automatic-mode
        # targets; active user requests are separately restricted to 0..5100.
        return rpm

    def _fan_manager(self):
        if self._fan_owner is None:
            import fan_control_owner
            self._fan_owner = fan_control_owner.Controller()
        return self._fan_owner

    def set_fan_control_owner(self, acquire):
        if type(acquire) is not bool:
            raise BladeError('风扇接管开关必须是布尔值。')
        with self._lock:
            owner = self._fan_manager()
            return owner.acquire() if acquire else owner.release()

    def _fan_information(self):
        data = self._query(13, 0x83, (0,), 12, remaining=True)
        if data[0] != 0 or not 0 <= data[6] <= data[8] <= data[10] <= 100:
            raise BladeError('固件风扇限值无法解释。')
        return {'min_rpm': data[6] * 100, 'default_rpm': data[8] * 100,
                'max_rpm': data[10] * 100}

    def _fans(self, thermal=None):
        thermal = thermal or self._thermal()
        state = {'mode': thermal['fan_mode']}
        if state['mode'] == 1:
            state.update(cpu_rpm=self._target(1), gpu_rpm=self._target(2))
        return state

    def _tachometer(self, zone):
        args = self._query(0x0D, 0x88, (1, zone), 3)
        if args[0] != 1 or args[1] != zone:
            raise BladeError('设备返回了不匹配的实时风扇分区。')
        return args[2] * 100

    def _read(self, feature):
        if feature == 'performance':
            return {'mode': self._thermal()['mode']}
        if feature == 'levels':
            values = []
            for cluster in (1, 2):
                args = self._query(0x0D, 0x87, (0, cluster, 0), 3)
                if args[0] != 0 or args[1] != cluster or args[2] not in (0, 1, 2):
                    raise BladeError('CPU/GPU 档位不在本机支持的低、中、高范围。')
                values.append(args[2])
            return {'cpu': values[0], 'gpu': values[1]}
        if feature == 'fans':
            return self._fans()
        if feature == 'charge_limit':
            raw = self._query(7, 0x92, (0,), 1, remaining=True)[0]
            values = {value: key for key, value in CHARGE_CODES.items()}
            if raw not in values:
                raise BladeError(f'设备返回未支持的充电上限编码 0x{raw:02X}，保留当前值。')
            return {'percent': values[raw]}
        if feature == 'keyboard_brightness':
            args = self._query(0x0E, 0x84, (1, 0), 2, transaction=0xFF, wait=1)
            return {'raw': args[1]}
        if feature == 'logo_lighting':
            args = self._query(0x03, 0x80, (_LOGO_VARSTORE, _LOGO_LED_ID, 0), 3)
            if args[0] != _LOGO_VARSTORE or args[1] != _LOGO_LED_ID or args[2] not in (0, 1):
                raise BladeError('设备返回了无效的后盖 Logo 状态。')
            if args[2] == 0:
                return {'mode': 'off'}
            eff = self._query(0x03, 0x82, (_LOGO_VARSTORE, _LOGO_LED_ID, 0), 3)
            if eff[0] != _LOGO_VARSTORE or eff[1] != _LOGO_LED_ID:
                raise BladeError('设备返回了无效的后盖 Logo 灯效。')
            mode = next((name for name, code in _LOGO_EFFECT_CODES.items() if code == eff[2]), None)
            if mode is None:
                raise BladeError(f'设备返回未支持的后盖 Logo 灯效编码 0x{eff[2]:02X}。')
            return {'mode': mode}
        if feature == 'logo_brightness':
            args = self._query(0x0F, 0x84, (_LOGO_VARSTORE, _LOGO_LED_ID, 0), 3)
            if args[0] != _LOGO_VARSTORE or args[1] != _LOGO_LED_ID:
                raise BladeError('设备返回了无效的后盖 Logo 亮度。')
            return {'raw': args[2]}
        raise BladeError('不支持的硬件功能。')

    def _write(self, feature, value, thermal=None, before=None, preserved_fans=None):
        if feature in ('performance', 'fans'):
            thermal = thermal or self._thermal()
            mode = value['mode'] if feature == 'performance' else thermal['mode']
            fan = value['mode'] if feature == 'fans' else thermal['fan_mode']
            if feature == 'fans' and fan == 1:
                # Product 710 uses profile 1, mode before targets. Its native
                # wrapper waits 200 ms only on entry to manual/Smart mode.
                if thermal['fan_mode'] != 1:
                    for zone in (1, 2):
                        self._query(0x0D, 2, (1, zone, mode, 1), 4)
                    time.sleep(0.2)
                for zone, key in ((1, 'cpu_rpm'), (2, 'gpu_rpm')):
                    if before is None or before.get('mode') != 1 or before.get(key) != value[key]:
                        self._query(0x0D, 1, (1, zone, value[key] // 100), 3)
                return
            for zone in (1, 2):
                self._query(0x0D, 2, (1, zone, mode, fan), 4)
            if feature == 'performance' and fan == 1 and preserved_fans and mode != thermal['mode']:
                # EC 0x09244/0x09254 clears manual-fan state on mode switch and
                # ~20 MCU ticks later EC 0x08F70 resets manual targets to 0x80557
                # (firmware default RPM). Wait past that window and restore targets.
                if self.MODE_SWITCH_MANUAL_FAN_DELAY > 0:
                    time.sleep(self.MODE_SWITCH_MANUAL_FAN_DELAY)
                for zone, key in ((1, 'cpu_rpm'), (2, 'gpu_rpm')):
                    self._query(0x0D, 1, (1, zone, preserved_fans[key] // 100), 3)
        elif feature == 'levels':
            if self._thermal()['mode'] != 4:
                raise BladeError('请先将原厂性能模式切换到“自定义”，再调整 CPU/GPU 档位。')
            for cluster, key in ((1, 'cpu'), (2, 'gpu')):
                self._query(0x0D, 7, (0, cluster, value[key]), 3)
        elif feature == 'charge_limit':
            self._query(7, 0x12, (CHARGE_CODES[value['percent']],), 1)
        elif feature == 'keyboard_brightness':
            self._query(0x0E, 4, (1, value['raw']), 2, transaction=0xFF, wait=1)
        elif feature == 'logo_lighting':
            if value['mode'] == 'off':
                self._query(0x03, 0x00, (_LOGO_VARSTORE, _LOGO_LED_ID, 0), 3)
            else:
                self._query(0x03, 0x00, (_LOGO_VARSTORE, _LOGO_LED_ID, 1), 3)
                self._query(0x03, 0x02, (_LOGO_VARSTORE, _LOGO_LED_ID, _LOGO_EFFECT_CODES[value['mode']]), 3)
        elif feature == 'logo_brightness':
            self._query(0x0F, 0x04, (_LOGO_VARSTORE, _LOGO_LED_ID, value['raw']), 3)
            self._query(0x0F, 0x04, (0x00, _LOGO_LED_ID, value['raw']), 3)

    @property
    def _backup_path(self):
        return self.backup_dir / 'state.json'

    def _load(self):
        device_id = self._device_info()['device_id']
        if not self._backup_path.exists():
            return {'version': 1, 'device': device_id, 'entries': {}}
        try:
            state = json.loads(self._backup_path.read_text(encoding='utf-8'))
            if state['version'] != 1 or state['device'] != device_id:
                raise ValueError('identity')
            if not isinstance(state['entries'], dict) or set(state['entries']) - set(FEATURES):
                raise ValueError('entries')
            for feature, entry in state['entries'].items():
                if (not isinstance(entry, dict) or set(entry) - {'original', 'applied', 'requested', 'status', 'error'} or
                        entry.get('status') not in ('applied', 'pending', 'restoring', 'recovery_needed', 'preparing_restore')):
                    raise ValueError('entry')
                self._validate_value(feature, entry.get('original'))
                if entry.get('applied') is not None:
                    self._validate_value(feature, entry['applied'])
                elif entry['status'] != 'recovery_needed':
                    raise ValueError('applied')
                if 'requested' in entry:
                    self._validate_value(feature, entry['requested'])
                if entry['status'] in ('pending', 'preparing_restore') and 'requested' not in entry:
                    raise ValueError('requested')
            return state
        except (OSError, ValueError, KeyError, TypeError, BladeError) as exc:
            raise BladeError('原厂控制备份无法读取，已停止写入；请保留 blade_backups 目录。') from exc

    def _save(self, state):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        state['updated_utc'] = datetime.now(timezone.utc).isoformat()
        path = self._backup_path.with_suffix('.tmp')
        with path.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        path.replace(self._backup_path)

    def _archive(self, state, *, reason='external_change'):
        """Keep the old restore baseline when an explicit adjustment takes over."""
        if reason not in ('external_change', 'performance_retry'):
            raise BladeError('无效的硬件记录归档原因。')
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
        path = self.backup_dir / f'before_{reason}_{stamp}.json'
        with path.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        return path

    @staticmethod
    def _unfinished(entry):
        return bool(entry is not None and (entry.get('status') != 'applied' or entry.get('applied') is None))

    def _reconcile_performance_entry(self, state, before, thermal):
        """An explicit retry adopts verified state while retaining recovery history."""
        entry = state['entries'].get('performance')
        if not self._unfinished(entry):
            return None
        if before != {'mode': thermal['mode']} or self._thermal() != thermal:
            raise BladeError('设备性能/风扇状态仍在变化，请刷新后重新选择模式。')
        if self._load() != state:
            raise BladeError('硬件恢复记录已变化，请刷新后重新选择模式。')
        archive = self._archive(state, reason='performance_retry')
        if self._load() != state:
            raise BladeError('归档期间硬件恢复记录已变化，请刷新后重试。')
        known = [entry.get(key) for key in ('original', 'applied', 'requested')]
        # A completed/rolled-back old request still owns its first baseline.
        # An unrelated externally chosen mode starts a new explicit baseline.
        original = entry['original'] if before in known else before
        state['entries']['performance'] = {
            'original': copy.deepcopy(original), 'applied': copy.deepcopy(before), 'status': 'applied'}
        self._save(state)
        return {'reconciled_previous_failure': True, 'archive_path': str(archive)}

    def reconcile_performance(self):
        """Repair the failed journal from two live reads, without changing a mode."""
        with self._lock:
            state = self._load()
            if not self._unfinished(state['entries'].get('performance')):
                return {'reconciled_previous_failure': False}
            thermal = self._thermal()
            before = {'mode': thermal['mode']}
            result = self._reconcile_performance_entry(state, before, thermal)
            return {**self._public('performance', before), **result, 'changed': False}

    def _hyperboost_available(self):
        probe = getattr(self._channel(), 'cooling_pad_connected', None)
        return bool(probe()) if callable(probe) else False

    def _validate_value(self, feature, value):
        if not isinstance(value, dict):
            raise BladeError('备份格式不正确。')
        if feature == 'performance':
            if set(value) != {'mode'} or type(value['mode']) is not int or value['mode'] not in READABLE_PERFORMANCE_MODES:
                raise BladeError('不支持的原厂性能模式。')
        elif feature == 'levels':
            if set(value) != {'cpu', 'gpu'}:
                raise BladeError('CPU/GPU 档位格式不正确。')
            _integer(value['cpu'], 0, 2, 'CPU 档位')
            _integer(value['gpu'], 0, 2, 'GPU 档位')
        elif feature == 'fans':
            if type(value.get('mode')) is int and value['mode'] == 0 and set(value) == {'mode'}:
                return
            if type(value.get('mode')) is not int or value['mode'] != 1 or set(value) != {'mode', 'cpu_rpm', 'gpu_rpm'}:
                raise BladeError('风扇模式格式不正确。')
            for key in ('cpu_rpm', 'gpu_rpm'):
                rpm = _integer(value[key], 0, 25500, '已保存的风扇目标')
                if rpm % 100:
                    raise BladeError('已保存的风扇目标步长不正确。')
        elif feature == 'charge_limit':
            if set(value) != {'percent'} or type(value['percent']) is not int or value['percent'] not in CHARGE_CODES:
                raise BladeError('充电上限仅支持 50、55、60、65、70、75、80、100%。')
        elif feature == 'keyboard_brightness':
            if set(value) != {'raw'}:
                raise BladeError('键盘亮度格式不正确。')
            _integer(value['raw'], 0, 255, '键盘亮度')
        elif feature == 'keyboard_effect':
            raise BladeError('灯效为当前会话控制，不使用不可读取的原灯效作为备份。')
        elif feature == 'logo_lighting':
            if set(value) != {'mode'} or value['mode'] not in LOGO_MODES:
                raise BladeError('后盖 Logo 灯光仅支持关闭、常亮或呼吸。')
        elif feature == 'logo_brightness':
            if set(value) != {'raw'}:
                raise BladeError('后盖 Logo 亮度格式不正确。')
            _integer(value['raw'], 0, 255, '后盖 Logo 亮度')

    def _verify(self, feature, target, thermal=None, preserved_fans=None):
        if feature in ('fans', 'performance'):
            # A successful immediate echo can precede an external overwrite.
            time.sleep(.05)
        if feature == 'fans':
            current = self._thermal()
            actual = self._fans(current)
            if actual != target:
                raise BladeError('风扇模式或目标已被改回，未保持手动设置；请先接管原厂控制，再重试。')
            if thermal is not None and current['mode'] != thermal['mode']:
                raise BladeError('性能模式被覆盖；请先接管原厂控制，再重试。')
            return actual
        actual = self._read(feature)
        if actual != target:
            raise BladeError('写入后的读回值不一致。')
        if thermal is not None:
            current = self._thermal()
            key = 'fan_mode' if feature == 'performance' else 'mode'
            if current[key] != thermal[key]:
                raise BladeError('关联的性能/风扇模式意外改变。')
            if feature == 'performance' and preserved_fans is not None:
                fans_now = self._fans(current)
                if fans_now != preserved_fans:
                    # Handle late MCU 20-tick write by re-applying targets once.
                    for zone, rpm_key in ((1, 'cpu_rpm'), (2, 'gpu_rpm')):
                        self._query(0x0D, 1, (1, zone, preserved_fans[rpm_key] // 100), 3)
                    time.sleep(.05)
                    fans_now = self._fans(self._thermal())
                    if fans_now != preserved_fans:
                        raise BladeError('切换性能模式后手动风扇转速被固件重置，未能保持原转速。')
        return actual

    def _apply(self, feature, target):
        with self._lock:
            self._validate_value(feature, target)
            if feature == 'levels' and self._thermal()['mode'] != 4:
                raise BladeError('请先将原厂性能模式切换到“自定义”，再调整 CPU/GPU 档位。')
            thermal = self._thermal() if feature in ('performance', 'fans') else None
            before = self._fans(thermal) if feature == 'fans' else self._read(feature)
            preserved_fans = (self._fans(thermal)
                              if feature == 'performance' and thermal and thermal['fan_mode'] == 1
                              else None)
            state = self._load()
            entries = state['entries']
            previous = copy.deepcopy(entries.get(feature))
            rebased = False
            reconciled = None
            if feature == 'performance' and self._unfinished(previous):
                reconciled = self._reconcile_performance_entry(state, before, thermal)
                previous = copy.deepcopy(entries[feature])
            if previous is not None:
                expected = previous.get('applied')
                self._validate_value(feature, previous.get('original'))
                if expected is None or previous.get('status') != 'applied':
                    raise BladeError(f'{LABELS[feature]}上次操作未完成；请先检查并恢复。')
                if before != expected:
                    # Firmware, hotkeys and other apps legitimately change these
                    # controls. A new explicit user adjustment starts from what
                    # the hardware now reports; automatic restore never does this.
                    self._archive(state)
                    entries.pop(feature)
                    previous, rebased = None, True
            if target == before:
                if rebased:
                    self._save(state)
                return {**self._public(feature, before), **(dict(reconciled, changed=False) if reconciled else {})}
            original = previous['original'] if previous else before
            entries[feature] = {'original': original, 'applied': before,
                                'requested': target, 'status': 'pending'}
            self._save(state)  # Must be durable before sending any SET.
            try:
                self._write(feature, target, thermal, before, preserved_fans=preserved_fans)
                actual = self._verify(feature, target, thermal, preserved_fans=preserved_fans)
                entries[feature] = {'original': original, 'applied': actual, 'status': 'applied'}
                self._save(state)
                return {**self._public(feature, actual), **(dict(reconciled, changed=True) if reconciled else {})}
            except Exception as exc:
                rollback_error = None
                try:
                    self._write(feature, before, thermal, preserved_fans=preserved_fans)
                    self._verify(feature, before, thermal, preserved_fans=preserved_fans)
                except Exception as rollback:
                    rollback_error = str(rollback)
                if rollback_error is None:
                    if previous is None:
                        entries.pop(feature, None)
                    else:
                        entries[feature] = previous
                else:
                    entries[feature]['status'] = 'recovery_needed'
                    entries[feature]['error'] = rollback_error
                    try:
                        entries[feature]['applied'] = self._read(feature)
                    except Exception:
                        entries[feature]['applied'] = None
                try:
                    self._save(state)
                except OSError as log_error:
                    raise BladeError(f'{LABELS[feature]}操作失败，备份更新也失败：{log_error}。请保留备份目录。') from exc
                detail = '已恢复操作前的值。' if rollback_error is None else f'自动恢复未完成：{rollback_error}'
                raise BladeError(f'{LABELS[feature]}操作失败：{exc} {detail}') from exc

    @staticmethod
    def _public(feature, value):
        result = {'available': True, **value}
        if feature == 'keyboard_brightness':
            result['percent'] = (value['raw'] * 100 + 127) // 255
        if feature == 'logo_lighting':
            result['label'] = LOGO_MODE_LABELS[value['mode']]
            result['supported_modes'] = list(LOGO_MODES)
            result['mode_labels'] = dict(LOGO_MODE_LABELS)
        if feature == 'logo_brightness':
            result['percent'] = (value['raw'] * 100 + 127) // 255
        if feature == 'fans':
            result.setdefault('cpu_rpm', None)
            result.setdefault('gpu_rpm', None)
            result.update(min_rpm=0, max_rpm=5100, step_rpm=100,
                verification='target_readback_only', physical_fixed_speed_confirmed=False,
                zero_mode='firmware_target',
                zero_note='0 是请求值；手动最低由固件决定，静音自动可按温度停转。')
        return result

    def snapshot(self, features=None):
        with self._lock:
            if features is not None and (not isinstance(features, (list, tuple, set)) or
                                        any(item not in FEATURES for item in features)):
                raise BladeError('读取范围包含不支持的功能。')
            info = self._device_info()
            result = {'available': False, 'device': info['display_label'],
                      'device_id': info['device_id'], 'model_id': info.get('model_id'),
                      'model_verified': bool(info.get('verified', True)),
                      'features': {}, 'can_restore': False,
                      'eco_safe_features': list(ECO_SAFE_FEATURES)}
            thermal = None
            for feature in FEATURES:
                if features is not None and feature not in features:
                    continue
                try:
                    if feature == 'keyboard_effect':
                        result['features'][feature] = self._lighting_controller().snapshot()
                        result['available'] |= result['features'][feature]['available']
                        continue
                    value = self._read(feature)
                    public = self._public(feature, value)
                    if feature == 'performance':
                        thermal = value['mode']
                        hyperboost = self._hyperboost_available()
                        # Expose Synapse AC/DC protocol modes: 3 (Battery Saver / LowPower)
                        # and 6 (Battery Balanced / Normal DC via isBalancedDCSupported).
                        public['supported_modes'] = [0, 2, 3, 4, 5, 6] + ([7] if hyperboost else [])
                        public['protocol_modes'] = list(READABLE_PERFORMANCE_MODES)
                        public['verification'] = 'controller readback; power/thermal effect not measured'
                        public['hyperboost_available'] = hyperboost
                        public['hyperboost_reason'] = ('' if hyperboost else
                            'HyperBoost 需要连接雷蛇笔记本散热底座（1532:0F43）。')
                    if feature == 'levels':
                        if thermal is None:
                            thermal = self._thermal()['mode']
                        public['writable'] = thermal == 4
                        if not public['writable']:
                            public['reason'] = '请先将原厂性能模式切换到“自定义”。'
                    if feature == 'fans':
                        public['control_owner'] = self._fan_manager().snapshot()
                        try:
                            public['firmware_limits'] = self._fan_information()
                        except Exception as exc:
                            public['limits_error'] = str(exc)
                        for zone, key in ((1, 'cpu_current_rpm'), (2, 'gpu_current_rpm')):
                            try:
                                public[key] = self._tachometer(zone)
                            except Exception:
                                public[key] = None
                    result['features'][feature] = public
                    result['available'] = True
                except Exception as exc:
                    result['features'][feature] = {'available': False, 'error': str(exc)}
            try:
                entries = self._load()['entries']
                result['restore_features'] = list(entries)
                result['can_restore'] = bool(result['restore_features'])
                result['unfinished_features'] = [key for key, entry in entries.items() if self._unfinished(entry)]
                if 'performance' in result['features']:
                    result['features']['performance']['needs_reconcile'] = self._unfinished(entries.get('performance'))
            except BladeError as exc:
                result['error'] = str(exc)
            if not result['available']:
                result.setdefault('error', '未找到可读取的原厂控制通道；请确认设备连接并重试。')
            if self._lighting is not None and self._lighting.active:
                result['can_restore'] = True
                result.setdefault('restore_features', []).append('keyboard_effect')
            return result

    def snapshot_features(self, features):
        return self.snapshot(features=features)

    def set_keyboard_effect(self, mode, color=None, color2=None, direction=None):
        with self._lock:
            return self._lighting_controller().set_effect(mode, color, color2, direction)

    def _sync_cooling_pad(self, active, pad_controller=None):
        if pad_controller is None and self._custom_transport:
            return None
        if active and not self._hyperboost_available():
            return None
        owned = pad_controller is None
        if owned:
            if not active and not self._hyperboost_available():
                return None
            import cooling_pad
            pad_controller = cooling_pad.Controller()
        try:
            return pad_controller.sync_hyperboost(active)
        except Exception as exc:
            return {'linked': False, 'error': str(exc),
                    'summary': '底座联动未完成：' + str(exc).splitlines()[0][:120]}
        finally:
            if owned and not getattr(pad_controller, 'auto_active', False):
                try:
                    pad_controller.close()
                except Exception:
                    pass

    def set_performance(self, mode, *, auto_fan_on_hyperboost=True,
                        link_cooling_pad=True, pad_controller=None):
        if type(mode) is not int or mode not in READABLE_PERFORMANCE_MODES:
            raise BladeError('不支持主动启用此性能模式；原厂现有模式只读并保留准确恢复值。')
        if mode == 7 and not self._hyperboost_available():
            raise BladeError('HyperBoost 需要连接雷蛇笔记本散热底座（1532:0F43）；当前没有检测到。')
        with self._lock:
            before_thermal = self._thermal()
            auto_fan_switched = False
            if mode == 7 and auto_fan_on_hyperboost and before_thermal['fan_mode'] != 0:
                # Match Synapse HyperBoost entry: unlock EC's 5400 RPM auto ceiling
                # (0x80370 = 0x36) while backing up the user's prior manual fan.
                self.set_fans(0)
                auto_fan_switched = True
            result = self._apply('performance', {'mode': mode})
            if auto_fan_switched:
                result['auto_fan_switched'] = True
            if link_cooling_pad and (mode == 7 or before_thermal['mode'] == 7):
                pad_sync = self._sync_cooling_pad(mode == 7, pad_controller=pad_controller)
                if pad_sync:
                    result['cooling_pad_sync'] = pad_sync
            return result

    def set_levels(self, cpu, gpu):
        return self._apply('levels', {'cpu': cpu, 'gpu': gpu})

    def set_fans(self, mode, cpu_rpm=None, gpu_rpm=None):
        _integer(mode, 0, 1, '风扇模式')
        if mode == 0:
            if cpu_rpm is not None or gpu_rpm is not None:
                raise BladeError('自动风扇模式不接受固定转速。')
            return self._apply('fans', {'mode': 0})
        return self._apply('fans', {'mode': 1, 'cpu_rpm': _rpm(cpu_rpm), 'gpu_rpm': _rpm(gpu_rpm)})

    def set_charge_limit(self, percent):
        return self._apply('charge_limit', {'percent': percent})

    def set_quiet(self):
        """Use the firmware's Quiet profile: performance 5 + automatic fans.

        A manual target of 0 is only a request.  The verified 0 RPM path is the
        Quiet performance mode with fan mode automatic; both settings are
        backed up independently so the normal restore path can undo them.
        """
        with self._lock:
            thermal = self._thermal()
            if (thermal['mode'] == 5 and thermal['fan_mode'] == 0
                    and not self._unfinished(self._load()['entries'].get('performance'))):
                return {'performance': self._public('performance', {'mode': 5}),
                        'fans': self._public('fans', {'mode': 0})}
            performance = self.set_performance(5)
            fans = self.set_fans(0)
            return {'performance': performance, 'fans': fans}

    def charge_snapshot(self):
        """Query only charging; do not touch performance or GPU controls."""
        with self._lock:
            return self._public('charge_limit', self._read('charge_limit'))

    def set_keyboard_brightness(self, percent):
        _integer(percent, 0, 100, '键盘亮度百分比')
        return self._apply('keyboard_brightness', {'raw': (percent * 255 + 50) // 100})

    def set_logo_lighting(self, mode):
        if not isinstance(mode, str) or mode not in LOGO_MODES:
            raise BladeError('后盖 Logo 灯光仅支持关闭、常亮或呼吸。')
        return self._apply('logo_lighting', {'mode': mode})

    def set_logo_brightness(self, percent):
        _integer(percent, 0, 100, '后盖 Logo 亮度百分比')
        return self._apply('logo_brightness', {'raw': (percent * 255 + 50) // 100})

    def restore(self, only=None):
        with self._lock:
            if only is not None and (not isinstance(only, (list, tuple, set)) or
                                     any(item not in FEATURES for item in only)):
                raise BladeError('恢复范围包含不支持的功能。')
            state = self._load()
            result = {'restored': [], 'errors': {}}
            temporary_custom = False
            selected = set(FEATURES if only is None else only)
            if 'keyboard_effect' in selected and self._lighting is not None:
                try:
                    if self._lighting.release().get('released'):
                        result['restored'].append('keyboard_effect')
                except Exception as exc:
                    result['errors']['keyboard_effect'] = str(exc)
            for feature in selected:
                entry = state['entries'].get(feature)
                if entry and entry['status'] == 'pending':
                    try:
                        current = self._read(feature)
                        if current == entry['requested']:
                            # A process exit after SET but before its success log.
                            entry.update(applied=current, status='applied')
                            entry.pop('requested', None)
                            self._save(state)
                    except Exception as exc:
                        result['errors'][feature] = str(exc)
            skip_pair = False
            skip_levels = False
            if {'levels', 'performance'} <= selected and {'levels', 'performance'} <= state['entries'].keys():
                levels = state['entries']['levels']
                perf = state['entries']['performance']
                try:
                    current_levels = self._read('levels')
                    thermal = self._thermal()
                    current_perf = {'mode': thermal['mode']}
                    temp_fans = self._fans(thermal) if thermal['fan_mode'] == 1 else None
                    if current_levels == levels['original']:
                        pass
                    elif levels.get('applied') is None or current_levels != levels['applied']:
                        skip_pair = True
                    elif perf.get('status') == 'preparing_restore' and current_perf == perf.get('requested'):
                        perf.update(applied=current_perf, status='applied')
                        perf.pop('requested', None)
                        self._save(state)
                        temporary_custom = True
                    elif thermal['mode'] == 4:
                        if perf.get('status') == 'applied' and perf.get('applied') == current_perf:
                            temporary_custom = True
                        else:
                            skip_pair = True
                    elif perf.get('status') == 'applied' and perf.get('applied') == current_perf:
                        perf.update(status='preparing_restore', requested={'mode': 4})
                        self._save(state)
                        try:
                            self._write('performance', {'mode': 4}, thermal, preserved_fans=temp_fans)
                            self._verify('performance', {'mode': 4}, thermal, preserved_fans=temp_fans)
                        except Exception as switch_error:
                            try:
                                self._write('performance', current_perf, thermal, preserved_fans=temp_fans)
                                self._verify('performance', current_perf, thermal, preserved_fans=temp_fans)
                            except Exception as rollback_error:
                                raise BladeError(
                                    f'切换失败 {switch_error}，回滚未确认 {rollback_error}'
                                ) from rollback_error
                            perf.update(applied=current_perf, status='applied')
                            perf.pop('requested', None)
                            self._save(state)
                            raise
                        else:
                            perf.update(applied={'mode': 4}, status='applied')
                            perf.pop('requested', None)
                            self._save(state)
                            temporary_custom = True
                    else:
                        skip_pair = True
                except Exception as exc:
                    skip_levels = True
                    result['errors'].setdefault('levels', f'未能准备自定义模式：{exc}')
            if skip_pair:
                for feature in ('levels', 'performance'):
                    if feature in state['entries']:
                        result['errors'].setdefault(
                            feature, '当前档位或性能模式已被外部修改，未覆盖；请刷新后单独恢复。')
            for feature in ('levels', 'fans', 'performance', 'charge_limit', 'keyboard_brightness', 'logo_lighting', 'logo_brightness'):
                if only is not None and feature not in only:
                    continue
                if (skip_pair and feature in ('levels', 'performance')) or (skip_levels and feature == 'levels'):
                    continue
                entry = state['entries'].get(feature)
                if entry is None:
                    continue
                try:
                    self._validate_value(feature, entry.get('original'))
                    expected = entry.get('applied')
                    current = self._read(feature)
                    if current == entry['original']:
                        if feature == 'performance' and 'levels' in result['errors']:
                            raise BladeError('CPU/GPU 档位尚未恢复，已保留相关模式备份。')
                        state['entries'].pop(feature)
                        self._save(state)
                        result['errors'].pop(feature, None)
                        result['restored'].append(feature)
                        continue
                    if expected is None or current != expected:
                        raise BladeError('当前值已被其他程序改变，未覆盖。')
                    # Record intent before SET so an interrupted restore remains visible.
                    entry['status'] = 'restoring'
                    self._save(state)
                    thermal = self._thermal() if feature in ('performance', 'fans') else None
                    restore_fans = (self._fans(thermal)
                                    if feature == 'performance' and thermal and thermal['fan_mode'] == 1
                                    else None)
                    try:
                        self._write(feature, entry['original'], thermal, preserved_fans=restore_fans)
                        self._verify(feature, entry['original'], thermal, preserved_fans=restore_fans)
                    except Exception as exc:
                        try:
                            self._write(feature, current, thermal, preserved_fans=restore_fans)
                            self._verify(feature, current, thermal, preserved_fans=restore_fans)
                            entry['status'] = 'applied'
                            detail = '已恢复到本次恢复操作之前的状态。'
                        except Exception as rollback:
                            entry['status'] = 'recovery_needed'
                            detail = f'自动回退未完成：{rollback}'
                            try:
                                entry['applied'] = self._read(feature)
                            except Exception:
                                entry['applied'] = None
                        self._save(state)
                        raise BladeError(f'{exc} {detail}') from exc
                    if feature == 'performance' and temporary_custom and 'levels' in result['errors']:
                        # Keep ownership so a subsequent restore can retry the dormant
                        # levels without overwriting an externally selected mode.
                        entry.update(applied=entry['original'], status='applied')
                    else:
                        state['entries'].pop(feature)
                    self._save(state)
                    result['errors'].pop(feature, None)
                    result['restored'].append(feature)
                except Exception as exc:
                    result['errors'][feature] = str(exc)
            return result


_controller = Controller()


def snapshot():
    return _controller.snapshot()


def close():
    _controller.close()


def release_channel():
    _controller.release_channel()


def snapshot_features(features):
    return _controller.snapshot_features(features)


def set_keyboard_effect(mode, color=None, color2=None, direction=None):
    return _controller.set_keyboard_effect(mode, color, color2, direction)


def set_performance(mode, **kwargs):
    return _controller.set_performance(mode, **kwargs)


def reconcile_performance():
    return _controller.reconcile_performance()


def set_levels(cpu, gpu):
    return _controller.set_levels(cpu, gpu)


def set_fans(mode, cpu_rpm=None, gpu_rpm=None):
    return _controller.set_fans(mode, cpu_rpm, gpu_rpm)


def set_fan_control_owner(acquire):
    return _controller.set_fan_control_owner(acquire)


def set_quiet():
    return _controller.set_quiet()


def set_charge_limit(percent):
    return _controller.set_charge_limit(percent)


def charge_snapshot():
    return _controller.charge_snapshot()


def set_keyboard_brightness(percent):
    return _controller.set_keyboard_brightness(percent)


def set_logo_lighting(mode):
    return _controller.set_logo_lighting(mode)


def set_logo_brightness(percent):
    return _controller.set_logo_brightness(percent)


def restore(only=None):
    return _controller.restore(only)

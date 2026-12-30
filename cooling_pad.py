"""Razer 1532:0F43 fan/lighting controls; protocol from OpenSynapse (MIT).

Uses native firmware effects, explicit writes and readback. Automatic fan
control consumes the application's existing temperature samples. RPM is a
target, not a tachometer measurement. Attribution: docs/HARDWARE.md.
"""
import copy
import json
import math
import os
from pathlib import Path
import threading
import time

import razer_hid

IDENTITY = dict(vendor_id=0x1532, product_id=0x0F43, usage_page=12, usage=1,
                feature_report_length=91)
EFFECTS = {0: '关闭', 1: '常亮', 2: '呼吸', 3: '光谱循环', 4: '波浪'}
PRESETS = {'low': (0, 32), 'mid': (1, 44), 'high': (2, 54), 'off': (6, 0)}
MIN_RPM = 500
MAX_RPM = 3200
RPM_STEP = 50
AUTO_MODE = 4
AUTO_CURVE = ((30, 500), (40, 800), (50, 1300), (60, 1800),
              (70, 2400), (80, 2900), (90, 3200))


def validate_curve(points):
    """Return immutable, ordered temperature/RPM points before any device write."""
    if not isinstance(points, (list, tuple)) or not 2 <= len(points) <= 12:
        raise ValueError('曲线需要 2–12 个温度 / 转速点。')
    result = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError('每个曲线点需要温度和 RPM。')
        temperature, rpm = point
        if type(temperature) is not int or not 20 <= temperature <= 100:
            raise ValueError('曲线温度需为 20–100°C 的整数。')
        if type(rpm) is not int or not MIN_RPM <= rpm <= MAX_RPM or rpm % RPM_STEP:
            raise ValueError(f'曲线转速需为 {MIN_RPM}–{MAX_RPM} RPM，步进 {RPM_STEP}。')
        if result and (temperature <= result[-1][0] or rpm < result[-1][1]):
            raise ValueError('温度必须依次升高，转速不能随温度升高而降低。')
        result.append((temperature, rpm))
    return tuple(result)


def automatic_target(monitor, now, curve=AUTO_CURVE):
    """Use fresh CPU/GPU samples; unavailable temperatures request full cooling."""
    sampled = monitor.get('sampled_at')
    if (type(sampled) not in (int, float) or not math.isfinite(sampled)
            or not -1 <= now - sampled <= 10):
        return MAX_RPM, None, '温度数据过期，保持高转速'
    def valid_temperature(sensor):
        value = sensor.get('temperature_c')
        return (sensor.get('state') in (None, 'active') and type(value) in (int, float)
                and math.isfinite(value) and 0 < value < 125)
    cpu, gpu = (monitor.get(key) or {} for key in ('cpu', 'gpu'))
    if not valid_temperature(cpu):
        return MAX_RPM, None, 'CPU 温度不可用，保持高转速'
    temperatures = [cpu['temperature_c']]
    if gpu and gpu.get('state') not in ('sleeping', 'disabled', 'missing'):
        if not valid_temperature(gpu):
            return MAX_RPM, None, 'GPU 温度不可用，保持高转速'
        temperatures.append(gpu['temperature_c'])
    temperature = max(temperatures)
    rpm = curve[-1][1]
    if temperature <= curve[0][0]:
        rpm = curve[0][1]
    else:
        for (low, low_rpm), (high, high_rpm) in zip(curve, curve[1:]):
            if temperature <= high:
                rpm = round((low_rpm + (temperature - low) / (high - low)
                    * (high_rpm - low_rpm)) / RPM_STEP) * RPM_STEP
                break
    return min(MAX_RPM, max(MIN_RPM, rpm)), temperature, '按 CPU/GPU 较高温度调速'


class Controller:
    def __init__(self, transport=None, path=None, clock=time.monotonic):
        self.transport = transport or razer_hid._Transport(identity=IDENTITY, label='HyperBoost 散热底座（1532:0F43）')
        self.path = Path(path or Path(__file__).parent / 'cooling_pad/state.json')
        self.curve_path = self.path.with_name('curve.json')
        self.lock = threading.RLock()
        self.region = None
        self.effect_ids = []
        self.fan_source = None
        self.feedback_rpm = None
        self.clock = clock
        self._auto_enabled = False
        self._auto_blocked = False
        self._auto_target = None
        self._auto_last_write = float('-inf')
        self._auto_last_check = float('-inf')
        self._auto_lower_since = None
        self._auto_reason = ''
        self._auto_temperature = None
        self._auto_retry_high = False
        self._auto_profile = 'auto'
        self._active_curve = AUTO_CURVE

    def curve_config(self):
        """Read only; opening the editor never starts a fan policy."""
        with self.lock:
            try:
                record = json.loads(self.curve_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                return [list(point) for point in AUTO_CURVE]
            if not isinstance(record, dict) or record.get('version') != 1:
                raise ValueError('保存的底座曲线格式无效，请重新保存曲线。')
            return [list(point) for point in validate_curve(record.get('points'))]

    def set_curve(self, points, apply=False):
        points = validate_curve(points)
        if type(apply) is not bool:
            raise ValueError('apply 必须是布尔值。')
        with self.lock:
            self._save_json(self.curve_path, dict(version=1, points=points))
            if apply:
                result = self.set_fan('curve')
                return dict(result, saved=True, applied=True,
                            summary='自定义曲线已保存并启用；托盘继续按温度调速。')
            if self._auto_enabled and self._auto_profile == 'curve':
                self._active_curve = points
                return {'saved': True, 'applied': False,
                        'summary': '自定义曲线已保存，正在运行的曲线调速已更新。'}
            return {'saved': True, 'applied': False,
                    'summary': '自定义曲线已保存；选择“自定义曲线”后生效。'}

    @property
    def auto_active(self):
        return self._auto_enabled

    def auto_status(self):
        with self.lock:
            return dict(active=self._auto_enabled, target_rpm=self._auto_target,
                        feedback_rpm=self.feedback_rpm, reason=self._auto_reason,
                        temperature_c=self._auto_temperature, profile=self._auto_profile)

    def set_auto_blocked(self, value):
        with self.lock:
            self._auto_blocked = bool(value)

    def stop_auto(self):
        with self.lock:
            self._auto_enabled = False
            self._auto_lower_since = None

    def _set_auto_speed(self, rpm):
        self._q(13, 1, [1, 5, rpm // RPM_STEP])
        self._auto_target = rpm
        self._auto_last_write = self.clock()

    def consume_monitor(self, monitor):
        """Called by the existing sampling worker; no sensor queries or Tk calls."""
        with self.lock:
            if not self._auto_enabled or self._auto_blocked:
                return
            now = self.clock()
            target, temperature, reason = automatic_target(monitor, now, self._active_curve)
            self._auto_temperature, self._auto_reason = temperature, reason
            if self._auto_retry_high:
                target = MAX_RPM
                self._auto_reason = '上次调速失败，重试高转速'
            # Refresh ownership/feedback at most every two seconds, even at a
            # steady temperature. An external mode change must stop the policy.
            if now - self._auto_last_check >= 2:
                self._auto_last_check = now
                try:
                    current = self._read('fan')
                    if current['source'] != 0 or current['mode'] != AUTO_MODE:
                        self._auto_enabled = False
                        self._auto_reason = '底座模式已被其他程序修改，自动调速已暂停'
                        return
                except Exception as exc:
                    self._auto_last_write = now
                    self._auto_retry_high = True
                    self._auto_reason = '底座读取失败，将重试：' + str(exc)
                    return
            if target < (self._auto_target or MAX_RPM):
                if self._auto_lower_since is None:
                    self._auto_lower_since = now
                if now - self._auto_lower_since < 6:
                    return
            else:
                self._auto_lower_since = None
            if (target == self._auto_target and not self._auto_retry_high) or now - self._auto_last_write < 2:
                return
            try:
                self._set_auto_speed(target)
                self._auto_retry_high = False
                self._auto_lower_since = None
            except Exception as exc:
                self._auto_last_write = now
                self._auto_retry_high = True
                self._auto_reason = '自动调速失败，将重试：' + str(exc)

    def _q(self, cls, cmd, args=(), size=None, minimum=None):
        size = len(args) if size is None else size
        response = self.transport.query(cls, cmd, bytes(args), data_size=size,
            transaction_id=0x1F, wait_ms=20, allow_remaining_mismatch=True,
            allow_variable_size=(cmd in (0x80, 0x81, 0x82) and cls == 0x0F) or (cls == 13 and cmd == 0x90))
        data = list(response[9:9 + response[6]])
        if len(data) < (size if minimum is None else minimum):
            raise RuntimeError('散热底座回复不完整。')
        return data

    def _lighting_region(self):
        if self.region is None:
            regions = self._q(15, 0x80, size=80, minimum=5)
            ids = [regions[i] for i in range(0, len(regions) - 4, 5) if regions[i]]
            if len(ids) != 1:
                raise RuntimeError('未确认唯一底座灯光区域。')
            self.region = ids[0]
            effects = self._q(15, 0x81, [self.region], 80, minimum=1)
            self.effect_ids = effects[1:] if effects[0] == self.region else effects
        return self.region

    def _read(self, feature):
        if feature == 'fan':
            if self.fan_source is None:
                saved = self._load().get('fan') or {}
                self.fan_source = (saved.get('applied') or saved.get('requested') or {}).get('source', 1)
            mode = self._q(13, 0x90, [self.fan_source], 3, minimum=2)
            speed = self._q(13, 0x81, [1, 5], 3)
            if mode[0] != self.fan_source or mode[1] > 6 or speed[:2] != [1, 5] or (mode[0] == 1 and len(mode) < 3):
                raise RuntimeError('底座风扇对象或模式不匹配。')
            self.feedback_rpm = speed[2] * 50
            return dict(source=mode[0], mode=mode[1], units=mode[2] if len(mode) >= 3 else 0)
        region = self._lighting_region()
        bright = self._q(15, 0x84, [0, region], 3)
        effect = self._q(15, 0x82, [0, region], 80, minimum=6)
        if bright[:2] != [0, region] or effect[:2] != [0, region] or 6 + 3 * effect[5] > len(effect):
            raise RuntimeError('底座灯光对象或颜色数量不匹配。')
        return dict(region=region, brightness_raw=bright[2], effect=effect)

    def _write(self, feature, value):
        if feature == 'fan':
            self.fan_source = value['source']
            self._q(13, 0x10, [value['source'], value['mode'], value['units']])
        else:
            self._q(15, 4, [0, value['region'], value['brightness_raw']])
            self._q(15, 2, value['effect'])

    @staticmethod
    def _same(feature, left, right):
        if feature == 'fan':
            if left['source'] == right['source'] == 0:
                # Firmware-source replies may omit speed or report changing
                # feedback. Smart/off mode identity never depends on that byte.
                return left['mode'] == right['mode']
            return all(left[key] == right[key] for key in ('source', 'mode', 'units'))
        a, b = left['effect'], right['effect']
        return (left['region'] == right['region'] and left['brightness_raw'] == right['brightness_raw']
                and a[:6 + 3 * a[5]] == b[:6 + 3 * b[5]])

    def _load(self):
        try:
            record = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        if not isinstance(record, dict):
            raise RuntimeError('底座恢复记录格式无效。')
        return record

    def _save(self, record):
        self._save_json(self.path, record)

    @staticmethod
    def _save_json(path, record):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)

    def snapshot(self, features=None):
        with self.lock:
            requested = ('fan', 'lighting') if features is None else features
            features = {}
            for feature in requested:
                try:
                    value = self._read(feature)
                    row = dict(available=True, **value)
                    if feature == 'fan':
                        if self._auto_enabled and (value['source'] != 0 or value['mode'] != AUTO_MODE):
                            self._auto_enabled = False
                            self._auto_reason = '底座模式已被其他程序修改，自动调速已暂停'
                        smart = value['source'] == 0 and value['mode'] in (3, 4, 5)
                        row.update(rpm=self._auto_target if self._auto_enabled else
                                   None if smart else value['units'] * RPM_STEP,
                                   control_mode=self._auto_profile if self._auto_enabled else
                                   'firmware_auto' if smart else 'fixed', auto_reason=self._auto_reason,
                                   feedback_rpm=self.feedback_rpm,
                                   measured=False, min_rpm=MIN_RPM, max_rpm=MAX_RPM)
                    else:
                        row.update(brightness=math.ceil(value['brightness_raw'] / 255 * 100),
                                   effect_id=value['effect'][2],
                                   colors=value['effect'][6:6 + value['effect'][5] * 3],
                                   supported_effects=[v for v in self.effect_ids if v in EFFECTS])
                    features[feature] = row
                except Exception as exc:
                    features[feature] = dict(available=False, error=str(exc))
            record = self._load()
            curve_error = None
            try:
                curve_points = self.curve_config()
            except (ValueError, OSError) as exc:
                curve_points, curve_error = [list(point) for point in AUTO_CURVE], str(exc)
        record = self._load()
        fan_entry = record.get('fan') or {}
        return dict(available=any(r['available'] for r in features.values()), features=features,
                    curve_points=curve_points, curve_error=curve_error,
                    can_restore=bool(record),
                    hyperboost_linked=bool(fan_entry.get('hyperboost_linked')),
                    device='HyperBoost · Razer Laptop Cooling Pad')

    def _apply(self, feature, target, force=False, after_write=None, extra_meta=None):
        with self.lock:
            before, record = self._read(feature), self._load()
            if not force and self._same(feature, before, target):
                return {'summary': '底座参数已经是所选值。', 'changed': False}
            old = copy.deepcopy(record.get(feature))
            original = old['original'] if old and old.get('applied') and self._same(feature, before, old['applied']) else before
            record[feature] = dict(original=original, before=before, requested=target, status='prepared')
            if extra_meta:
                record[feature].update(extra_meta)
            self._save(record)
            try:
                self._write(feature, target)
                if after_write is not None:
                    after_write()
                actual = self._read(feature)
                for _ in range(2):
                    if self._same(feature, actual, target):
                        break
                    time.sleep(.04)
                    actual = self._read(feature)
                if not self._same(feature, actual, target):
                    raise RuntimeError('散热底座参数读回不一致。')
                record[feature].update(applied=actual, status='applied')
                self._save(record)
            except Exception as exc:
                try:
                    self._write(feature, before)
                    if not self._same(feature, self._read(feature), before):
                        raise RuntimeError('底座回滚读回失败。')
                    if old is None:
                        record.pop(feature)
                    else:
                        record[feature] = old
                except Exception as rollback:
                    record[feature].update(status='recovery_needed', error=str(exc), rollback_error=str(rollback))
                self._save(record)
                raise RuntimeError(str(exc) + ' 恢复记录：' + str(self.path)) from exc
            return {'summary': '底座参数已应用并读回。', 'changed': True}

    def set_fan(self, mode, rpm=None):
        if mode == 'manual':
            if type(rpm) is not int or not MIN_RPM <= rpm <= MAX_RPM or rpm % RPM_STEP:
                raise ValueError(f'底座手动目标为 {MIN_RPM}–{MAX_RPM} RPM，步进 {RPM_STEP}。')
            mode_id, units = 0, rpm // RPM_STEP
        elif mode in ('auto', 'curve'):
            mode_id, units = AUTO_MODE, 0
        elif mode in PRESETS:
            mode_id, units = PRESETS[mode]
        else:
            raise ValueError('请选择底座自动、自定义曲线、手动、低、中、高或关闭。')
        with self.lock:
            curve = validate_curve(self.curve_config()) if mode == 'curve' else AUTO_CURVE
            automatic = mode in ('auto', 'curve')
            was_auto = self._auto_enabled
            target = dict(source=0 if mode in ('auto', 'curve', 'off') else 1,
                          mode=mode_id, units=units)
            try:
                result = self._apply('fan', target, force=automatic,
                    after_write=(lambda: self._set_auto_speed(MAX_RPM)) if automatic else None)
                if automatic:
                    self._auto_profile, self._active_curve = mode, curve
                    self._auto_lower_since = None
                    self._auto_last_check = self.clock()
                    self._auto_retry_high = False
                    self._auto_reason = '等待新鲜温度，暂用高转速'
                    result = {'summary': '自动调速已启用；按 CPU/GPU 温度调整，托盘继续运行。'}
                self._auto_enabled = automatic
            except Exception:
                self._auto_enabled = was_auto
                raise
            return result

    def set_lighting(self, brightness, effect_id, color=(0, 255, 0), direction=1):
        if type(brightness) is not int or not 0 <= brightness <= 100 or effect_id not in EFFECTS:
            raise ValueError('底座亮度需为 0–100，灯效需为受支持的类型。')
        if len(color) != 3 or any(type(c) is not int or not 0 <= c <= 255 for c in color):
            raise ValueError('底座颜色必须是 RGB 整数。')
        if type(direction) is not int or direction not in (1, 2):
            raise ValueError('波浪方向需为 1 或 2。')
        with self.lock:
            region = self._lighting_region()
            if effect_id not in self.effect_ids:
                raise ValueError('当前底座固件未报告支持此灯效。')
            colors = list(color) if effect_id in (1, 2) else []
            payload = [0, region, effect_id, direction if effect_id == 4 else 1 if effect_id == 2 else 0,
                       40 if effect_id == 4 else 0, len(colors) // 3, *colors]
            return self._apply('lighting', dict(region=region,
                brightness_raw=brightness * 255 // 100, effect=payload))

    def set_brightness(self, percent):
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError('底座亮度需为 0–100。')
        with self.lock:
            target = self._read('lighting')
            target['brightness_raw'] = percent * 255 // 100
            return self._apply('lighting', target)

    def sync_hyperboost(self, active):
        """One-shot HyperBoost pad linkage without starting background polling."""
        with self.lock:
            if active:
                current = self._read('fan')
                high_mode, high_units = PRESETS['high']
                smart = current['source'] == 0 and current['mode'] in (3, 4, 5)
                high_fixed = current['source'] == 1 and current['units'] >= high_units
                if self._auto_enabled or smart or high_fixed:
                    return {'linked': False, 'already_high': True,
                            'summary': '底座已处于自动曲线或高风量状态。'}
                target = dict(source=1, mode=high_mode, units=high_units)
                self._apply('fan', target, extra_meta={'hyperboost_linked': True})
                return {'linked': True, 'target_rpm': high_units * RPM_STEP,
                        'summary': f'底座已联动至高档（{high_units * RPM_STEP} RPM）。'}
            record = self._load()
            item = record.get('fan')
            if not item or not item.get('hyperboost_linked'):
                return {'restored': False, 'summary': ''}
            current = self._read('fan')
            expected = item.get('applied') or item.get('requested')
            if not expected or not self._same('fan', current, expected):
                item.pop('hyperboost_linked', None)
                self._save(record)
                return {'restored': False, 'summary': '底座风速已被手动调整，保留当前风速。'}
            self._write('fan', item['original'])
            actual = self._read('fan')
            for _ in range(2):
                if self._same('fan', actual, item['original']):
                    break
                time.sleep(.04)
                actual = self._read('fan')
            if not self._same('fan', actual, item['original']):
                raise RuntimeError('退出 HyperBoost 时底座原风速读回不一致。')
            del record['fan']
            self._save(record)
            return {'restored': True, 'summary': '已退出 HyperBoost，底座恢复原风速。'}

    def restore(self):
        with self.lock:
            self._auto_enabled = False
            record = self._load()
            restored, conflicts = [], []
            for feature, item in list(record.items()):
                current = self._read(feature)
                if not self._same(feature, current, item.get('applied') or item['requested']):
                    if not self._same(feature, current, item['original']):
                        conflicts.append(feature)
                        continue
                else:
                    self._write(feature, item['original'])
                    if not self._same(feature, self._read(feature), item['original']):
                        raise RuntimeError('底座原设置恢复读回失败。')
                del record[feature]
                restored.append(feature)
                self._save(record)
            return {'summary': f'底座已恢复 {len(restored)} 项。' +
                    (' 外部已修改，保留：' + '、'.join(conflicts) if conflicts else '')}

    def close(self):
        with self.lock:
            self.transport.close()

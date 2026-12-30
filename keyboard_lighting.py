"""Blade 16 2025 (1532:02C6) firmware-rendered keyboard effects.

Wire layouts follow OpenSynapse 1.5.3 BladeLightingProtocol and
BladeDeviceModeProtocol (MIT; attribution/license in docs/HARDWARE.md).
This generation has no admitted effect/color GET. Successful SET responses
acknowledge commands only; snapshots distinguish our session from hardware
readback. Native effects need one brightness GET every five seconds to keep
the device's software mode alive. No frame generation, input hook or service.
"""
import copy
import threading


MODES = ('off', 'static', 'breathing', 'spectrum', 'wave')
LABELS = {'off': '关闭', 'static': '常亮', 'breathing': '呼吸',
          'spectrum': '光谱循环', 'wave': '波浪'}
REASON = ('固件执行灯效；本程序每 5 秒读取一次亮度保活。'
          '设备不提供灯效/颜色读回；退出或恢复时交还原厂正常模式。')


class LightingError(RuntimeError):
    pass


def _rgb(value, label):
    if (not isinstance(value, (list, tuple)) or len(value) != 3 or
            any(type(channel) is not int or not 0 <= channel <= 255 for channel in value)):
        raise LightingError(label + '必须是三个 0～255 的 RGB 整数。')
    return list(value)


def normalize(mode, color=None, color2=None, direction=None):
    if not isinstance(mode, str) or mode not in MODES:
        raise LightingError('请选择关闭、常亮、呼吸、光谱循环或波浪。')
    if direction is not None and (type(direction) is not int or direction not in (1, 2)):
        raise LightingError('波浪方向只支持 1（向左）或 2（向右）。')
    if color is not None:
        color = _rgb(color, '主颜色')
    if color2 is not None:
        color2 = _rgb(color2, '第二颜色')
    return {'mode': mode,
            'color': (color or [255, 255, 255]) if mode in ('static', 'breathing') else None,
            'color2': color2 if mode == 'breathing' else None,
            'direction': direction or 2}


def effect_payload(value):
    """Source-backed standard-matrix firmware effect packets (03:0A)."""
    mode = value['mode']
    if mode == 'off':
        return bytes((0,))
    if mode == 'static':
        return bytes((6, *value['color']))
    if mode == 'breathing':
        if value['color2'] is not None:
            return bytes((3, 2, *value['color'], *value['color2']))
        return bytes((3, 1, *value['color'], 0, 0, 0))
    if mode == 'spectrum':
        return bytes((4,))
    if mode == 'wave':
        return bytes((1, value['direction']))
    raise LightingError('未支持的灯效。')


class Controller:
    """query is the model-checked blade_control.Controller._query callback."""
    def __init__(self, query, *, interval_s=5.0, thread_factory=None):
        if not callable(query) or interval_s < 1:
            raise ValueError('需要已验证的设备通道，保活间隔至少一秒。')
        self.query = query
        self.interval = float(interval_s)
        self.thread_factory = thread_factory or threading.Thread
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._owned = False
        self._state = None
        self._last_error = None

    @property
    def active(self):
        with self._lock:
            return bool(self._owned)

    def _brightness(self):
        args = self.query(0x0E, 0x84, (1, 0), 2, transaction=0xFF, wait=1)
        if len(args) < 2 or args[0] != 1:
            raise LightingError('键盘亮度选择器未确认，未接管灯效。')
        return args[1]

    def _mode(self, software):
        self.query(0, 4, (3 if software else 0, 0), 2, transaction=0x1F)

    def _effect(self, value):
        payload = effect_payload(value)
        self.query(3, 0x0A, payload, len(payload), transaction=0xFF, wait=1)

    def _public(self, *, available=True, error=None):
        state = copy.deepcopy(self._state) if self._owned and self._state is not None else {
            'mode': None, 'color': None, 'color2': None, 'direction': 2}
        return {**state, 'available': available, 'active': self.active,
                'supported_modes': list(MODES), 'mode_labels': dict(LABELS),
                'source': 'app_session' if self.active else 'firmware_unreadable',
                'verification': 'command_ack_no_effect_readback',
                'hardware_effect_readback': False, 'needs_keepalive': True,
                'reason': REASON, 'error': error or self._last_error}

    def snapshot(self):
        with self._lock:
            try:
                self._brightness()
            except Exception as exc:
                return self._public(available=False, error=str(exc))
            return self._public()

    def _start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop = threading.Event()
        stop = self._stop
        thread = self.thread_factory(target=lambda: self._run(stop), name='BladeLighting', daemon=True)
        self._thread = thread
        try:
            thread.start()
        except Exception:
            self._thread = None
            self._stop.set()
            raise

    def _run(self, stop):
        while not stop.wait(self.interval):
            with self._lock:
                if stop.is_set() or not self._owned or self._state is None:
                    return
                try:
                    self._brightness()
                    self._last_error = None
                except Exception as exc:
                    # Retry only at the normal slow cadence; never reapply
                    # effects or fight another program taking over the device.
                    self._last_error = '灯效保活读取失败：' + str(exc)

    def set_effect(self, mode, color=None, color2=None, direction=None):
        requested = normalize(mode, color, color2, direction)
        with self._lock:
            if self._owned and self._state is None:
                raise LightingError('灯效接管状态未确认，请先恢复原厂模式再调整。')
            if self._owned and requested == self._state:
                return self._public()
            self._brightness()
            previous = copy.deepcopy(self._state) if self._owned else None
            try:
                if not self._owned:
                    self._owned = True
                    self._mode(True)
                    self.query(0x0F, 2, (0, 0, 8, 0, 0, 0), 6, transaction=0x1F)
                self._effect(requested)
                self._state = requested
                self._last_error = None
                self._start()
                return self._public()
            except Exception as exc:
                rollback_error = None
                try:
                    if previous is not None:
                        self._effect(previous)
                        self._state = previous
                    elif self._owned:
                        self._mode(False)
                        self._owned, self._state = False, None
                        self._stop.set()
                except Exception as rollback:
                    rollback_error = str(rollback)
                    self._stop.set()
                    self._state = None
                self._last_error = str(exc)
                detail = ('已恢复本程序之前的灯效。' if previous is not None else '已交还原厂正常模式。')
                if rollback_error:
                    detail = '交还设备未完成：' + rollback_error
                raise LightingError('灯效指令未完成：' + str(exc) + ' ' + detail) from exc

    def release(self):
        """Stop the keepalive and return control to firmware's Normal mode."""
        with self._lock:
            self._stop.set()
            thread, self._thread = self._thread, None
            owned = self._owned
            try:
                if owned:
                    self._mode(False)
            except Exception as exc:
                self._last_error = '交还原厂灯效模式失败：' + str(exc)
                raise LightingError(self._last_error) from exc
            else:
                self._owned, self._state, self._last_error = False, None, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.2)
        return {'released': owned, **self._public()}

    def close(self):
        return self.release()

"""One battery sampling thread; the UI only reads its latest snapshot."""
import math
import threading
import time


class BatteryPoller:
    def __init__(self, read, interval_s=0.5, sensors=None, start_paused=False):
        if not math.isfinite(interval_s) or interval_s <= 0:
            raise ValueError('Battery sampling interval must be positive.')
        self.latest = None
        self.sample_seq = 0
        self.generation = 0
        self.sensors = sensors
        self._monitor_blocked = False
        self._need_battery = not bool(start_paused)
        self._profile = 'idle' if start_paused else 'ui'
        self._read = read
        self._interval = interval_s
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._paused = bool(start_paused)
        self._policy_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._consumer_lock = threading.RLock()
        self._consumer = None
        self._notify = None
        if self.sensors is not None and self._paused:
            try:
                self.sensors.suspend(True)
            except Exception:
                pass
        self._thread = threading.Thread(target=self._run, name='EcoBattery', daemon=True)
        self._thread.start()

    def configure(self, *, profile='ui', interval_s=None, need_battery=True,
                  monitor_blocked=False, paused=False):
        if profile not in ('ui', 'pad', 'charge', 'idle'):
            raise ValueError('Unknown sampling profile.')
        if interval_s is not None and (not math.isfinite(interval_s) or interval_s <= 0):
            raise ValueError('Battery sampling interval must be positive.')
        with self._policy_lock:
            new_interval = self._interval if interval_s is None else float(interval_s)
            new_blocked = bool(monitor_blocked)
            new_paused = bool(paused)
            new_state = (profile, new_interval, bool(need_battery), new_blocked, new_paused)
            old_state = (self._profile, self._interval, self._need_battery,
                         self._monitor_blocked, self._paused)
            if new_state == old_state:
                return False
            self.generation += 1
            self._profile = profile
            self._interval = new_interval
            self._need_battery = bool(need_battery)
            self._monitor_blocked = new_blocked
            self._paused = new_paused
            suspend = new_paused or new_blocked
            if self.sensors is not None:
                try:
                    self.sensors.suspend(suspend)
                except Exception:
                    pass
            self._wake.set()
            return True

    def _run(self):
        deadline = time.monotonic()
        while True:
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._policy_lock:
                paused = self._paused
                profile = self._profile
                need_battery = self._need_battery
                blocked = self._monitor_blocked
                gen = self.generation
                interval = self._interval
            if paused:
                self._wake.wait()
                deadline = time.monotonic()
                continue
            try:
                record = dict(self._read()) if need_battery else {}
            except Exception:
                record = {'state': 'UNAVAILABLE'}
            if self.sensors is not None and not blocked:
                try:
                    record['monitor'] = self.sensors.sample(record, profile=profile)
                except Exception as exc:
                    record['monitor'] = {'error': str(exc)}
            with self._policy_lock:
                stale = self.generation != gen or self._paused or self._stop.is_set()
            if not stale:
                with self._consumer_lock:
                    if (self._consumer is not None and not self._stop.is_set()
                            and not self._paused and not self._monitor_blocked):
                        try:
                            self._consumer(record)
                        except Exception as exc:
                            record['pad_auto_error'] = str(exc)
                seq = None
                with self._publish_lock:
                    if self._stop.is_set() or self._paused or self.generation != gen:
                        stale = True
                    else:
                        self.latest = record
                        self.sample_seq += 1
                        seq = self.sample_seq
                if not stale and seq is not None and self._notify is not None:
                    try:
                        self._notify()
                    except Exception:
                        pass
            deadline += interval
            now = time.monotonic()
            if deadline <= now:
                deadline += (math.floor((now - deadline) / interval) + 1) * interval
            if self._wake.wait(max(0, deadline - time.monotonic())):
                deadline = time.monotonic()

    def pause(self):
        with self._policy_lock:
            self._paused = True
            self.generation += 1
            self._wake.set()
        if self.sensors is not None:
            self.sensors.suspend(True)

    def resume(self):
        with self._policy_lock:
            paused_or_blocked = self._monitor_blocked
            self._paused = False
            self.generation += 1
            self._wake.set()
        if self.sensors is not None:
            self.sensors.suspend(paused_or_blocked)

    def set_monitor_blocked(self, value):
        with self._policy_lock:
            self._monitor_blocked = bool(value)
            self.generation += 1
            self._wake.set()
            suspend = self._paused or self._monitor_blocked
        if self.sensors is not None:
            self.sensors.suspend(suspend)

    def set_interval(self, seconds):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError('Battery sampling interval must be positive.')
        with self._policy_lock:
            if self._interval == seconds:
                return
            self._interval = float(seconds)
            self._wake.set()

    def set_consumer(self, callback):
        if callback is not None and not callable(callback):
            raise TypeError('Sampling consumer must be callable or None.')
        with self._consumer_lock:
            self._consumer = callback if not self._stop.is_set() else None
        self._wake.set()

    def set_notify(self, callback):
        if callback is not None and not callable(callback):
            raise TypeError('Sampling notify must be callable or None.')
        self._notify = callback

    def read_latest(self):
        with self._publish_lock:
            return self.sample_seq, self.latest

    def close(self):
        with self._publish_lock:
            self._stop.set()
            self._wake.set()
        self.set_consumer(None)
        if self.sensors is not None:
            self.sensors.close()

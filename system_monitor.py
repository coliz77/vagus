"""Read-only temperature/power sampling; consumed by the existing battery worker."""
import ctypes as C
import hashlib
import math
import os
from pathlib import Path
import threading
import time


def valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def temperature(raw):
    if raw in (0, 0xFFFFFFFF):
        return None
    result = (raw >> 21) * .125
    if raw & 0x80000 or raw & 0x30000 == 0x30000:
        result -= 49
    return result if 0 < result < 125 else None


def verified_monitor_module():
    """Load the pinned CPU monitoring module for the HX 370 sensor."""
    module = (Path(__file__).parent / 'dependencies/PawnIO/AMDFamily17.bin').read_bytes()
    if hashlib.sha256(module).hexdigest() != 'dae74615761b78bdf064dfb3e136252ddcc6fc727d88f14738d0e5800d427a91':
        raise RuntimeError('AMD 监控模块校验失败。')
    return module


class CpuSensor:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.native = self.handle = None
        self.previous = None
        self.unit = None
        self.retry_at = 0
        self.error = ''

    def _open(self):
        import cpu_curve
        if not cpu_curve._supported(cpu_curve._environment()):
            raise RuntimeError('CPU 监控仅适配 HX 370。')
        module = verified_monitor_module()
        environment = cpu_curve._environment()
        driver = environment.get('driver_path')
        if not driver or not cpu_curve._signed(Path(driver)):
            raise RuntimeError('需要已签名 PawnIO 驱动。')
        self.native = cpu_curve._Native()
        self.handle = self.native.open()
        self.native.load(self.handle, module)
        raw = self.native.execute(self.handle, 'ioctl_read_msr', (0xC0010299,), 1)[0]
        self.unit = 2.0 ** -((raw >> 8) & 31)

    def sample(self):
        result = dict(temperature_c=None, power_w=None, state='unavailable',
                      source='PawnIO / AMD Tctl + package energy')
        now = self.clock()
        if self.handle is None and now < self.retry_at:
            return dict(result, error=self.error)
        try:
            if self.handle is None:
                self._open()
            energy = self.native.execute(self.handle, 'ioctl_read_msr', (0xC001029B,), 1)[0] & 0xFFFFFFFF
            now = self.clock()
            if self.previous is not None:
                previous_time, previous_energy = self.previous
                seconds = now - previous_time
                if .05 <= seconds <= 5:
                    watts = ((energy - previous_energy) & 0xFFFFFFFF) * self.unit / seconds
                    if valid(watts) and watts <= 300:
                        result['power_w'] = watts
            self.previous = (now, energy)
            # Share the official PCI mutex with Synapse/other PawnIO tools.
            mutex = self.native._mutex(None, False, r'Global\Access_PCI')
            if not mutex:
                raise C.WinError(C.get_last_error())
            acquired = False
            try:
                acquired = self.native._wait(mutex, 10) in (0, 0x80)
                if acquired:
                    raw = self.native.execute(self.handle, 'ioctl_read_smn', (0x59800,), 1)[0]
                    result['temperature_c'] = temperature(raw & 0xFFFFFFFF)
                else:
                    result['error'] = '温度读取通道忙'
            finally:
                if acquired:
                    self.native._release(mutex)
                self.native.close(mutex)
            result['state'] = 'active'
        except Exception as exc:
            self.close()
            self.error = 'CPU 传感器：' + str(exc)
            self.retry_at = now + 10
            result['error'] = self.error
        return result

    def close(self):
        if self.handle is not None:
            self.native.close(self.handle)
        self.handle = None
        self.previous = None


class PciInfo(C.Structure):
    _fields_ = [('legacy', C.c_char * 16), ('domain', C.c_uint), ('bus', C.c_uint),
                ('device', C.c_uint), ('device_id', C.c_uint),
                ('subsystem', C.c_uint), ('bus_id', C.c_char * 32)]


class GpuSensor:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.api = self.power = None
        self.instance = None
        self.probe_at = 0
        self.dll = self.handle = None
        self.library = None
        self.bus_id = None
        self.display_checked = -float('inf')
        self.display_active = False
        self.was_inactive = False
        self.wake_until = 0
        self.nvml_retry_at = 0
        self.nvml_error = ''

    def _active_output(self, *, min_interval=1.0):
        if self.clock() - self.display_checked >= min_interval:
            import display_paths
            import gpu_runtime
            display = display_paths.snapshot(active_only=True)
            self.display_active = bool(display.get('active_paths_known') and any(
                row.get('active') and any(gpu_runtime.pci_identity(
                    gpu_runtime._adapter_instance(row.get(key))) == gpu_runtime.NVIDIA
                    for key in ('adapter_device_path', 'source_adapter_device_path'))
                for row in display.get('paths', [])))
            self.display_checked = self.clock()
        return self.display_active

    def _pci_bus_id(self):
        dev = self.api._locate(self.instance)
        values = []
        for pid in (23, 30):  # DEVPKEY_Device_BusNumber / Address; not localized text.
            key = self.api.key(pid)
            value, kind, size = C.c_uint(), C.c_uint(), C.c_uint(4)
            code = self.api.cm.CM_Get_DevNode_PropertyW(
                dev, C.byref(key), C.byref(kind), C.byref(value), C.byref(size), 0)
            if code or kind.value not in (6, 7) or size.value != 4:
                raise RuntimeError(f'无法读取独显 PCI 地址（属性 {pid}，CONFIGRET=0x{code:X}）。')
            values.append(value.value)
        bus, address = values
        device, function = address >> 16, address & 0xFFFF
        if bus > 255 or device > 31 or function > 7:
            raise RuntimeError('独显 PCI 地址无效。')
        return f'0000:{bus:02X}:{device:02X}.{function:X}'.encode('ascii')

    def _check(self, code, operation):
        if code:
            text = self.dll.nvmlErrorString(code)
            text = text.decode('utf-8', errors='replace') if text else 'unknown'
            raise RuntimeError(f'{operation}：NVML {code} ({text})')

    def reset_backoff(self):
        self.probe_at = 0
        self.display_checked = -float('inf')
        self.nvml_retry_at = 0
        self.nvml_error = ''

    def on_defer(self):
        """Drop NVML handles and re-arm wake settle when pausing for display/power events."""
        self.close()
        self.was_inactive = True
        self.display_checked = -float('inf')

    def _running(self):
        import gpu_runtime
        if self.api is None:
            self.api = gpu_runtime.WindowsDevices()
            import gpu_power_state
            self.power = gpu_power_state.WindowsPowerData()
        if self.instance is None:
            if self.clock() < self.probe_at:
                return 'missing'
            delay = 2
            import device_identity
            identity = device_identity.get_identity()
            matches = [i for i in identity.get('nvidia_functions', [])
                       if gpu_runtime.pci_identity(i) == gpu_runtime.NVIDIA]
            if identity.get('target_root_identity') != 'CONFIRMED' or len(matches) != 1:
                self.probe_at = self.clock() + delay
                return 'missing'
            try:
                import gpu_domain
                session = gpu_domain.read_session()
                if session.get('pending') and not session.get('error'):
                    import gpu_power
                    gpio = gpu_power.gpio_signed
                    if gpio.backend_present() and gpu_power.classify_gpio(gpio.snapshot())['state'] == 'low':
                        delay = 15
            except Exception:
                delay = 2
            self.probe_at = self.clock() + delay
            self.instance = matches[0]
        try:
            state = self.api._status(self.api._locate(self.instance))
        except Exception:
            self.instance = None
            return 'missing'
        if gpu_runtime._disabled(state):
            return 'disabled'
        if not gpu_runtime._healthy(state):
            return 'unavailable'
        try:
            state = self.power.read(self.instance).get('most_recent')
        except Exception:
            if self._active_output():
                return 'active'
            raise
        # An active external display is stronger evidence than cached CM_POWER_DATA.
        # Avoid polling QueryDisplayConfig every 2s while sleeping on battery/idle.
        if state == 'D0':
            return 'active'
        if state in ('D1', 'D2', 'D3'):
            if self._active_output(min_interval=1.0 if self.display_active else 10.0):
                return 'active'
            return 'sleeping'
        return 'active' if self._active_output(min_interval=1.0) else 'unavailable'

    def _open(self):
        path = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/nvml.dll'
        if self.library is None:
            self.library = C.WinDLL(str(path))
        self.dll = self.library
        u, h = C.c_uint, C.c_void_p
        specs = {'nvmlInitWithFlags': ([u], u), 'nvmlShutdown': ([], u),
                 'nvmlErrorString': ([u], C.c_char_p),
                 'nvmlDeviceGetHandleByPciBusId_v2': ([C.c_char_p, C.POINTER(h)], u),
                 'nvmlDeviceGetPciInfo_v3': ([h, C.POINTER(PciInfo)], u),
                 'nvmlDeviceGetTemperature': ([h, u, C.POINTER(u)], u),
                 'nvmlDeviceGetPowerUsage': ([h, C.POINTER(u)], u)}
        for name, (args, result) in specs.items():
            function = getattr(self.dll, name)
            function.argtypes, function.restype = args, result
        code = self.dll.nvmlInitWithFlags(0)
        if code:
            error = f'NVML 初始化失败，错误码 {code}。'
            self.dll = None
            raise RuntimeError(error)
        self.bus_id = self._pci_bus_id()
        handle, pci = h(), PciInfo()
        self._check(self.dll.nvmlDeviceGetHandleByPciBusId_v2(self.bus_id, C.byref(handle)), '获取独显句柄')
        self._check(self.dll.nvmlDeviceGetPciInfo_v3(handle, C.byref(pci)), '核对独显 PCI 身份')
        if pci.device_id != 0x2C5810DE or pci.subsystem != 0x300E1A58:
            raise RuntimeError('NVML 未确认本机 RTX 5090。')
        self.handle = handle

    def sample(self):
        result = dict(temperature_c=None, power_w=None, state='unavailable',
                      source='NVIDIA NVML / RTX 5090')
        try:
            result['state'] = self._running()
            if result['state'] != 'active':
                self.was_inactive = True
                return result
            # On Advanced Optimus a wake can precede the monitor arrival
            # notification. Let the driver finish that transition before NVML.
            if self.was_inactive:
                self.was_inactive = False
                self.wake_until = self.clock() + 2.0
            if self.clock() < self.wake_until:
                return dict(result, state='unavailable', paused=True, source='独显刚唤醒，暂缓 NVML 采样')
            if self.clock() < self.nvml_retry_at:
                return dict(result, state='unavailable', error=self.nvml_error)
            if self.handle is None:
                self._open()
            result['pci_bus_id'] = self.bus_id.decode('ascii') if self.bus_id else None
            temp, power = C.c_uint(), C.c_uint()
            if not self.dll.nvmlDeviceGetTemperature(self.handle, 0, C.byref(temp)) and 0 < temp.value < 125:
                result['temperature_c'] = temp.value
            if not self.dll.nvmlDeviceGetPowerUsage(self.handle, C.byref(power)) and power.value <= 300000:
                result['power_w'] = power.value / 1000
            self.nvml_retry_at = 0
            self.nvml_error = ''
        except Exception as exc:
            self.close()
            self.nvml_error = '独显传感器：' + str(exc)
            self.nvml_retry_at = self.clock() + 10.0
            result.update(state='unavailable', error=self.nvml_error)
        finally:
            # A monitor client must not hold the dGPU between samples.
            self.close()
        return result

    def close(self):
        if self.dll is not None:
            try:
                self.dll.nvmlShutdown()
            except Exception:
                pass
        self.dll = self.handle = None


def _ram_snapshot():
    try:
        import memory_booster
        state = memory_booster.memory_status()
        if state.get('available'):
            return {
                'percent': state['percent'],
                'used_gb': round(state['used_mb'] / 1024, 1),
                'total_gb': round(state['total_mb'] / 1024, 1),
                'available_gb': round(state['available_mb'] / 1024, 1),
            }
    except Exception:
        pass
    return None


class Controller:
    def __init__(self, cpu=None, gpu=None, *, clock=time.monotonic):
        self.cpu, self.gpu = cpu or CpuSensor(), gpu or GpuSensor()
        self.clock = clock
        self.gpu_quiet_until = 0
        self.lock = threading.RLock()
        self.suspended = False
        self.gpu_switching = False
        self.display_off = False
        self.power_suspended = False
        self.ranges = {}

    def _defer_gpu_sensor(self):
        on_defer = getattr(self.gpu, 'on_defer', None)
        if on_defer is not None:
            on_defer()
        else:
            self.gpu.close()

    def defer_gpu(self, seconds=4.0):
        """Drain any current sample, then skip GPU probes without starting a timer."""
        with self.lock:
            self.gpu_quiet_until = max(self.gpu_quiet_until, self.clock() + seconds)
            self._defer_gpu_sensor()

    def set_display_off(self, value, *, wake_settle=8.0):
        """Pause GPU probes while console display is off; defer briefly when woken."""
        with self.lock:
            flag = bool(value)
            if flag:
                self.display_off = True
                self._defer_gpu_sensor()
            elif self.display_off:
                self.display_off = False
                self.defer_gpu(wake_settle)

    def set_power_suspended(self, value, *, resume_settle=8.0):
        """Pause GPU probes during system suspend; defer briefly on resume."""
        with self.lock:
            flag = bool(value)
            if flag:
                self.power_suspended = True
                self._defer_gpu_sensor()
            elif self.power_suspended:
                self.power_suspended = False
                self.defer_gpu(resume_settle)

    def set_gpu_switching(self, value, *, settle=False):
        with self.lock:
            self.gpu_switching = bool(value)
            if self.gpu_switching:
                self._defer_gpu_sensor()
            else:
                if settle:
                    self.defer_gpu()
                reset = getattr(self.gpu, 'reset_backoff', None)
                if reset is not None:
                    reset()

    def _range(self, key, row):
        watts = row.get('power_w')
        if valid(watts):
            low, high = self.ranges.get(key, (watts, watts))
            self.ranges[key] = (min(low, watts), max(high, watts))
        low, high = self.ranges.get(key, (None, None))
        return dict(row, min_power_w=low, max_power_w=high)

    def sample(self, battery, profile='ui'):
        with self.lock:
            if self.suspended:
                return None
            if self.display_off or self.power_suspended:
                gpu_row = dict(temperature_c=None, power_w=None, state='unavailable',
                               paused=True, source='息屏或待机期间暂停独显采样')
            elif self.gpu_switching or self.clock() < self.gpu_quiet_until:
                gpu_row = dict(temperature_c=None, power_w=None, state='unavailable',
                               paused=True, source='切换显示期间暂停独显采样')
            else:
                gpu_row = self.gpu.sample()
            if profile == 'pad':
                return dict(cpu=self.cpu.sample(), gpu=gpu_row,
                            sampled_at=time.monotonic())
            watts = battery.get('whole_system_discharge_mw')
            watts = watts / 1000 if valid(watts) and not battery.get('ac_online') and not battery.get('charging') else None
            return dict(cpu=self._range('cpu', self.cpu.sample()),
                        gpu=self._range('gpu', gpu_row),
                        system=self._range('system', {'power_w': watts}),
                        ram=_ram_snapshot(),
                        sampled_at=time.monotonic())

    def reset(self):
        with self.lock:
            self.ranges.clear()

    def suspend(self, value=True):
        with self.lock:
            if value and not self.suspended:
                self.cpu.close()
                self.gpu.close()
            self.suspended = bool(value)

    def close(self):
        self.suspend(True)

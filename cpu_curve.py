"""Explicit HX 370 Curve Optimizer requests using the signed PawnIO module.

Protocol reference: G-Helper app/Pawn/RyzenSmu.cs (main commit
6a49e42121bf7e30dcf8ed5645437e62b894a699) and PawnIO.Modules 0.2.11
RyzenSMU.p. This independent, narrow implementation has no ASUS dependency.
Import/snapshot never load a Pawn module or send an SMU command. Only an
explicit apply/reset loads the pinned module and accesses the MP1 mailbox.
CO units are curve steps, not millivolts. There is no CO hardware readback.
"""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import threading
import time
import uuid


MODULE_SHA256 = '301d9ca397108e09f31bfbd5ac4c9bb4f352a5de68532c32db3ba7ddcde93450'
INSTALLER_SHA256 = '1f519a22e47187f70a1379a48ca604981c4fcf694f4e65b734aaa74a9fba3032'
_CMD, _RSP, _ARGS = 0x03B10928, 0x03B10978, 0x03B10998
_INVALID = C.c_void_p(-1).value
_DEVICE = r'\\?\GLOBALROOT\Device\PawnIO'
_STATUSES = {0xFF: '处理器拒绝请求', 0xFE: '固件不支持此命令',
             0xFD: '固件前置条件不满足', 0xFC: '处理器控制器忙'}


class CurveError(RuntimeError):
    pass


class _Guid(C.Structure):
    _fields_ = [('data', C.c_ubyte * 16)]


class _TrustFile(C.Structure):
    _fields_ = [('size', W.DWORD), ('path', W.LPCWSTR), ('handle', W.HANDLE),
                ('subject', C.c_void_p)]


class _TrustData(C.Structure):
    _fields_ = [('size', W.DWORD), ('policy', C.c_void_p), ('sip', C.c_void_p),
                ('ui', W.DWORD), ('revocation', W.DWORD), ('choice', W.DWORD),
                ('file', C.c_void_p), ('action', W.DWORD), ('state', W.HANDLE),
                ('url', W.LPCWSTR), ('flags', W.DWORD), ('context', W.DWORD),
                ('settings', C.c_void_p)]


def _signed(path):
    """Check Authenticode locally, with no dialogs or network retrieval."""
    function = C.WinDLL('wintrust', use_last_error=True).WinVerifyTrust
    function.argtypes = [W.HWND, C.POINTER(_Guid), C.POINTER(_TrustData)]
    function.restype = C.c_int32
    guid = _Guid((C.c_ubyte * 16).from_buffer_copy(
        uuid.UUID('00aac56b-cd44-11d0-8cc2-00c04fc295ee').bytes_le))
    file = _TrustFile(C.sizeof(_TrustFile), str(path), None, None)
    data = _TrustData()
    data.size, data.ui, data.choice = C.sizeof(data), 2, 1
    data.file, data.action, data.flags = C.addressof(file), 1, 0x1000
    try:
        return function(None, C.byref(guid), C.byref(data)) == 0
    finally:
        data.action = 2
        function(None, C.byref(guid), C.byref(data))


def _environment():
    import winreg
    result = {'cpu_name': '', 'vendor': '', 'identifier': '', 'driver_installed': False,
              'driver_path': None}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
            for target, name in (('cpu_name', 'ProcessorNameString'), ('vendor', 'VendorIdentifier'),
                                 ('identifier', 'Identifier')):
                result[target] = str(winreg.QueryValueEx(key, name)[0]).strip()
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                r'SYSTEM\CurrentControlSet\Services\PawnIO') as key:
            result['driver_installed'] = True
            value = os.path.expandvars(str(winreg.QueryValueEx(key, 'ImagePath')[0])).strip('"')
            system = os.environ.get('SystemRoot', r'C:\Windows')
            if value.startswith('\\??\\'):
                value = value[4:]
            if value.lower().startswith('\\systemroot\\'):
                value = system + value[11:]
            elif not Path(value).is_absolute():
                value = str(Path(system) / value)
            result['driver_path'] = value
    except FileNotFoundError:
        pass
    return result


def _supported(environment):
    match = re.search(r'Family\s+(\d+)\s+Model\s+(\d+)', environment.get('identifier', ''))
    return (C.sizeof(C.c_void_p) == 8 and environment.get('vendor') == 'AuthenticAMD' and
            re.search(r'\bRyzen\s+AI\s+9\s+HX\s+370\b', environment.get('cpu_name', ''), re.I)
            is not None and match is not None and int(match[1]) == 26 and 32 <= int(match[2]) <= 47)


class _Native:
    def __init__(self):
        kernel = C.WinDLL('kernel32', use_last_error=True)
        self._open = kernel.CreateFileW
        self._open.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                              W.DWORD, W.DWORD, W.HANDLE]
        self._open.restype = W.HANDLE
        self._close = kernel.CloseHandle
        self._close.argtypes, self._close.restype = [W.HANDLE], W.BOOL
        self._ioctl = kernel.DeviceIoControl
        self._ioctl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p,
                                W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
        self._ioctl.restype = W.BOOL
        self._mutex = kernel.CreateMutexW
        self._mutex.argtypes, self._mutex.restype = [C.c_void_p, W.BOOL, W.LPCWSTR], W.HANDLE
        self._wait = kernel.WaitForSingleObject
        self._wait.argtypes, self._wait.restype = [W.HANDLE, W.DWORD], W.DWORD
        self._release = kernel.ReleaseMutex
        self._release.argtypes, self._release.restype = [W.HANDLE], W.BOOL

    def open(self):
        # Match official PawnIOLib: READ | WRITE | DELETE sharing.
        handle = self._open(_DEVICE, 0xC0000000, 7, None, 3, 0, None)
        if handle == _INVALID:
            raise C.WinError(C.get_last_error())
        return handle

    def close(self, handle):
        self._close(handle)

    def probe(self):
        try:
            handle = self.open()
        except OSError as exc:
            return {'connected': False, 'error': str(exc), 'winerror': getattr(exc, 'winerror', None)}
        self.close(handle)
        return {'connected': True, 'error': ''}

    def load(self, handle, module):
        self._call(handle, 0xA1B22084, module, 0)

    def execute(self, handle, function, values=(), output_count=0):
        name = function.encode('ascii')
        if len(name) >= 32:
            raise CurveError('PawnIO 函数名称无效。')
        request = name.ljust(32, b'\0') + struct.pack('<' + 'Q' * len(values), *values)
        response = self._call(handle, 0xA1B22104, request, output_count * 8)
        return struct.unpack('<' + 'Q' * output_count, response) if output_count else ()

    def _call(self, handle, code, request, output_size):
        source = C.create_string_buffer(request, len(request))
        target = C.create_string_buffer(output_size) if output_size else None
        returned = W.DWORD()
        if not self._ioctl(handle, code, source, len(request), target,
                           output_size, C.byref(returned), None):
            raise C.WinError(C.get_last_error())
        if returned.value != output_size:
            raise CurveError('PawnIO 返回数据长度不正确，已停止。')
        return target.raw if target is not None else b''

    def acquire_pci(self):
        mutex = self._mutex(None, False, r'Global\Access_PCI')
        if not mutex:
            raise C.WinError(C.get_last_error())
        if self._wait(mutex, 5000) not in (0, 0x80):
            self._close(mutex)
            raise CurveError('其他硬件工具正在使用 PCI 通道，请退出后重试。')
        return mutex

    def release_pci(self, mutex):
        self._release(mutex)
        self._close(mutex)


class Backend:
    def __init__(self, asset_dir=None, state_dir=None, environment=None, signature=None,
                 native_factory=None, clock=time.monotonic, sleep=time.sleep):
        root = Path(__file__).parent
        self.assets = Path(asset_dir or root / 'dependencies' / 'PawnIO')
        self.state_path = Path(state_dir or root / 'curve_state') / 'last_request.json'
        self.environment = environment or _environment
        self.signature = signature or _signed
        self.native_factory = native_factory or _Native
        self.clock, self.sleep, self.lock = clock, sleep, threading.Lock()

    @property
    def module_path(self):
        return self.assets / 'RyzenSMU.bin'

    @property
    def installer_path(self):
        return self.assets / 'PawnIO_setup_2.2.0.exe'

    @staticmethod
    def _hash(path, expected):
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest() == expected
        except OSError:
            return False

    def verified_installer(self):
        if not self._hash(self.installer_path, INSTALLER_SHA256) or not self.signature(self.installer_path):
            raise CurveError('PawnIO 安装器缺失或官方校验未通过；请使用随软件提供的正式安装器。')
        return str(self.installer_path)

    def _last(self):
        try:
            result = json.loads(self.state_path.read_text(encoding='utf-8'))
            return result if isinstance(result, dict) else None
        except (OSError, ValueError):
            return None

    def snapshot(self):
        """Check local prerequisites only; never start a driver or load a module."""
        environment = self.environment()
        result = {'cpu_supported': _supported(environment), 'cpu_name': environment.get('cpu_name', ''),
                  'ready': False, 'driver_installed': bool(environment.get('driver_installed')),
                  'driver_connected': False, 'driver_signature_valid': False,
                  'module_verified': self._hash(self.module_path, MODULE_SHA256),
                  'installer_path': None, 'last_request': self._last(),
                  'hardware_readback': False, 'reason': ''}
        try:
            result['installer_path'] = self.verified_installer()
        except (CurveError, OSError):
            pass
        if not result['cpu_supported']:
            result['reason'] = '首版曲线控制仅支持 AMD Ryzen AI 9 HX 370（Strix Point）。'
        elif not result['module_verified']:
            result['reason'] = '正式 RyzenSMU 模块缺失或校验不一致。'
        elif not result['driver_installed']:
            result['reason'] = '请先安装正式签名 PawnIO 依赖，再点击重新检测。'
        else:
            path = environment.get('driver_path')
            try:
                result['driver_signature_valid'] = bool(path and self.signature(Path(path)))
            except OSError:
                pass
            if not result['driver_signature_valid']:
                result['reason'] = '已安装驱动的签名未通过本地校验；请使用正式 PawnIO 安装器修复。'
            else:
                probe = self.native_factory().probe()
                result['driver_connected'] = bool(probe['connected'])
                result['ready'] = result['driver_connected']
                result['driver_error'] = probe.get('error', '')
                result['driver_winerror'] = probe.get('winerror')
                result['reason'] = ('可发送曲线请求；实际支持需以本机处理器返回码为准。' if result['ready']
                                    else 'PawnIO 已安装但当前不可访问；请以管理员运行或按安装器提示重启。')
                if not result['ready']:
                    code = probe.get('winerror')
                    if code in (2, 3):
                        result['reason'] = 'PawnIO 安装记录存在，但设备接口不存在（驱动未启动、设备被移除或安装不完整）。请重启后修复安装，再重新检测。'
                    elif code == 5:
                        result['reason'] = '访问 PawnIO 被拒绝（WinError 5）；请以管理员身份运行 Vagus。'
                    elif code == 32:
                        result['reason'] = 'PawnIO 共享冲突（WinError 32 / 0xC0000043）；请退出占用该驱动的软件，必要时重启后再修复或卸载。'
                    if probe.get('error'):
                        result['reason'] += ' 原始错误：' + probe['error']
        return result

    def _save(self, record):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.state_path)

    def _mailbox(self, api, handle, encoded):
        def read(address):
            return api.execute(handle, 'ioctl_read_smu_register', (address,), 1)[0]
        def write(address, value):
            api.execute(handle, 'ioctl_write_smu_register', (address, value))
        deadline = self.clock() + 0.2
        while not read(_RSP):
            if self.clock() >= deadline:
                raise CurveError('处理器邮箱忙，未发送曲线命令。')
            self.sleep(0.001)
        write(_RSP, 0)
        for index in range(6):
            write(_ARGS + index * 4, encoded if index == 0 else 0)
        write(_CMD, 0x4C)
        deadline = self.clock() + 0.2
        while True:
            status = read(_RSP)
            if status:
                if status != 1:
                    raise CurveError(_STATUSES.get(status, f'未知处理器状态 0x{status:02X}') + '；未确认接受。')
                return status
            if self.clock() >= deadline:
                raise CurveError('曲线命令已发送但响应超时；结果未知，请勿反复点击。')
            self.sleep(0.001)

    def apply_all_core(self, value):
        if type(value) is not int or not -30 <= value <= 0:
            raise CurveError('全核曲线必须为 -30～0 的整数；单位是曲线步数。')
        with self.lock:
            state = self.snapshot()
            if not state['ready']:
                raise CurveError(state['reason'])
            module = self.module_path.read_bytes()
            if hashlib.sha256(module).hexdigest() != MODULE_SHA256:
                raise CurveError('模块在检测后发生变化，已停止。')
            record = {'status': 'pending', 'requested': value, 'hardware_readback': False,
                      'unit': 'curve_steps', 'cpu': state['cpu_name'],
                      'time_utc': datetime.now(timezone.utc).isoformat(),
                      'note': '处理器回执不能证明电压曲线已生效；没有直接 CO 回读。'}
            self._save(record)
            api, handle, mutex = self.native_factory(), None, None
            try:
                handle = api.open()
                mutex = api.acquire_pci()
                api.load(handle, module)
                code = api.execute(handle, 'ioctl_get_code_name', (), 1)[0]
                if code != 31:
                    raise CurveError('模块识别的处理器不是 Strix Point，未写入曲线。')
                status = self._mailbox(api, handle, 0x100000 + value)
                record.update(status='request_accepted', smu_status=status, cpu_code_name=code)
                self._save(record)
                return record
            except Exception as exc:
                record.update(status='not_confirmed', error=str(exc) or type(exc).__name__)
                self._save(record)
                if isinstance(exc, CurveError):
                    raise
                raise CurveError(f'曲线请求未确认：{exc}') from exc
            finally:
                if handle is not None:
                    api.close(handle)
                if mutex is not None:
                    api.release_pci(mutex)

    def reset(self):
        """Request a zero offset, not restoration of an unreadable previous CO."""
        return self.apply_all_core(0)


_backend = Backend()


def snapshot():
    return _backend.snapshot()


def apply_all_core(value):
    return _backend.apply_all_core(value)


def reset():
    return _backend.reset()


def verified_installer():
    return _backend.verified_installer()

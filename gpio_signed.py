"""SO6110 GPIO40/GPIO9 control through the installed signed InpOutx64 driver.

Vagus only consumes a pre-existing driver. GPIO control and read-only
telemetry use separate fixed regions. No driver installation or policy changes.

Control byte: bit7 = output enable, bit6 = output value, bit0 = PIN_STS
(pad readback, as used by firmware M009).  The low six bits are preserved.
The verified sequences are:

    cut:     GPIO40 low -> 1 ms -> GPIO9 low -> 100 ms
    restore: GPIO40 low -> 1 ms -> GPIO9 high -> 7 ms -> GPIO40 high -> 100 ms

A successful readback proves the control bits and pad input status, not the
physical power rail voltage.
"""
import ctypes as C
from ctypes import wintypes as W
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
from types import MappingProxyType
import subprocess
import sys
import time
import uuid

DEVICE = r'\\.\inpoutx64'
DRIVER_PATH = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/drivers/inpoutx64.sys'
INPOUT_SHA256 = frozenset({
    'F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B',
})
IOCTL_MAP = 0x9C40201C
IOCTL_UNMAP = 0x9C402020
GPIO_BASE = 0xFED80000
GPIO_SPAN = 0x2000
PINS = MappingProxyType({9: 0x1526, 40: 0x15A2})
GPP9_BASE, GPP9_SIZE = 0xE0000000 + (3 << 15) + (1 << 12), 0x84
TPNV_BASE, TPNV_SIZE = 0x6FA0F000, 0x4D
_BLOCKS = MappingProxyType({'gpp9': (GPP9_BASE, GPP9_SIZE), 'tpnv': (TPNV_BASE, TPNV_SIZE)})
_GPP9_DWORDS = (0x00, 0x04, 0x54, 0x60, 0x64, 0x68, 0x70, 0x80)
GPP9_VENDOR_DEVICE = 0x150B1022
GPP9_DEV_STATUS = 0x62
GPP9_CEDR_BIT = 0x0001
GPP9_LINK_CONTROL = 0x68
GPP9_LINK_DISABLE_BIT = 0x0010
GPP9_LINK_RETRAIN_BIT = 0x0020
GPP9_LINK_STATUS = 0x6A
_GPP9_READ16_OFFSETS = frozenset({0x04, 0x54, 0x62, 0x68, 0x6A, 0x70})
_GPP9_WRITE16_OFFSETS = frozenset({GPP9_DEV_STATUS, GPP9_LINK_CONTROL})
READ_ALIGN = 0x20000
LOW = 0x80
HIGH = 0xC0
_INVALID = C.c_void_p(-1).value


class GpioError(RuntimeError):
    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


UNSUPPORTED = '未确认 SO6110 机型与 GPP9 根端口，已跳过 GPIO 访问。'


@lru_cache(maxsize=1)
def _verified_host_root():
    """Cache a successful match of the built-in hardware, never a failed probe."""
    import gpu_capabilities
    import gpu_domain
    import gpu_profiles
    import gpu_runtime

    data = gpu_runtime.WindowsDevices().snapshot()
    root = gpu_domain._root(data['root_identity']).upper()
    rows = data['devices']
    integrated = [r for r in rows if r.get('pci_identity') == gpu_runtime.AMD]
    discrete = [r for r in rows if str(r.get('parent_id', '')).upper() == root]
    if len(integrated) != 1 or len(discrete) > 1:
        raise GpioError(UNSUPPORTED)
    # The dGPU normally disappears after a successful cut. The iGPU and the
    # full root-port identity must still match before a restore can read pins.
    target = None
    if discrete:
        if discrete[0].get('pci_identity') != gpu_runtime.NVIDIA:
            raise GpioError(UNSUPPORTED)
        target = gpu_capabilities.parse_pnp_pci(discrete[0]['instance_id'])
        target['location_paths'] = discrete[0].get('location_paths')
    igpu = gpu_capabilities.parse_pnp_pci(integrated[0]['instance_id'])
    profile = gpu_profiles.match_profile(gpu_profiles.read_smbios(), target, igpu,
                                         allow_missing_dgpu=not discrete)
    caps = (profile or {}).get('capabilities') or {}
    if caps.get('cut_verified') is not True or caps.get('power_backend') != 'so6110_gpio':
        raise GpioError(UNSUPPORTED)
    return root


def supported(identity=None, root_instance=None):
    """Also check any fresh PnP evidence, even on a cached host match."""
    try:
        if identity is not None:
            import gpu_domain
            current = gpu_domain._root(identity).upper()
            if root_instance is not None and current != root_instance.upper():
                return False
            root_instance = current
        verified = _verified_host_root()
        return root_instance is None or root_instance.upper() == verified
    except Exception:
        return False


class _Map(C.Structure):
    _fields_ = [('section', C.c_void_p), ('length', C.c_uint32),
                ('physical', C.c_uint64), ('address', C.c_void_p)]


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


def signed_file(path):
    """Check Authenticode locally, without network retrieval or a UI prompt."""
    function = C.WinDLL('wintrust', use_last_error=True).WinVerifyTrust
    function.argtypes = [W.HWND, C.POINTER(_Guid), C.POINTER(_TrustData)]
    function.restype = C.c_int32
    try:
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
    except (OSError, ValueError):
        return False


_DRIVER_CACHE = {'key': None, 'info': None}


def driver_info():
    """Cache Authenticode by file content. Never trust size/mtime alone."""
    result = {'device': DEVICE, 'path': str(DRIVER_PATH), 'exists': False,
              'signed': False, 'sha256': None, 'size': None}
    try:
        stat = DRIVER_PATH.stat()
        result.update(exists=True, size=stat.st_size)
        with DRIVER_PATH.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest().upper()
        key = (DRIVER_PATH, stat.st_ino, stat.st_mtime_ns, digest)
        cached = _DRIVER_CACHE.copy()
        if cached['key'] == key:
            return dict(cached['info'])
        result['sha256'] = digest
        result['signed'] = signed_file(DRIVER_PATH)
    except OSError:
        return result
    _DRIVER_CACHE.update(key=key, info=dict(result))
    return result


def _inpout_device_present():
    """Check the registered image and device alias without opening the driver."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r'SYSTEM\CurrentControlSet\Services\inpoutx64') as service:
        image = os.path.expandvars(winreg.QueryValueEx(service, 'ImagePath')[0]).strip('"')
    root = DRIVER_PATH.parents[2]
    image = image.removeprefix('\\??\\')
    if image.lower().startswith('\\systemroot\\'):
        image = image[12:]
    if (root / image) != DRIVER_PATH:
        return False
    query = C.WinDLL('kernel32', use_last_error=True).QueryDosDeviceW
    query.argtypes = [W.LPCWSTR, W.LPWSTR, W.DWORD]
    query.restype = W.DWORD
    target = C.create_unicode_buffer(512)
    return bool(query('inpoutx64', target, len(target)) and
                target.value.casefold() == r'\device\inpoutx64')


def inpout_problem():
    """Shared fail-closed policy for GPIO, telemetry and display-mode access."""
    info = driver_info()
    if not info.get('exists'):
        return '未安装 InpOutx64 驱动。'
    if info.get('sha256') not in INPOUT_SHA256:
        return 'InpOutx64 文件无法读取或 SHA-256 不在白名单内。'
    if info.get('signed') is not True:
        return 'InpOutx64 驱动未通过签名校验。'
    try:
        if _inpout_device_present():
            return ''
    except (ImportError, OSError, ValueError, TypeError):
        pass
    return 'InpOutx64 未运行或设备注册信息不匹配。'


def decode(value):
    return {'output_enabled': bool(value & 0x80),
            'level': 'high' if value & 0x40 else 'low',
            'pin_status': 'high' if value & 0x01 else 'low',
            'preserved': value & 0x3F}


def _expected(high):
    return 0xC1 if high else 0x80


@lru_cache(maxsize=1)
def _vbs_status():
    # VBS running state is established at boot. Never cache a failed query.
    shell = DRIVER_PATH.parents[1] / 'WindowsPowerShell/v1.0/powershell.exe'
    cmd = (r"(Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard "
           r"-ClassName Win32_DeviceGuard -ErrorAction Stop).VirtualizationBasedSecurityStatus")
    proc = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', cmd],
                          capture_output=True, timeout=8, check=True,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    value = proc.stdout.strip()
    if value not in (b'0', b'1', b'2'):
        raise ValueError('VBS')
    return int(value)


def pci_problem():
    # Legacy ECAM is unsafe on SDEV/VBS systems, even for diagnostics.
    try:
        if _vbs_status() == 0:
            return ''
        return 'VBS 已启用，已禁用旧版 PCI 配置访问。请保留 Windows 安全设置。'
    except (OSError, ValueError, subprocess.SubprocessError):
        return '无法核实 VBS 状态，已禁用旧版 PCI 配置访问。'


def pin_state(value):
    if type(value) is not int or not 0 <= value < 0xFF or not value & 0x80:
        return 'unknown'
    return {LOW: 'low', 0xC1: 'high'}.get(value & 0xC1, 'mixed')


class InpOutTransport:
    """One GPIO bank or one fixed read-only telemetry block per handle."""

    def __init__(self, *, region='gpio'):
        self.handle = self.section = self._address = None
        if type(region) is not str or (region != 'gpio' and region not in _BLOCKS):
            raise GpioError('不允许的硬件区域。')
        self._region = region
        if not supported():
            raise GpioError(UNSUPPORTED)
        problem = inpout_problem()
        if problem:
            raise GpioError(problem)
        if region == 'gpp9':
            problem = pci_problem()
            if problem:
                raise GpioError(problem)
        kernel = C.WinDLL('kernel32', use_last_error=True)
        self._create = kernel.CreateFileW
        self._create.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                                 W.DWORD, W.DWORD, W.HANDLE]
        self._create.restype = W.HANDLE
        self._ioctl = kernel.DeviceIoControl
        self._ioctl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD,
                                C.c_void_p, W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
        self._ioctl.restype = W.BOOL
        self._close = kernel.CloseHandle
        self._close.argtypes, self._close.restype = [W.HANDLE], W.BOOL
        handle = self._create(DEVICE, 0xC0000000, 3, None, 3, 0, None)
        if not handle or handle == _INVALID:
            raise GpioError(f'无法打开已签名 inpoutx64 驱动设备：{C.WinError(C.get_last_error())}')
        self.handle = handle
        try:
            self._map()
        except BaseException as exc:
            _finish(self, exc)
            raise

    def _map(self):
        if self._region == 'gpio':
            base, span = GPIO_BASE, GPIO_SPAN
        else:
            address, length = _BLOCKS[self._region]
            base = address & ~(READ_ALIGN - 1)
            span = (address - base + length + 4095) & ~4095
        request = _Map(length=span, physical=base)
        returned = W.DWORD()
        if not self._ioctl(self.handle, IOCTL_MAP, C.byref(request), C.sizeof(request),
                           C.byref(request), C.sizeof(request), C.byref(returned), None):
            raise GpioError(f'读取 {self._region} 区域失败：{C.WinError(C.get_last_error())}')
        if not request.address or request.address == _INVALID:
            raise GpioError('驱动未返回有效映射。')
        self.section, self._address = request.section, request.address
        if (returned.value != C.sizeof(request) or request.physical != base
                or request.length < span or self._address < 0x10000
                or self._address % 4096 or self._address + span > _INVALID):
            raise GpioError('驱动返回的物理映射范围无效。')

    def read(self, offset):
        if self._region != 'gpio' or type(offset) is not int or offset not in PINS.values():
            raise GpioError('仅允许 GPIO9/40 控制字节。')
        if self._address is None:
            raise GpioError('GPIO 窗口未映射。')
        return C.string_at(self._address + offset, 1)[0]

    def write(self, offset, value):
        if type(value) is not int or not 0x80 <= value <= 0xFF:
            raise GpioError('GPIO 输出值无效。')
        if (self.read(offset) ^ value) & 0x3F:
            raise GpioError('GPIO 控制字节已变化，未写入。')
        C.memmove(self._address + offset, bytes((value,)), 1)

    def read_block(self):
        if self._region not in _BLOCKS or self._address is None:
            raise GpioError('未打开只读遥测区域。')
        address, length = _BLOCKS[self._region]
        start = self._address + (address & (READ_ALIGN - 1))
        data = bytearray(length)
        if self._region == 'gpp9':
            # A byte copy does not guarantee the transaction width required by ECAM.
            # Keep the sparse layout and use the control path's aligned scalar loads.
            if self._address < 0x10000 or start % 4:
                raise GpioError('GPP9 配置窗口地址无效。')
            for offset in _GPP9_DWORDS:
                word = C.c_uint32.from_address(start + offset).value
                data[offset:offset + 4] = word.to_bytes(4, 'little')
                if offset == 0 and word != GPP9_VENDOR_DEVICE:
                    break  # Preserve the bad ID for diagnostics. No further reads.
        else:
            for offset in range(0, length, 4):
                count = min(4, length - offset)
                data[offset:offset + count] = C.string_at(start + offset, count)
        return bytes(data)

    def _gpp9_base(self):
        if self._region != 'gpp9' or self._address is None:
            raise GpioError('未打开 GPP9 只读配置窗口。')
        return int(self._address) + (GPP9_BASE & (READ_ALIGN - 1))

    def _verify_gpp9_identity(self):
        base = self._gpp9_base()
        vd = int(C.c_uint32.from_address(base).value)
        if vd != GPP9_VENDOR_DEVICE:
            raise GpioError(f'GPP9 硬件身份不匹配：0x{vd:08X}。')
        return base

    def read_gpp9_u16(self, offset):
        if type(offset) is not int or offset not in _GPP9_READ16_OFFSETS:
            raise GpioError('GPP9 配置读取偏移不在白名单内。')
        base = self._verify_gpp9_identity()
        value = int(C.c_uint16.from_address(base + offset).value)
        if value == 0xFFFF:
            raise GpioError('GPP9 配置响应无效，已停止操作。')
        return value

    def write_gpp9_u16(self, offset, value):
        if type(offset) is not int or offset not in _GPP9_WRITE16_OFFSETS:
            raise GpioError('仅允许写入 GPP9 CEDR 或 Link Control。')
        if type(value) is not int or not 0 <= value <= 0xFFFF:
            raise GpioError('GPP9 配置写入值无效。')
        base = self._verify_gpp9_identity()
        if offset == GPP9_DEV_STATUS:
            if value != GPP9_CEDR_BIT:
                raise GpioError('仅允许写 0x0001 清除 GPP9 CEDR。')
        elif offset == GPP9_LINK_CONTROL:
            current = int(C.c_uint16.from_address(base + offset).value)
            if (current ^ value) & ~GPP9_LINK_DISABLE_BIT:
                raise GpioError('仅允许修改 GPP9 Link Disable 控制位。')
        C.c_uint16.from_address(base + offset).value = value

    def close(self):
        handle = self.handle
        if not handle:
            return
        address, section = self._address, self.section
        self.handle = self._address = self.section = None
        errors = []
        try:
            if address:
                request = _Map(section=section, address=address)
                returned = W.DWORD()
                if not self._ioctl(handle, IOCTL_UNMAP, C.byref(request), C.sizeof(request),
                                   None, 0, C.byref(returned), None):
                    errors.append(f'解除映射失败 ({C.get_last_error()})')
        except Exception as exc:
            errors.append(str(exc))
        finally:
            try:
                if not self._close(handle):
                    errors.append(f'关闭设备失败 ({C.get_last_error()})')
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise GpioError('；'.join(errors))

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _finish(resource, original):
    try:
        resource.close()
    except Exception as cleanup:
        if original is None:
            raise
        original.add_note('设备清理失败：' + str(cleanup))


def read_physical(address, length):
    """Compatibility adapter. Refuse all but the two exact telemetry requests."""
    if type(address) is not int or type(length) is not int:
        raise GpioError('遥测参数无效。')
    region = next((name for name, pair in _BLOCKS.items() if pair == (address, length)), None)
    if region is None:
        raise GpioError('仅允许完整的 GPP9 或 TPNV 遥测请求。')
    transport = InpOutTransport(region=region)
    try:
        return transport.read_block()
    finally:
        _finish(transport, sys.exception())


def backend_problem():
    """Check the locally installed InpOutx64 driver without opening the device."""
    reason = inpout_problem()
    return reason + '已禁用独显物理断电。' if reason else pci_problem()


def backend_present():
    return not backend_problem()


def open_transport():
    return InpOutTransport()


def open_gpp9_link():
    return InpOutTransport(region='gpp9')


def _decode_link_status(value):
    training = bool(value & 0x0800)
    dllla = bool(value & 0x2000)
    return {
        'raw': value,
        'speed_code': value & 0x0F,
        'width_code': (value >> 4) & 0x3F,
        'link_training': training,
        'dllla': dllla,
        'link_up': dllla and not training,
        'link_down': not dllla and not training,
    }


class Gpp9LinkControl:
    """Strictly whitelisted aligned 16-bit Link Disable and CEDR control for SO6110 GPP9."""

    def __init__(self, transport=None, sleep=time.sleep, clock=time.monotonic):
        self.transport = transport or open_gpp9_link()
        self.sleep = sleep
        self.clock = clock

    def read_state(self):
        dev_status = self.transport.read_gpp9_u16(GPP9_DEV_STATUS)
        link_ctrl = self.transport.read_gpp9_u16(GPP9_LINK_CONTROL)
        link_stat = self.transport.read_gpp9_u16(GPP9_LINK_STATUS)
        slot_ctrl = self.transport.read_gpp9_u16(0x70)
        return {
            'dev_status': dev_status,
            'cedr': bool(dev_status & GPP9_CEDR_BIT),
            'link_control': link_ctrl,
            'link_disable': bool(link_ctrl & GPP9_LINK_DISABLE_BIT),
            'link_status': _decode_link_status(link_stat),
            'slot_control': slot_ctrl,
        }

    def set_link_disable(self, enable):
        before = self.transport.read_gpp9_u16(GPP9_LINK_CONTROL)
        new = (before | GPP9_LINK_DISABLE_BIT) if enable else (before & ~GPP9_LINK_DISABLE_BIT)
        self.transport.write_gpp9_u16(GPP9_LINK_CONTROL, new)
        actual = self.transport.read_gpp9_u16(GPP9_LINK_CONTROL)
        expected = GPP9_LINK_DISABLE_BIT if enable else 0
        if (actual & GPP9_LINK_DISABLE_BIT) != expected:
            raise GpioError(f'GPP9 Link Disable 读回不符：0x{actual:04X}。')
        return {'before': before, 'after': actual, 'link_disable': bool(actual & GPP9_LINK_DISABLE_BIT)}

    def poll_link(self, *, expect_up, timeout=0.5, interval=0.005):
        start = self.clock()
        deadline = start + timeout
        samples = 0
        while True:
            raw = self.transport.read_gpp9_u16(GPP9_LINK_STATUS)
            samples += 1
            status = _decode_link_status(raw)
            reached = status['link_up'] if expect_up else status['link_down']
            now = self.clock()
            remaining = deadline - now
            if reached or remaining <= 1e-9 or interval <= 0:
                return {
                    'expect_up': bool(expect_up),
                    'reached': reached,
                    'timed_out': not reached,
                    'elapsed_ms': round((now - start) * 1000, 2),
                    'samples': samples,
                    'link_status': status,
                }
            self.sleep(min(interval, remaining))

    def clear_cedr(self):
        before = self.transport.read_gpp9_u16(GPP9_DEV_STATUS)
        if not (before & GPP9_CEDR_BIT):
            return {'before': before, 'after': before, 'was_set': False,
                    'cleared': True, 'reasserted': False}
        self.transport.write_gpp9_u16(GPP9_DEV_STATUS, GPP9_CEDR_BIT)
        self.sleep(0.001)
        after = self.transport.read_gpp9_u16(GPP9_DEV_STATUS)
        reasserted = bool(after & GPP9_CEDR_BIT)
        return {'before': before, 'after': after, 'was_set': True,
                'cleared': not reasserted, 'reasserted': reasserted}

    def disable_link(self, timeout=0.5):
        before = self.read_state()
        write = (self.set_link_disable(True) if not before['link_disable']
                 else {'before': before['link_control'], 'after': before['link_control'],
                       'link_disable': True, 'already_disabled': True})
        poll_down = self.poll_link(expect_up=False, timeout=timeout)
        return {'before': before, 'write': write, 'poll_down': poll_down}

    def enable_link(self, timeout=0.5, expected_width=8, retry_degraded=True):
        before = self.read_state()
        release = (self.set_link_disable(False) if before['link_disable']
                   else {'before': before['link_control'], 'after': before['link_control'],
                         'link_disable': False, 'already_enabled': True})
        poll_up = self.poll_link(expect_up=True, timeout=timeout)
        result = {'before': before, 'release': release, 'poll_up': poll_up}
        width = (poll_up.get('link_status') or {}).get('width_code') or 0
        if (retry_degraded and poll_up.get('reached')
                and expected_width and 0 < width < expected_width):
            retry_disable = self.set_link_disable(True)
            retry_down = self.poll_link(expect_up=False, timeout=timeout)
            if not retry_down['reached']:
                # Undo our disable, but never count a failed retry as successful.
                self.set_link_disable(False)
                raise GpioError('GPP9 降宽重试断链超时，已撤销本轮禁用。')
            self.sleep(0.02)
            retry_release = self.set_link_disable(False)
            retry_up = self.poll_link(expect_up=True, timeout=timeout)
            result['width_retry'] = {
                'initial_width': width,
                'expected_width': expected_width,
                'disable': retry_disable,
                'poll_down': retry_down,
                'release': retry_release,
                'poll_up': retry_up,
            }
        if not result.get('width_retry', result)['poll_up']['reached']:
            result['after'] = self.read_state()
            return result
        cedr_clear = self.clear_cedr()
        result['cedr_clear'] = cedr_clear
        if cedr_clear.get('was_set') and cedr_clear.get('reasserted'):
            result['cedr_warning'] = 'GPP9 可纠正错误位（CEDR）清零后再次置位，请关注链路稳定性。'
        result['after'] = self.read_state()
        return result

    def close(self):
        self.transport.close()

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        _finish(self, exc)


class InpOutGpio:
    def __init__(self, transport=None, sleep=time.sleep):
        self.transport = transport or open_transport()
        self.sleep = sleep

    def _offset(self, pin):
        if pin not in PINS:
            raise GpioError(f'只允许 GPIO9/GPIO40，收到 {pin!r}。')
        return PINS[pin]

    def read(self):
        return {pin: self.transport.read(offset) for pin, offset in PINS.items()}

    def write(self, pin, high):
        offset = self._offset(pin)
        old = self.transport.read(offset)
        new = (old & 0x3F) | (HIGH if high else LOW)
        self.transport.write(offset, new)
        actual = self.transport.read(offset)
        if actual == 0xFF or actual & 0xC1 != _expected(high):
            raise GpioError(f'GPIO{pin} 写入未生效或引脚回读不符：0x{actual:02X}。')
        return actual

    def _settle(self, high):
        """Detect an immediate firmware/device reassertion; never fight it."""
        checks, elapsed = [], 0
        expected = _expected(high)
        for delay in (0.25, 0.75):
            self.sleep(delay)
            elapsed += delay
            values = self.read()
            checks.append({'after_seconds': elapsed, 'values': values})
            if any(values[pin] == 0xFF or (values[pin] & 0xC1) != expected for pin in PINS):
                state = '高' if high else '低'
                raise GpioError(f'GPIO 未保持{state}电平；{elapsed:g} 秒后 '
                    f'GPIO9=0x{values[9]:02X}，GPIO40=0x{values[40]:02X}。'
                    '未重复争写，请检查端口/音频及固件电源请求。', {'readbacks': checks})
        return checks

    def cut(self):
        before = self.read()
        if all((before[pin] & 0xC1) == _expected(False) for pin in PINS):
            return {'before': before, 'after': before, 'already_low': True,
                    'sequence': 'already low; no writes', 'readbacks': self._settle(False)}
        if any(pin_state(v) != 'high' for v in before.values()):
            raise GpioError('关电前 GPIO 状态不一致，未写入。')
        self.write(40, False)
        self.sleep(0.001)
        self.write(9, False)
        self.sleep(0.100)
        after = self.read()
        if any((after[pin] & 0xC1) != _expected(False) for pin in PINS):
            raise GpioError(f'关电读回失败：GPIO9=0x{after[9]:02X}，GPIO40=0x{after[40]:02X}。')
        return {'before': before, 'after': after,
                'sequence': 'GPIO40 low; 1 ms; GPIO9 low; 100 ms',
                'readbacks': self._settle(False)}

    def restore(self):
        before = self.read()
        if all(pin_state(before[pin]) == 'high' for pin in PINS):
            return {'before': before, 'after': before, 'already_high': True,
                    'sequence': 'already high; no reset or writes', 'readbacks': []}
        if any(pin_state(v) != 'low' for v in before.values()):
            raise GpioError('上电前 GPIO 状态不一致，未执行复位。')
        self.write(40, False)
        self.sleep(0.001)
        self.write(9, True)
        self.sleep(0.007)
        self.write(40, True)
        self.sleep(0.100)
        after = self.read()
        if any(pin_state(after[pin]) != 'high' for pin in PINS):
            raise GpioError(f'上电读回失败：GPIO9=0x{after[9]:02X}，GPIO40=0x{after[40]:02X}。')
        return {'before': before, 'after': after,
                'sequence': 'GPIO40 low; 1 ms; GPIO9 high; 7 ms; GPIO40 high; 100 ms',
                'readbacks': self._settle(True)}

    def snapshot(self):
        values = self.read()
        info = driver_info()
        return {'available': True, 'gpio9': values[9], 'gpio40': values[40],
                'gpio9_state': decode(values[9]), 'gpio40_state': decode(values[40]),
                'driver': info}

    def close(self):
        self.transport.close()

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        _finish(self, exc)


def snapshot():
    if not supported():
        return {'available': False, 'error': UNSUPPORTED}
    try:
        with InpOutGpio() as gpio:
            return gpio.snapshot()
    except Exception as exc:
        return {'available': False, 'error': str(exc), 'driver': driver_info()}


def _main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='SO6110 GPIO40/9 read-only status')
    parser.add_argument('action', choices=('read',))
    parser.parse_args(argv)
    print(json.dumps(snapshot(), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    _main(sys.argv[1:])

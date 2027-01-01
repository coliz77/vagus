"""SO6110 2.02 GPU MODE callback transport, restricted to the OEM mode command.

Provenance: Setup RVAs 10BFC (query 0A), 10974 (C0/one byte), 10714/10758
(bounded ready waits), and 4486/44B0 (mode masks). No GPIO or PCI writes.
InpOut ABI: https://github.com/ellysh/InpOut32/blob/master/driver/hwinterfacedrv.c
"""
import ctypes as C
from ctypes import wintypes as W
import struct
import time

import gpio_signed

class PortTransport:
    def __init__(self):
        problem = gpio_signed.inpout_problem()
        if problem:
            raise RuntimeError(problem + '无法切换显示模式。')
        api = C.WinDLL('kernel32', use_last_error=True)
        api.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, W.HANDLE]
        api.CreateFileW.restype = W.HANDLE
        api.DeviceIoControl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p,
                                       W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
        api.DeviceIoControl.restype = W.BOOL
        api.CloseHandle.argtypes, api.CloseHandle.restype = [W.HANDLE], W.BOOL
        self.api = api
        self.handle = api.CreateFileW(gpio_signed.DEVICE, 0xC0000000, 3, None, 3, 0, None)
        if self.handle in (None, C.c_void_p(-1).value):
            self.handle = None
            raise C.WinError(C.get_last_error())

    def _call(self, address, value=None):
        if address not in (0x300, 0x301, 0x302, 0x303):
            raise ValueError('Unsupported board port')
        data = struct.pack('<H', address) + (bytes([value]) if value is not None else b'')
        buf = C.create_string_buffer(16)
        C.memmove(buf, data, len(data))
        returned = W.DWORD()
        code = 0x9C402004 if value is None else 0x9C402008
        if not self.api.DeviceIoControl(self.handle, code, buf, len(data), buf, len(buf), C.byref(returned), None):
            raise C.WinError(C.get_last_error())
        if value is None and returned.value != 1:
            raise RuntimeError('板级显示状态读取长度异常。')
        return buf.raw[0]

    def read(self, address):
        return self._call(address)

    def write(self, address, value):
        self._call(address, value)

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            if not self.api.CloseHandle(handle):
                raise C.WinError(C.get_last_error())


class BoardMode:
    def __init__(self, transport=None, sleep=time.sleep, clock=time.monotonic):
        self.io = transport or PortTransport()
        self.sleep, self.clock = sleep, clock

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        gpio_signed._finish(self.io, exc)

    def _get(self, base, selector):
        self.io.write(base, selector)
        return self.io.read(base + 1)

    def _set(self, base, selector, value):
        self.io.write(base, selector)
        self.io.write(base + 1, value)

    def _wait(self, base, selector, mask=255):
        deadline = self.clock() + 0.5
        for _ in range(500):
            if self._get(base, selector) & mask == 0:
                return
            if self.clock() >= deadline:
                break
            self.sleep(0.001)
        raise RuntimeError('板级显示模式命令超时，未确认切换。')

    def read(self):
        self._wait(0x302, 0x19, 1)
        self._wait(0x302, 0x12)
        self._set(0x302, 0x30, 0x0A)
        self._set(0x302, 0x12, 0x10)
        self._wait(0x302, 0x12)
        value = self._get(0x302, 0x32)
        if value in (0, 255) or value & 3 not in (1, 2):
            raise RuntimeError('板级 GPU 模式返回值无法识别，未执行模式写入。')
        return value

    @staticmethod
    def target(before, dedicated):
        return (before & (0x81 if dedicated else 0x82)) | (1 if dedicated else 2)

    def write(self, value):
        if not 0 <= value <= 255 or value & 3 not in (1, 2):
            raise ValueError('Unsupported GPU mode byte')
        self._wait(0x300, 0x93)
        for selector in (0x94, 0x91, 0x92, 0x90):
            self._set(0x300, selector, 0)
        for selector, data in ((0x91, 0xC0), (0x92, 1), (0xA0, value), (0x93, 0xA1)):
            self._set(0x300, selector, data)
        self._wait(0x300, 0x93)
        if self._get(0x300, 0x94) != 0x80:
            raise RuntimeError('原厂显示模式命令返回失败。')
        # The OEM callback checks acknowledgement only. Query 0A describes the
        # running mode and may retain the old value until the required reboot.
        return {'accepted': True, 'requested': value}

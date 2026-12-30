"""Small, model-specific Windows HID transport; no kernel driver is installed.

Protocol/discovery adapted from OpenSynapse 1.5.3's RazerFeatureReport,
RazerFeatureTransport and WindowsHidDiscovery (MIT License).
Copyright (c) 2026 OpenSynapse contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
import atexit
import ctypes as C
from ctypes import wintypes as W
import threading
import time

import blade_models
import gpu_profiles


REPORT_LENGTH = 91
_INVALID = C.c_void_p(-1).value
_IDENTITY = {"vendor_id": 0x1532, "product_id": 0x02C6,
             "usage_page": 1, "usage": 2, "feature_report_length": 91}


class HidError(RuntimeError):
    pass


class _Guid(C.Structure):
    _fields_ = [("bytes", C.c_ubyte * 16)]


class _Interface(C.Structure):
    _fields_ = [("size", W.DWORD), ("guid", _Guid), ("flags", W.DWORD),
                ("reserved", C.c_size_t)]


class _Attributes(C.Structure):
    _fields_ = [("size", W.ULONG), ("vendor", W.USHORT),
                ("product", W.USHORT), ("version", W.USHORT)]


class _Caps(C.Structure):
    _fields_ = [("usage", W.USHORT), ("usage_page", W.USHORT),
                ("input_length", W.USHORT), ("output_length", W.USHORT),
                ("feature_length", W.USHORT), ("reserved", W.USHORT * 17)] + [
                    (name, W.USHORT) for name in
                    ("link_nodes", "input_buttons", "input_values", "input_indices",
                     "output_buttons", "output_values", "output_indices",
                     "feature_buttons", "feature_values", "feature_indices")]


class _Native:
    def __init__(self):
        setup = C.WinDLL("setupapi", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        hid = C.WinDLL("hid", use_last_error=True)
        self._guid = hid.HidD_GetHidGuid
        self._guid.argtypes, self._guid.restype = [C.POINTER(_Guid)], None
        self._devices = setup.SetupDiGetClassDevsW
        self._devices.argtypes = [C.POINTER(_Guid), W.LPCWSTR, W.HWND, W.DWORD]
        self._devices.restype = W.HANDLE
        self._enum = setup.SetupDiEnumDeviceInterfaces
        self._enum.argtypes = [W.HANDLE, C.c_void_p, C.POINTER(_Guid), W.DWORD,
                              C.POINTER(_Interface)]
        self._enum.restype = W.BOOL
        self._detail = setup.SetupDiGetDeviceInterfaceDetailW
        self._detail.argtypes = [W.HANDLE, C.POINTER(_Interface), C.c_void_p,
                                W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
        self._detail.restype = W.BOOL
        self._destroy = setup.SetupDiDestroyDeviceInfoList
        self._destroy.argtypes, self._destroy.restype = [W.HANDLE], W.BOOL
        self._open = kernel.CreateFileW
        self._open.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                              W.DWORD, W.DWORD, W.HANDLE]
        self._open.restype = W.HANDLE
        self._close = kernel.CloseHandle
        self._close.argtypes, self._close.restype = [W.HANDLE], W.BOOL
        self._attributes = hid.HidD_GetAttributes
        self._attributes.argtypes = [W.HANDLE, C.POINTER(_Attributes)]
        self._attributes.restype = C.c_ubyte
        self._preparsed = hid.HidD_GetPreparsedData
        self._preparsed.argtypes = [W.HANDLE, C.POINTER(C.c_void_p)]
        self._preparsed.restype = C.c_ubyte
        self._free = hid.HidD_FreePreparsedData
        self._free.argtypes, self._free.restype = [C.c_void_p], C.c_ubyte
        self._caps = hid.HidP_GetCaps
        self._caps.argtypes = [C.c_void_p, C.POINTER(_Caps)]
        self._caps.restype = C.c_int32
        self._set = hid.HidD_SetFeature
        self._get = hid.HidD_GetFeature
        for function in (self._set, self._get):
            function.argtypes, function.restype = [W.HANDLE, C.c_void_p, W.ULONG], C.c_ubyte

    def paths(self):
        guid = _Guid()
        self._guid(C.byref(guid))
        devices = self._devices(C.byref(guid), None, None, 0x12)
        if devices == _INVALID:
            raise C.WinError(C.get_last_error())
        paths = []
        try:
            for index in range(1024):
                item = _Interface()
                item.size = C.sizeof(item)
                if not self._enum(devices, None, C.byref(guid), index, C.byref(item)):
                    error = C.get_last_error()
                    if error == 259:
                        return paths
                    raise C.WinError(error)
                size = W.DWORD()
                self._detail(devices, C.byref(item), None, 0, C.byref(size), None)
                if C.get_last_error() != 122 or not 6 <= size.value <= 65536:
                    raise OSError("Invalid HID interface detail size")
                detail = C.create_string_buffer(size.value)
                C.cast(detail, C.POINTER(W.DWORD)).contents.value = (
                    8 if C.sizeof(C.c_void_p) == 8 else 6)
                if not self._detail(devices, C.byref(item), detail, size,
                                    C.byref(size), None):
                    raise C.WinError(C.get_last_error())
                path = C.wstring_at(C.addressof(detail) + 4)
                if "vid_1532&" in path.lower():
                    paths.append(path)
            raise OSError("Too many HID interfaces")
        finally:
            self._destroy(devices)

    def open(self, path, write=False):
        handle = self._open(path, 0x40000000 if write else 0, 3, None, 3, 0, None)
        if handle == _INVALID:
            raise C.WinError(C.get_last_error())
        return handle

    def close(self, handle):
        self._close(handle)

    def metadata(self, handle):
        attributes = _Attributes()
        attributes.size = C.sizeof(attributes)
        if not self._attributes(handle, C.byref(attributes)):
            raise C.WinError(C.get_last_error())
        preparsed = C.c_void_p()
        if not self._preparsed(handle, C.byref(preparsed)):
            raise C.WinError(C.get_last_error())
        try:
            caps = _Caps()
            if self._caps(preparsed, C.byref(caps)) < 0:
                raise OSError("Cannot read HID capabilities")
            return {"vendor_id": attributes.vendor, "product_id": attributes.product,
                    "usage_page": caps.usage_page, "usage": caps.usage,
                    "feature_report_length": caps.feature_length}
        finally:
            self._free(preparsed)

    def set_feature(self, handle, request):
        buffer = C.create_string_buffer(request, len(request))
        if not self._set(handle, buffer, len(request)):
            raise C.WinError(C.get_last_error())

    def get_feature(self, handle):
        buffer = C.create_string_buffer(REPORT_LENGTH)
        if not self._get(handle, buffer, REPORT_LENGTH):
            raise C.WinError(C.get_last_error())
        return buffer.raw


def _matches_device(metadata):
    return all(metadata.get(key) == value for key, value in _IDENTITY.items())


def _crc(report):
    result = 0
    for value in report[3:89]:
        result ^= value
    return result


def _request(command_class, command_id, arguments, data_size, transaction_id):
    for value in (command_class, command_id, transaction_id):
        if type(value) is not int or not 0 <= value <= 255:
            raise ValueError("Command and transaction identifiers must be bytes")
    if not isinstance(arguments, bytes):
        raise ValueError("Arguments must be bytes")
    if data_size is None:
        data_size = len(arguments)
    if type(data_size) is not int or not len(arguments) <= data_size <= 80:
        raise ValueError("HID arguments must fit the declared size (0..80)")
    report = bytearray(REPORT_LENGTH)
    report[2], report[6:9] = transaction_id, bytes((data_size, command_class, command_id))
    report[9:9 + len(arguments)] = arguments
    report[89] = _crc(report)
    return bytes(report)


def _valid_response(request, response, allow_remaining_mismatch, allow_variable_size=False):
    return (isinstance(response, bytes) and len(response) == REPORT_LENGTH and
            response[0] == 0 and response[2] == request[2] and
            (allow_remaining_mismatch or response[3:5] == request[3:5]) and
            response[7:9] == request[7:9] and
            (response[6] <= request[6] if allow_variable_size else response[6] == request[6]) and
            response[89] == _crc(response))


class _Transport:
    def __init__(self, api=None, sleep=time.sleep, identity=None, label=None, smbios_provider=None):
        self.api, self.sleep = api, sleep
        self._identity_explicit = identity is not None
        self.identity = dict(_IDENTITY if identity is None else identity)
        self.smbios_provider = smbios_provider
        self.label = label or 'Blade 16 原厂控制端点（1532:02C6）'
        self.handle, self.device = None, None
        self._active_meta = None
        self.lock = threading.Lock()

    def _native(self):
        if self.api is None:
            self.api = _Native()
        return self.api

    def _read_smbios(self):
        if callable(self.smbios_provider):
            return self.smbios_provider()
        try:
            return gpu_profiles.read_smbios()
        except Exception:
            return None

    def _close(self):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.device = None
            self.api.close(handle)

    def close(self):
        with self.lock:
            self._close()

    def _discover(self, cooling_pad=False):
        api = self._native()
        devices = []
        smbios = None if (cooling_pad or self._identity_explicit) else self._read_smbios()
        for path in api.paths():
            handle = None
            try:
                handle = api.open(path)
                metadata = api.metadata(handle)
                if cooling_pad:
                    matches = (metadata.get("vendor_id") == blade_models.RAZER_VID
                               and metadata.get("product_id") == blade_models.COOLING_PAD_PID
                               and metadata.get("feature_report_length") == REPORT_LENGTH)
                    extra = {}
                elif self._identity_explicit:
                    matches = all(metadata.get(k) == v for k, v in self.identity.items())
                    extra = {}
                else:
                    matched = blade_models.match_hid_metadata(metadata, smbios=smbios)
                    matches = matched is not None
                    extra = ({
                        "model_id": matched["model_id"],
                        "display_name": matched["display_name"],
                        "display_label": matched["display_label"],
                        "device_id": matched["device_id"],
                        "verified": bool(matched["verified"]),
                    } if matched else {})
                if matches:
                    devices.append(dict(metadata, path=path, **extra))
            except OSError:
                continue
            finally:
                if handle is not None:
                    api.close(handle)
        return devices

    def discovery(self):
        with self.lock:
            return self._discover()

    def active_device(self):
        """Return detected Blade HID identity summary without sending feature reports."""
        with self.lock:
            dev = self.device
            if dev is None:
                try:
                    found = self._discover()
                    if len(found) == 1:
                        dev = found[0]
                except OSError:
                    dev = None
            if dev and dev.get("device_id"):
                self._active_meta = {
                    "device_id": dev["device_id"],
                    "display_label": dev.get("display_label") or self.label,
                    "display_name": dev.get("display_name") or "Razer Blade 16",
                    "model_id": dev.get("model_id"),
                    "verified": bool(dev.get("verified", False)),
                    "vendor_id": dev.get("vendor_id"),
                    "product_id": dev.get("product_id"),
                    "detected": True,
                }
                return dict(self._active_meta)
            if self._active_meta is not None:
                return dict(self._active_meta, detected=False)
            return {
                "device_id": "1532:02C6",
                "display_label": "Razer Blade 16 · 1532:02C6",
                "display_name": "Razer Blade 16",
                "model_id": "blade16_2025",
                "verified": True,
                "vendor_id": blade_models.RAZER_VID,
                "product_id": 0x02C6,
                "detected": False,
            }

    def cooling_pad_connected(self):
        """OpenSynapse's HyperBoost gate: metadata only, no pad commands."""
        with self.lock:
            try:
                return bool(self._discover(cooling_pad=True))
            except OSError:
                return False

    def _connect(self):
        devices = self._discover()
        if len(devices) != 1:
            raise HidError(f'未找到唯一的 {self.label}；请确认设备已连接，退出雷云或 OpenSynapse 后重试。')
        device = devices[0]
        handle = self.api.open(device["path"], write=True)
        try:
            metadata = self.api.metadata(handle)
            check_keys = ("vendor_id", "product_id", "usage_page", "usage", "feature_report_length")
            expected = self.identity if self._identity_explicit else {k: device.get(k) for k in check_keys}
            if not all(metadata.get(k) == v for k, v in expected.items()):
                raise HidError("设备身份在连接时发生变化，已取消操作。")
        except Exception:
            self.api.close(handle)
            raise
        if not self._identity_explicit and device.get("device_id"):
            self.label = f"{device.get('display_name', 'Blade 16')} 原厂控制端点（{device['device_id']}）"
        self.handle, self.device = handle, device

    def query(self, command_class, command_id, arguments=b"", data_size=None,
              transaction_id=0x1F, wait_ms=2, allow_remaining_mismatch=False,
              allow_variable_size=False):
        request = _request(command_class, command_id, arguments, data_size, transaction_id)
        if type(wait_ms) not in (int, float) or not 0 <= wait_ms <= 1000:
            raise ValueError("Device wait must be 0..1000 milliseconds")
        with self.lock:
            try:
                if self.handle is None:
                    self._connect()
                # Send only once. A failed/mismatched reply does not establish that
                # the write failed; repeating a command could apply it twice.
                self.api.set_feature(self.handle, request)
                self.sleep(wait_ms / 1000)
                message = "设备回复不匹配或校验失败"
                for attempt in range(5):
                    response = self.api.get_feature(self.handle)
                    if _valid_response(request, response, allow_remaining_mismatch, allow_variable_size):
                        status = response[1]
                        if status == 2:
                            return response
                        if status == 5:
                            raise HidError("当前固件不支持此原厂控制命令。")
                        if status == 3:
                            raise HidError("原厂控制器拒绝了请求；请刷新当前设置后重试。")
                        message = ({1: "原厂控制器忙", 4: "原厂控制器响应超时"}
                                   .get(status, f"原厂控制器返回状态 0x{status:02X}"))
                    if attempt != 4:
                        self.sleep(0.01)
                raise HidError(message + "；请退出雷云或 OpenSynapse 后重试。")
            except OSError as error:
                self._close()
                raise HidError(f"无法访问原厂控制器：{error}。请退出雷云或 OpenSynapse 后重试。") from error


_transport = _Transport()
atexit.register(_transport.close)


def query(command_class, command_id, arguments=b"", data_size=None,
          transaction_id=0x1F, wait_ms=2, allow_remaining_mismatch=False):
    """Send one model-specific request and return the checked 91-byte reply."""
    return _transport.query(command_class, command_id, arguments, data_size,
                            transaction_id, wait_ms, allow_remaining_mismatch)


def discovery():
    """Enumerate exact matching endpoints without sending a feature report."""
    return _transport.discovery()


def active_device():
    """Return active/discovered Blade device metadata without sending feature reports."""
    return _transport.active_device()


def close():
    _transport.close()


def cooling_pad_connected():
    return _transport.cooling_pad_connected()

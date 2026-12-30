"""Read a single absolute-unit system battery through native query-only IOCTLs."""
import atexit
import ctypes as C
from ctypes import wintypes as W
import threading
import time
import uuid


_INVALID = C.c_void_p(-1).value
_QUERY_TAG, _QUERY_INFO, _QUERY_STATUS = 0x294040, 0x294044, 0x29404C
_UNKNOWN = 0xFFFFFFFF


class _Guid(C.Structure):
    _fields_ = [("bytes", C.c_ubyte * 16)]


class _Interface(C.Structure):
    _fields_ = [("size", W.DWORD), ("guid", _Guid), ("flags", W.DWORD),
                ("reserved", C.c_size_t)]


class _Wait(C.Structure):
    _fields_ = [(name, W.ULONG) for name in
                ("tag", "timeout", "state", "low", "high")]


class _Status(C.Structure):
    _fields_ = [("state", W.ULONG), ("capacity", W.ULONG),
                ("voltage", W.ULONG), ("rate", C.c_int32)]


class _InfoQuery(C.Structure):
    _fields_ = [("tag", W.ULONG), ("level", C.c_int32), ("rate", W.ULONG)]


class _Info(C.Structure):
    _fields_ = [("capabilities", W.ULONG), ("technology", W.BYTE),
                ("reserved", W.BYTE * 3), ("chemistry", W.BYTE * 4)] + [
                    (name, W.ULONG) for name in
                    ("designed", "full", "alert1", "alert2", "bias", "cycles")]


class _Native:
    def __init__(self):
        setup = C.WinDLL("setupapi", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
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
        self._ioctl = kernel.DeviceIoControl
        self._ioctl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD,
                                C.c_void_p, W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
        self._ioctl.restype = W.BOOL

    def paths(self):
        guid = _Guid((C.c_ubyte * 16).from_buffer_copy(
            uuid.UUID("72631e54-78a4-11d0-bcf7-00aa00b7b32a").bytes_le))
        devices = self._devices(C.byref(guid), None, None, 0x12)
        if devices == _INVALID:
            raise C.WinError(C.get_last_error())
        paths = []
        try:
            for index in range(100):
                item = _Interface()
                item.size = C.sizeof(item)
                if not self._enum(devices, None, C.byref(guid), index, C.byref(item)):
                    error = C.get_last_error()
                    if error == 259:
                        return paths
                    raise C.WinError(error)
                size = W.DWORD()
                self._detail(devices, C.byref(item), None, 0, C.byref(size), None)
                if C.get_last_error() != 122 or size.value < 6:
                    raise C.WinError(C.get_last_error())
                detail = C.create_string_buffer(size.value)
                C.cast(detail, C.POINTER(W.DWORD)).contents.value = (
                    8 if C.sizeof(C.c_void_p) == 8 else 6)
                if not self._detail(devices, C.byref(item), detail, size,
                                    C.byref(size), None):
                    raise C.WinError(C.get_last_error())
                paths.append(C.wstring_at(C.addressof(detail) + 4))
            raise RuntimeError("Too many battery interfaces")
        finally:
            self._destroy(devices)

    def open(self, path):
        handle = self._open(path, 0x80000000, 3, None, 3, 0, None)
        if handle == _INVALID:
            raise C.WinError(C.get_last_error())
        return handle

    def close(self, handle):
        self._close(handle)

    def _query(self, handle, code, request, output):
        returned = W.DWORD()
        if not self._ioctl(handle, code, C.byref(request), C.sizeof(request),
                           C.byref(output), C.sizeof(output), C.byref(returned), None):
            raise C.WinError(C.get_last_error())
        if returned.value != C.sizeof(output):
            raise RuntimeError("Incomplete battery query result")
        return output

    def tag(self, handle):
        return self._query(handle, _QUERY_TAG, W.ULONG(0), W.ULONG()).value

    def info(self, handle, tag):
        return self._query(handle, _QUERY_INFO, _InfoQuery(tag, 0, 0), _Info())

    def status(self, handle, tag):
        # Timeout=0 returns current information without waiting for conditions.
        return self._query(handle, _QUERY_STATUS, _Wait(tag, 0, 0, 0, 0), _Status())


class _Reader:
    def __init__(self, api=None, clock=time.monotonic):
        self.api, self.clock = api, clock
        self.handle, self.tag, self.full = None, 0, None
        self.designed, self.cycles = None, None
        self.retry_at = 0
        self.lock = threading.Lock()

    def _close(self):
        if self.handle is not None:
            handle = self.handle
            self.handle = None
            self.tag, self.full = 0, None
            self.designed, self.cycles = None, None
            self.api.close(handle)

    @staticmethod
    def _usable(info):
        return bool(info.capabilities & 0x80000000) and not (
            info.capabilities & 0x60000000)

    def _remember(self, tag, info):
        if not tag or not self._usable(info):
            raise RuntimeError("Battery is not an absolute-unit system battery")
        self.tag = tag
        self.full = None if info.full == _UNKNOWN else int(info.full)
        self.designed = None if info.designed in (0, _UNKNOWN) else int(info.designed)
        self.cycles = None if info.cycles in (0, _UNKNOWN) else int(info.cycles)

    def close(self):
        with self.lock:
            self._close()

    def _connect(self):
        if self.api is None:
            self.api = _Native()
        handles, candidates = [], []
        selected = None
        try:
            for path in self.api.paths():
                handle = self.api.open(path)
                handles.append(handle)
                tag = self.api.tag(handle)
                if not tag:
                    continue
                info = self.api.info(handle, tag)
                if info.capabilities & 0x80000000:
                    candidates.append((handle, tag, info))
            if len(candidates) != 1 or not self._usable(candidates[0][2]):
                return False
            handle, tag, info = candidates[0]
            self._remember(tag, info)
            selected = handle
            self.handle = selected
            return True
        finally:
            for handle in handles:
                if handle != selected:
                    self.api.close(handle)

    def _status(self):
        try:
            return self.api.status(self.handle, self.tag)
        except OSError:
            # Tags change when a battery is replaced. Keep the fast path to one
            # status IOCTL; refresh static information only after a stale tag.
            tag = self.api.tag(self.handle)
            if not tag or tag == self.tag:
                raise
            self._remember(tag, self.api.info(self.handle, tag))
            return self.api.status(self.handle, self.tag)

    def read(self):
        with self.lock:
            if self.handle is None and self.clock() < self.retry_at:
                return None
            try:
                if self.handle is None and not self._connect():
                    self.retry_at = self.clock() + 10
                    return None
                status = self._status()
                raw_rate = int(status.rate) & 0xFFFFFFFF
                rate = C.c_int32(raw_rate).value
                if rate == -0x80000000:
                    return None
                ac = bool(status.state & 1)
                discharging = bool(status.state & 2)
                charging = bool(status.state & 4)
                discharge = -rate if discharging and not charging and not ac and rate < 0 else None
                return {"state": "OK", "ac_online": ac, "battery_present": True,
                        "charging": charging, "discharging": discharging,
                        "rate_raw_u32": raw_rate, "rate_mw": rate,
                        "whole_system_discharge_mw": discharge,
                        "max_capacity_mwh": self.full,
                        "design_capacity_mwh": self.designed,
                        "cycle_count": self.cycles,
                        "health_percent": (round(self.full * 100 / self.designed, 1)
                                           if self.designed and self.full else None),
                        "remaining_capacity_mwh": (None if status.capacity == _UNKNOWN
                                                   else int(status.capacity)),
                        "estimated_seconds": None, "source": "battery-device",
                        "note": "Whole-system battery rate from native battery-device query."}
            except Exception:
                self._close()
                self.retry_at = self.clock() + 10
                return None


_reader = _Reader()
atexit.register(_reader.close)


def read():
    """Return the normal battery dictionary, or None for aggregate fallback."""
    return _reader.read()

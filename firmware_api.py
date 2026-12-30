"""Windows API binding only; importing does not access firmware."""
import ctypes as C
from ctypes import wintypes as W

class Firmware:
    def __init__(self):
        self.kernel = C.WinDLL('kernel32', use_last_error=True)
        self.advapi = C.WinDLL('advapi32', use_last_error=True)
        self.token = W.HANDLE()
        self.changed = False
        class LUID(C.Structure):
            _fields_ = [('LowPart', W.DWORD), ('HighPart', W.LONG)]
        class LA(C.Structure):
            _fields_ = [('Luid', LUID), ('Attributes', W.DWORD)]
        class TP(C.Structure):
            _fields_ = [('PrivilegeCount', W.DWORD), ('Privileges', LA * 1)]
        self.TP = TP
        self.previous = TP()
        k, a = self.kernel, self.advapi
        k.GetCurrentProcess.argtypes = []; k.GetCurrentProcess.restype = W.HANDLE
        k.CloseHandle.argtypes = [W.HANDLE]; k.CloseHandle.restype = W.BOOL
        a.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
        a.OpenProcessToken.restype = W.BOOL
        a.LookupPrivilegeValueW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.POINTER(LUID)]
        a.LookupPrivilegeValueW.restype = W.BOOL
        a.AdjustTokenPrivileges.argtypes = [W.HANDLE, W.BOOL, C.POINTER(TP), W.DWORD, C.POINTER(TP), C.POINTER(W.DWORD)]
        a.AdjustTokenPrivileges.restype = W.BOOL
        self.get = k.GetFirmwareEnvironmentVariableExW
        self.get.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPVOID, W.DWORD, C.POINTER(W.DWORD)]
        self.get.restype = W.DWORD
        self.set = k.SetFirmwareEnvironmentVariableExW
        self.set.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPVOID, W.DWORD, W.DWORD]
        self.set.restype = W.BOOL

    def __enter__(self):
        try:
            if not self.advapi.OpenProcessToken(self.kernel.GetCurrentProcess(), 0x28, C.byref(self.token)):
                raise C.WinError(C.get_last_error())
            requested = self.TP()
            requested.PrivilegeCount = 1
            requested.Privileges[0].Attributes = 2
            if not self.advapi.LookupPrivilegeValueW(None, 'SeSystemEnvironmentPrivilege', C.byref(requested.Privileges[0].Luid)):
                raise C.WinError(C.get_last_error())
            returned = W.DWORD()
            C.set_last_error(0)
            ok = self.advapi.AdjustTokenPrivileges(self.token, False, C.byref(requested), C.sizeof(self.previous), C.byref(self.previous), C.byref(returned))
            error = C.get_last_error()
            self.changed = bool(ok)
            if not ok or error:
                raise C.WinError(error)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.changed:
            self.advapi.AdjustTokenPrivileges(self.token, False, C.byref(self.previous), 0, None, None)
        if self.token:
            self.kernel.CloseHandle(self.token)

    def read(self, name, guid):
        buf = C.create_string_buffer(65536)
        attrs = W.DWORD()
        C.set_last_error(0)
        count = self.get(name, guid, buf, len(buf), C.byref(attrs))
        return (buf.raw[:count], attrs.value, 0) if count else (None, None, C.get_last_error())

    def write(self, name, guid, data, attrs):
        buf = None if data is None else C.create_string_buffer(data, len(data))
        C.set_last_error(0)
        ok = bool(self.set(name, guid, buf, 0 if data is None else len(data), attrs))
        return ok, 0 if ok else C.get_last_error()

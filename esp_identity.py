"""Read mounted GPT identity using one read-only Windows disk query."""
import ctypes as C
from ctypes import wintypes as W
import re
import struct
import sys
import uuid

ESP_TYPE = uuid.UUID('c12a7328-f81f-11d2-ba4b-00a0c93ec93b')
PARTITION_INFO_SIZE = 144


def parse_partition_info(raw):
    if len(raw) < PARTITION_INFO_SIZE:
        raise RuntimeError('Truncated PARTITION_INFORMATION_EX response')
    if struct.unpack_from('<I', raw)[0] != 1:
        raise RuntimeError('Mounted volume is not a GPT partition')
    start, length, number = struct.unpack_from('<qqI', raw, 8)
    if start < 0 or length <= 0 or number == 0:
        raise RuntimeError('Invalid mounted GPT partition geometry')
    kind = uuid.UUID(bytes_le=bytes(raw[32:48]))
    identity = uuid.UUID(bytes_le=bytes(raw[48:64]))
    if kind.int == 0 or identity.int == 0:
        raise RuntimeError('Mounted GPT partition identity is empty')
    return {'Guid': str(identity), 'GptType': str(kind),
            'PartitionNumber': number, 'StartingOffset': start,
            'PartitionLength': length,
            'identity_method': 'IOCTL_DISK_GET_PARTITION_INFO_EX'}


def mounted_partition(drive):
    if not re.fullmatch(r'[A-Za-z]:', drive):
        raise RuntimeError('Partition query requires one drive letter, such as S:')
    if sys.platform != 'win32':
        raise RuntimeError('Mounted partition query requires Windows')
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                                  W.DWORD, W.DWORD, W.HANDLE]
    kernel.CreateFileW.restype = W.HANDLE
    kernel.DeviceIoControl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD,
                                      C.c_void_p, W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
    kernel.DeviceIoControl.restype = W.BOOL
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL
    handle = kernel.CreateFileW('\\\\.\\' + drive.upper(), 0, 3, None, 3, 0, None)
    if handle is None or handle == C.c_void_p(-1).value:
        raise RuntimeError('Cannot open mounted partition for identity query: ' +
                           str(C.WinError(C.get_last_error())))
    try:
        raw = C.create_string_buffer(PARTITION_INFO_SIZE)
        returned = W.DWORD()
        if not kernel.DeviceIoControl(handle, 0x70048, None, 0, raw, len(raw),
                                      C.byref(returned), None):
            raise RuntimeError('Cannot read mounted partition identity: ' +
                               str(C.WinError(C.get_last_error())))
        if returned.value > len(raw):
            raise RuntimeError('Partition identity response exceeds its buffer')
        return parse_partition_info(raw.raw[:returned.value])
    finally:
        kernel.CloseHandle(handle)


def require_windows_esp(info, expected_guid):
    try:
        kind = uuid.UUID(str(info['GptType']))
        identity = uuid.UUID(str(info['Guid']))
        expected = uuid.UUID(str(expected_guid))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RuntimeError('Invalid mounted partition or Windows boot partition identity') from exc
    if kind != ESP_TYPE or identity.int == 0 or identity != expected:
        raise RuntimeError('Mounted drive is not the Windows boot option GPT EFI System Partition')

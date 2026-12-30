"""Windows PnP allocations for the Intel GPIO communities, without mapping MMIO."""

import ctypes as C
import struct
from contextlib import ExitStack


# _SB.GPI0._HID on SO6100, _SB.GHID() on SO6120. Do not accept the generic
# compatible ID (INTC105F) or PNP0C02 when ACPI hides the controller.
_HIDS = {
    "SO6100": ("INTC1085", "INTC1056"),
    "SO6120": ("INTC10BB", "INTC10BC"),
}
_PRESENT_ACPI = 0x100 | 0x01  # CM_GETIDLIST_FILTER_PRESENT | FILTER_ENUMERATOR
_ALLOC_LOG_CONF = 2
_CR_BUFFER_SMALL = 0x1A
_CR_NO_MORE_RES_DES = 0x0F
_MEMORY_TYPES = (1, 7)  # ResType_Mem, ResType_MemLarge
_READ_DISALLOWED = 0x8
_MEM_DES = struct.Struct("<IIQQII")  # MEM_DES and MEM_LARGE_DES share this header
_U32 = C.c_uint32
_HANDLE = C.c_size_t  # LOG_CONF and RES_DES are DWORD_PTR


def _cfgmgr32():
    cm = C.WinDLL("cfgmgr32")
    pu, ph = C.POINTER(_U32), C.POINTER(_HANDLE)
    specs = {
        "CM_Get_Device_ID_List_SizeW": [pu, C.c_wchar_p, _U32],
        "CM_Get_Device_ID_ListW": [C.c_wchar_p, C.c_wchar_p, _U32, _U32],
        "CM_Locate_DevNodeW": [pu, C.c_wchar_p, _U32],
        "CM_Get_First_Log_Conf": [ph, _U32, _U32],
        "CM_Get_Next_Res_Des": [ph, _HANDLE, _U32, pu, _U32],
        "CM_Get_Res_Des_Data_Size": [pu, _HANDLE, _U32],
        "CM_Get_Res_Des_Data": [_HANDLE, C.c_void_p, _U32, _U32],
        "CM_Free_Res_Des_Handle": [_HANDLE],
        "CM_Free_Log_Conf_Handle": [_HANDLE],
    }
    for name, args in specs.items():
        fn = getattr(cm, name)
        fn.argtypes, fn.restype = args, _U32
    return cm


def _instances(cm):
    for _ in range(3):  # A hotplug can change MULTI_SZ length between calls.
        size = _U32()
        if cm.CM_Get_Device_ID_List_SizeW(C.byref(size), "ACPI", _PRESENT_ACPI):
            break
        if not 0 < size.value <= 1024 * 1024:
            break
        buf = C.create_unicode_buffer(size.value)
        rc = cm.CM_Get_Device_ID_ListW("ACPI", buf, size.value, _PRESENT_ACPI)
        if rc == _CR_BUFFER_SMALL:
            continue
        if not rc:
            return buf[:].rstrip("\0").split("\0")
        break
    return []


def _memory_window(cm, handle):
    size = _U32()
    if cm.CM_Get_Res_Des_Data_Size(C.byref(size), handle, 0):
        return None
    if not _MEM_DES.size <= size.value <= 65536:
        return None
    buf = C.create_string_buffer(size.value)
    if cm.CM_Get_Res_Des_Data(handle, buf, size.value, 0):
        return None
    count, _, base, end, flags, _ = _MEM_DES.unpack_from(buf)
    # Only accept actual allocations. Both boards' _CRS specify a 64 KiB
    # resource per community, with an inclusive upper address (GCRS on PTL).
    if count or flags & _READ_DISALLOWED or not base or base & 0xFFFF or end != base + 0xFFFF:
        return None
    return base


def _allocated_windows(cm, instance):
    dev, conf = _U32(), _HANDLE()
    if cm.CM_Locate_DevNodeW(C.byref(dev), instance, 0):
        return set()
    if cm.CM_Get_First_Log_Conf(C.byref(conf), dev.value, _ALLOC_LOG_CONF):
        return set()
    with ExitStack() as cleanup:
        cleanup.callback(cm.CM_Free_Log_Conf_Handle, conf.value)
        result = set()
        prev = conf.value
        for _ in range(64):
            desc, kind = _HANDLE(), _U32()
            rc = cm.CM_Get_Next_Res_Des(C.byref(desc), prev, 0, C.byref(kind), 0)
            if rc == _CR_NO_MORE_RES_DES:
                return result
            if rc:
                return set()
            prev = desc.value
            cleanup.callback(cm.CM_Free_Res_Des_Handle, prev)
            if kind.value in _MEMORY_TYPES:
                base = _memory_window(cm, prev)
                if base is not None:
                    result.add(base)
        return set()


def gpio_windows(board: str) -> set[int]:
    """Return confirmed window bases only. No guesses for missing resources."""
    if board not in _HIDS or C.sizeof(_HANDLE) != 8:
        return set()
    try:
        cm = _cfgmgr32()
        prefixes = tuple(f"ACPI\\{hid}\\" for hid in _HIDS[board])
        result = set()
        for instance in _instances(cm):
            if instance.upper().startswith(prefixes):
                result.update(_allocated_windows(cm, instance))
        if board == "SO6100":  # Memory32Fixed, unlike the QWordMemory on SO6120
            return {base for base in result if base < 1 << 32}
        return result
    except (AttributeError, OSError):
        return set()

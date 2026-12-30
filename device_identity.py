"""Read present device identities via Configuration Manager; no CIM or hardware writes."""
import ctypes as C
import json
import uuid

U32 = C.c_uint32


class Key(C.Structure):
    _fields_ = [("guid", C.c_ubyte * 16), ("pid", U32)]


def key(pid, guid="a45c254e-df1c-4efd-8020-67d146a850e0"):
    return Key((C.c_ubyte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le), pid)


def get_identity():
    cm = C.WinDLL("cfgmgr32")
    cm.CM_Get_Device_ID_List_SizeW.argtypes = [C.POINTER(U32), C.c_wchar_p, U32]
    cm.CM_Get_Device_ID_ListW.argtypes = [C.c_wchar_p, C.c_wchar_p, U32, U32]
    cm.CM_Locate_DevNodeW.argtypes = [C.POINTER(U32), C.c_wchar_p, U32]
    cm.CM_Get_DevNode_PropertyW.argtypes = [U32, C.POINTER(Key), C.POINTER(U32), C.c_void_p, C.POINTER(U32), U32]
    cm.CM_Get_Parent.argtypes = [C.POINTER(U32), U32, U32]
    cm.CM_Get_Device_IDW.argtypes = [U32, C.c_wchar_p, U32, U32]

    def check(result, op):
        if result:
            raise OSError(f"{op}: CONFIGRET=0x{result:08x}")

    def prop(dev, propkey, expected):
        size, kind = U32(0), U32(0)
        status = cm.CM_Get_DevNode_PropertyW(dev, C.byref(propkey), C.byref(kind), None, C.byref(size), 0)
        if status != 26:  # CR_BUFFER_SMALL
            check(status, "property size")
        if not 0 < size.value <= 65536:
            raise OSError("Invalid device property size")
        buf = C.create_string_buffer(size.value)
        check(cm.CM_Get_DevNode_PropertyW(dev, C.byref(propkey), C.byref(kind), buf, C.byref(size), 0), "property")
        if kind.value != expected:
            raise OSError("Unexpected device property type")
        text = buf.raw[:size.value].decode("utf-16-le").rstrip("\0")
        return text.split("\0") if expected == 0x2012 else text

    try:
        size = U32()
        check(cm.CM_Get_Device_ID_List_SizeW(C.byref(size), None, 0x100), "present list size")
        if size.value > 1024 * 1024:
            raise OSError("Unexpected device list size")
        buf = C.create_unicode_buffer(size.value)
        check(cm.CM_Get_Device_ID_ListW(None, buf, size, 0x100), "present list")
        ids = C.wstring_at(buf, size.value).rstrip("\0").split("\0")
        nvidia = [x for x in ids if x.upper().startswith("PCI\\VEN_10DE&")]
        matches, unresolved = [], []
        for instance in ids:
            if not instance.upper().startswith("PCI\\VEN_1022&DEV_150B&"):
                continue
            dev = U32()
            try:
                check(cm.CM_Locate_DevNodeW(C.byref(dev), instance, 0), "locate")
                paths = prop(dev, key(37), 0x2012)
                if "PCIROOT(0)#PCI(0301)" not in [x.upper() for x in paths]:
                    continue
                bridge_pdo = prop(dev, key(16), 0x12)
                parent = U32()
                check(cm.CM_Get_Parent(C.byref(parent), dev, 0), "parent")
                parent_id = C.create_unicode_buffer(512)
                check(cm.CM_Get_Device_IDW(parent, parent_id, 512, 0), "parent ID")
                if parent_id.value.upper() != "ACPI\\PNP0A08\\0":
                    raise OSError("Unexpected parent of GPP9")
                matches.append({"InstanceId": instance, "LocationPaths": paths,
                                "bridge_pdo": bridge_pdo, "root_pdo": prop(parent, key(16), 0x12),
                                "parent_instance": parent_id.value})
            except OSError as exc:
                unresolved.append({"InstanceId": instance, "error": str(exc)})
        confirmed = len(matches) == 1 and not unresolved
        return {"state": "QUERIED", "target_root_identity": "CONFIRMED" if confirmed else "UNKNOWN",
                "nvidia_present": bool(nvidia), "nvidia_functions": nvidia, "target_root": matches,
                "unresolved_root_candidates": unresolved,
                "root_pdo": matches[0]["root_pdo"] if confirmed else None,
                "bridge_pdo": matches[0]["bridge_pdo"] if confirmed else None}
    except OSError as exc:
        return {"state": "QUERY_FAILED", "target_root_identity": "UNKNOWN",
                "nvidia_present": None, "error": str(exc)}


if __name__ == "__main__":
    print(json.dumps(get_identity(), ensure_ascii=False, indent=2))

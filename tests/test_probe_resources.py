"""CfgMgr32 resource tests. All resource data and native handles are simulated."""

import ctypes as C
import struct
import unittest
from unittest.mock import patch

import probe_resources


def memory(base, length=65536, flags=0, count=0):
    return struct.pack("<IIQQII", count, 32, base, base + length - 1, flags, 0)


class FakeConfig:
    conf = 0x100000010

    def __init__(self, instances, resources):
        self.ids = "\0".join(instances) + "\0\0"
        self.resources = resources
        self.released = []
        self.located = []

    def CM_Get_Device_ID_List_SizeW(self, out, enum, flags):
        out._obj.value = len(self.ids)
        return 0

    def CM_Get_Device_ID_ListW(self, enum, buf, size, flags):
        if enum != "ACPI" or flags != 0x101:
            return 1
        buf[:] = self.ids
        return 0

    def CM_Locate_DevNodeW(self, out, instance, flags):
        self.located.append(instance)
        out._obj.value = 123
        return 0

    def CM_Get_First_Log_Conf(self, out, dev, kind):
        out._obj.value = self.conf
        return 0 if dev == 123 and kind == 2 else 1

    def CM_Get_Next_Res_Des(self, out, prev, which, kind, flags):
        index = prev - self.conf
        if index == len(self.resources):
            return 0x0F
        out._obj.value = prev + 1
        kind._obj.value = self.resources[index][0]
        return 0

    def CM_Get_Res_Des_Data_Size(self, out, handle, flags):
        out._obj.value = len(self.resources[handle - self.conf - 1][1])
        return 0

    def CM_Get_Res_Des_Data(self, handle, buf, size, flags):
        buf.raw = self.resources[handle - self.conf - 1][1]
        return 0

    def CM_Free_Log_Conf_Handle(self, handle):
        self.released.append(("config", handle))

    def CM_Free_Res_Des_Handle(self, handle):
        self.released.append(("resource", handle))


@unittest.skipUnless(C.sizeof(C.c_size_t) == 8, "native x64 resource API")
class ResourceTests(unittest.TestCase):
    def collect(self, board, cm):
        with patch.object(probe_resources, "_cfgmgr32", return_value=cm):
            return probe_resources.gpio_windows(board)

    def test_qword_community_preserves_high_bits_and_releases_all_handles(self):
        base = 0x4010590000
        dev = r"ACPI\INTC10BC\0"
        cm = FakeConfig([r"ACPI\INTC105F\0", r"ACPI\INTC10BCX\0", r"ACPI\INTC1085\0", dev],
                        [(4, b""), (1, memory(base)), (7, memory(base + 65536))])
        self.assertEqual(self.collect("SO6120", cm), {base, base + 65536})
        self.assertEqual(cm.located, [dev])
        self.assertEqual(cm.released, [("resource", cm.conf + n) for n in (3, 2, 1)]
                         + [("config", cm.conf)])

    def test_only_allocated_readable_aligned_64k_on_matching_board(self):
        base = 0xFD6E0000
        cm = FakeConfig([r"acpi\intc1056\1"], [
            (1, memory(base)), (1, memory(base + 1)), (7, memory(0x4010590000)),
            (1, memory(base - 65536, count=1)), (1, memory(base - 2 * 65536, length=4096)),
            (1, memory(base - 3 * 65536, flags=8)), (1, memory(0)), (1, b"\0"),
        ])
        self.assertEqual(self.collect("SO6100", cm), {base})
        self.assertEqual(len(cm.released), 9)

    def test_resources_released_on_interrupted_query(self):
        cm = FakeConfig([r"ACPI\INTC10BB\0"], [(1, memory(0x4010590000))])
        with patch.object(cm, "CM_Get_Res_Des_Data", side_effect=OSError("unavailable")):
            self.assertEqual(self.collect("SO6120", cm), set())
        self.assertEqual(cm.released, [("resource", cm.conf + 1), ("config", cm.conf)])

    def test_no_resource_api_on_unrelated_board(self):
        with patch.object(probe_resources, "_cfgmgr32") as load:
            self.assertEqual(probe_resources.gpio_windows("SO6110"), set())
            load.assert_not_called()

    def test_missing_windows_api_returns_empty_set(self):
        with patch.object(probe_resources, "_cfgmgr32", side_effect=OSError("missing")):
            self.assertEqual(probe_resources.gpio_windows("SO6120"), set())

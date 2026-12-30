import json
import unittest
from unittest.mock import patch

import probe_devices as probe


class FakePnp:
    # Simulate a GPU behind a switch and one non-PCI display.
    ids = {1: r'PCI\VEN_10DE&DEV_2C58\private',
           2: r'PCI\VEN_8086&DEV_1234\private',
           3: r'PCI\VEN_8086&DEV_2345\private',
           4: r'ACPI\PNP0A08\private'}

    def __init__(self):
        self.cm = self
        self.props = {
            1: {23: 196, 30: 0, 11: 5, 12: 16},
            2: {1: 9, 23: 2, 30: 0},
            3: {1: 8, 23: 0, 30: 0x60002, 11: 4, 12: 8},
        }

    def snapshot(self):
        return {'devices': [{'instance_id': self.ids[1],
                             'started': True, 'status_known': True},
                            {'instance_id': 'ROOT\\private'}]}

    def _locate(self, instance):
        return probe.U32(1)

    def CM_Get_Parent(self, parent, dev, flags):
        parent._obj.value = dev.value + 1
        return 0

    def CM_Get_Device_IDW(self, dev, target, size, flags):
        target.value = self.ids[dev.value]
        return 0

    def CM_Get_DevNode_PropertyW(self, dev, key, kind, value, size, flags):
        pid = key._obj.pid
        if pid not in self.props[dev.value]:
            return 37
        if pid == 32:
            pd_size, state, kind._obj.value, size._obj.value = self.props[dev.value][pid]
            value._obj[0], value._obj[1] = pd_size, state
            return 0
        kind._obj.value = 7
        value._obj.value = self.props[dev.value][pid]
        return 0


class FakeHid:
    def __init__(self):
        self.closed = []

    def paths(self):
        return [rf'\\?\hid#vid_1532&pid_{pid}&mi_01#private'
                for pid in ('02c6', '02C6', '0F43', '02b7', '0123')]

    def open(self, path, *, write):
        assert not write
        return int(path.split('pid_')[1][:4], 16)

    def metadata(self, handle):
        if handle == 0x02B7:
            raise OSError('private')
        return {'vendor_id': 0x1532, 'product_id': handle, 'usage_page': 1,
                'usage': 2, 'feature_report_length': 91 if handle == 0x02C6 else 92}

    def close(self, handle):
        self.closed.append(handle)


class ProbeDevicesTests(unittest.TestCase):
    def test_last_pnp_power_state_requires_valid_power_data(self):
        pnp = FakePnp()
        self.assertIsNone(probe._gpus(pnp, [])[0]['last_power_state'])
        for state, label in enumerate([None, 'D0', 'D1', 'D2', 'D3', None]):
            pnp.props[1][32] = (56, state, 0x1003, 56)
            self.assertEqual(probe._gpus(pnp, [])[0]['last_power_state'], label)
        for bad in ((0, 1, 0x1003, 56), (56, 1, 7, 56), (56, 1, 0x1003, 8)):
            pnp.props[1][32] = bad
            self.assertIsNone(probe._gpus(pnp, [])[0]['last_power_state'])

    def test_switch_is_skipped_and_link_caps_are_distinct(self):
        gpu, = probe._gpus(FakePnp(), [])
        self.assertIs(gpu['dn_started'], True)
        self.assertEqual(gpu['bdf'], 'C4:00.0')
        self.assertEqual(gpu['link_cap']['max_link_width'], 16)
        root = gpu['root_port']
        self.assertEqual(root['device_id'], '2345')
        self.assertEqual(root['hops'], 2)
        self.assertEqual(root['bdf'], '00:06.2')
        self.assertEqual(root['link_cap']['max_link_speed'], 4)
        self.assertEqual(root['link_cap']['max_link_width'], 8)

    def test_invalid_or_missing_properties_are_unknown(self):
        pnp = FakePnp()
        pnp.props[3] = {1: 8, 23: 0, 30: 0x60008, 12: 0xFFFFFFFF}
        gpu, = probe._gpus(pnp, [])
        root = gpu['root_port']
        self.assertIsNone(root['bdf'])
        self.assertIsNone(root['link_cap']['max_link_speed'])
        self.assertIsNone(root['link_cap']['max_link_width'])
        del pnp.props[3][1]
        gpu, = probe._gpus(pnp, [])
        self.assertIsNone(gpu['root_port'])

    def test_metadata_only_and_no_private_identifiers(self):
        hid = FakeHid()
        with patch.object(probe, '_Native', return_value=hid), \
                patch.object(probe, 'WindowsDevices', return_value=FakePnp()):
            data = probe.collect_devices()
        self.assertEqual(hid.closed, [0x02C6, 0x02B7, 0x0123])
        self.assertEqual(data['razer_hid'], ['1532:0123', '1532:02B7', '1532:02C6', '1532:0F43'])
        self.assertEqual(data['blade_hid_candidates'], ['1532:02C6'])
        self.assertEqual(data['errors'], ['hid_descriptor_unavailable'])
        self.assertNotIn('private', json.dumps(data))

    def test_hid_failure_preserves_pnp(self):
        with patch.object(probe, '_Native', side_effect=OSError('private')), \
                patch.object(probe, 'WindowsDevices', return_value=FakePnp()):
            data = probe.collect_devices()
        self.assertEqual(data['errors'], ['hid_inventory_unavailable'])
        self.assertEqual(data['gpus'][0]['vendor_id'], '10DE')
        self.assertNotIn('private', json.dumps(data))


if __name__ == '__main__':
    unittest.main()

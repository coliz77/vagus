"""Unit tests for Blade 16 (2024-2026) HID model registry and multi-PID discovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import blade_control as blade
import blade_models
import razer_hid


class _FakeHidApi:
    def __init__(self, endpoints):
        self.endpoints = dict(endpoints)  # path -> metadata dict
        self.closed = []

    def paths(self):
        return list(self.endpoints)

    def open(self, path, write=False):
        return path

    def close(self, handle):
        self.closed.append(handle)

    def metadata(self, handle):
        return dict(self.endpoints[handle])


class _Fake2024Transport:
    def __init__(self):
        self.mode = 0
        self.calls = []

    def active_device(self):
        return {
            'device_id': '1532:02B7',
            'display_label': 'Razer Blade 16 (2024) · 1532:02B7',
            'display_name': 'Razer Blade 16 (2024)',
            'model_id': 'blade16_2024',
            'verified': False,
            'vendor_id': 0x1532,
            'product_id': 0x02B7,
            'detected': True,
        }

    def query(self, command_class, command_id, arguments=b'', data_size=None,
              transaction_id=0x1F, wait_ms=2, allow_remaining_mismatch=False,
              allow_variable_size=False):
        args = list(arguments)
        self.calls.append((command_class, command_id, args))
        resp = bytearray(91)
        resp[6] = len(args) if data_size is None else data_size
        resp[7:9] = bytes((command_class, command_id))
        if (command_class, command_id) == (0x0D, 0x82):
            reply = [args[0], args[1], self.mode, 0]
        elif (command_class, command_id) == (0x0D, 0x02):
            self.mode = args[2]
            reply = args
        else:
            raise blade.BladeError('unsupported in minimal mock')
        resp[9:9 + len(reply)] = bytes(reply)
        return bytes(resp)


class BladeModelsAndHidDiscoveryTests(TestCase):
    def test_blade_models_exact_and_smbios_probed_matching(self):
        m25 = blade_models.match_hid_metadata(
            {'vendor_id': 0x1532, 'product_id': 0x02C6, 'usage_page': 1, 'usage': 2, 'feature_report_length': 91}
        )
        self.assertEqual(m25['model_id'], 'blade16_2025')
        self.assertEqual(m25['device_id'], '1532:02C6')
        self.assertTrue(m25['verified'])

        m24 = blade_models.match_hid_metadata(
            {'vendor_id': 0x1532, 'product_id': 0x02B7, 'usage_page': 1, 'usage': 2, 'feature_report_length': 91}
        )
        self.assertEqual(m24['model_id'], 'blade16_2024')
        self.assertEqual(m24['device_id'], '1532:02B7')
        self.assertFalse(m24['verified'])

        # 2026 SO6120 probes unknown PID on VID 1532 UsagePage=1/Usage=2/Len=91
        smbios_2026 = {
            'system': {'manufacturer': 'Razer', 'sku': 'RZ09-0581UEJ4'},
            'board': {'product': 'SO6120'},
        }
        m26 = blade_models.match_hid_metadata(
            {'vendor_id': 0x1532, 'product_id': 0x02D1, 'usage_page': 1, 'usage': 2, 'feature_report_length': 91},
            smbios=smbios_2026,
        )
        self.assertEqual(m26['model_id'], 'blade16_2026')
        self.assertEqual(m26['device_id'], '1532:02D1')
        self.assertIn('2026', m26['display_label'])

        # Cooling pad (0F43), wrong usage, and non-Razer laptop probing unknown 1532 mouse must NOT match
        self.assertIsNone(blade_models.match_hid_metadata(
            {'vendor_id': 0x1532, 'product_id': 0x0F43, 'usage_page': 1, 'usage': 2, 'feature_report_length': 91},
            smbios=smbios_2026,
        ))
        self.assertIsNone(blade_models.match_hid_metadata(
            {'vendor_id': 0x1532, 'product_id': 0x008A, 'usage_page': 1, 'usage': 2, 'feature_report_length': 91},
            smbios={'system': {'manufacturer': 'ASUS', 'sku': 'G634'}, 'board': {'product': 'G634JZ'}},
        ))

    def test_transport_discovers_2024_and_2026_endpoints_without_feature_reports(self):
        api_2024 = _FakeHidApi({
            'hid#vid_1532&pid_02b7&mi_02': {
                'vendor_id': 0x1532, 'product_id': 0x02B7,
                'usage_page': 1, 'usage': 2, 'feature_report_length': 91,
            },
            'hid#vid_1532&pid_0f43': {
                'vendor_id': 0x1532, 'product_id': 0x0F43,
                'usage_page': 12, 'usage': 1, 'feature_report_length': 91,
            },
        })
        tr24 = razer_hid._Transport(api=api_2024, smbios_provider=lambda: {})
        found = tr24.discovery()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['device_id'], '1532:02B7')
        self.assertTrue(tr24.cooling_pad_connected())
        info = tr24.active_device()
        self.assertTrue(info['detected'])
        self.assertEqual(info['model_id'], 'blade16_2024')
        self.assertEqual(info['display_label'], 'Razer Blade 16 (2024) · 1532:02B7')

        tr24._connect()
        self.assertIn('1532:02B7', tr24.label)

    def test_blade_control_tracks_backup_identity_per_model_and_preserves_legacy_default(self):
        with TemporaryDirectory() as tmp:
            ctrl24 = blade.Controller(transport=_Fake2024Transport(), backup_dir=tmp)
            snap = ctrl24.snapshot_features(('performance',))
            self.assertEqual(snap['device'], 'Razer Blade 16 (2024) · 1532:02B7')
            self.assertEqual(snap['device_id'], '1532:02B7')
            self.assertEqual(snap['model_id'], 'blade16_2024')
            self.assertFalse(snap['model_verified'])

            ctrl24.set_performance(2)
            saved = json.loads((Path(tmp) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['device'], '1532:02B7')
            self.assertEqual(saved['entries']['performance']['applied'], {'mode': 2})

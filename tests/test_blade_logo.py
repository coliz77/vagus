"""Unit tests for Blade 16 rear lid Logo LED control and webview RPC wiring."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
import json

import blade_control as blade
import webview_app as web


class _FakeLogoTransport:
    def __init__(self, *, state=1, effect=0, bright_vs1=255, bright_vs0=255,
                 mismatch_effect=False, mismatch_bright=False, bad_bright_selector=False):
        self.state = state
        self.effect = effect
        self.bright_vs1 = bright_vs1
        self.bright_vs0 = bright_vs0
        self.mismatch_effect = mismatch_effect
        self.mismatch_bright = mismatch_bright
        self.bad_bright_selector = bad_bright_selector
        self.calls = []

    def query(self, command_class, command_id, arguments=b'', data_size=None,
              transaction_id=0x1F, wait_ms=2, allow_remaining_mismatch=False,
              allow_variable_size=False):
        args = list(arguments)
        self.calls.append((command_class, command_id, args, data_size, transaction_id))
        resp = bytearray(91)
        resp[6] = len(args) if data_size is None else data_size
        resp[7:9] = bytes((command_class, command_id))
        if (command_class, command_id) == (0x03, 0x80):
            reply = [args[0], args[1], self.state]
        elif (command_class, command_id) == (0x03, 0x82):
            reply = [args[0], args[1], self.effect]
        elif (command_class, command_id) == (0x03, 0x00):
            self.state = args[2]
            reply = args
        elif (command_class, command_id) == (0x03, 0x02):
            if not self.mismatch_effect:
                self.effect = args[2]
            reply = args
        elif (command_class, command_id) == (0x0F, 0x84):
            val = self.bright_vs1 if args[0] == 1 else self.bright_vs0
            led = 0x05 if self.bad_bright_selector else args[1]
            reply = [args[0], led, val]
        elif (command_class, command_id) == (0x0F, 0x04):
            if not self.mismatch_bright:
                if args[0] == 1:
                    self.bright_vs1 = args[2]
                else:
                    self.bright_vs0 = args[2]
            reply = args
        else:
            raise blade.BladeError(f'unexpected command {command_class:02X}:{command_id:02X}')
        resp[9:9 + len(reply)] = bytes(reply)
        return bytes(resp)


class BladeLogoTests(TestCase):
    def test_snapshot_reads_off_static_and_breathing_and_rejects_invalid_bytes(self):
        with TemporaryDirectory() as folder:
            for st, eff, expected in [(0, 2, 'off'), (1, 0, 'static'), (1, 2, 'breathing')]:
                tr = _FakeLogoTransport(state=st, effect=eff)
                ctrl = blade.Controller(transport=tr, backup_dir=folder)
                snap = ctrl.snapshot_features(('logo_lighting',))
                feat = snap['features']['logo_lighting']
                self.assertTrue(feat['available'])
                self.assertEqual(feat['mode'], expected)
                self.assertEqual(feat['supported_modes'], ['off', 'static', 'breathing'])
            # Bad state byte (2) or unknown effect byte (5) marks feature unavailable
            for st, eff in [(2, 0), (1, 5)]:
                ctrl = blade.Controller(transport=_FakeLogoTransport(state=st, effect=eff), backup_dir=folder)
                feat = ctrl.snapshot_features(('logo_lighting',))['features']['logo_lighting']
                self.assertFalse(feat['available'])

    def test_set_logo_writes_packets_verifies_readback_and_backs_up_original(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(state=1, effect=0)  # original: static
            ctrl = blade.Controller(transport=tr, backup_dir=folder)

            res_breath = ctrl.set_logo_lighting('breathing')
            self.assertEqual(res_breath['mode'], 'breathing')
            self.assertEqual(res_breath['label'], '呼吸')
            set_writes = [(cls, cmd, args) for cls, cmd, args, *_ in tr.calls if cmd < 0x80]
            self.assertEqual(set_writes, [
                (0x03, 0x00, [1, 4, 1]),
                (0x03, 0x02, [1, 4, 2]),
            ])
            saved = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['entries']['logo_lighting'], {
                'original': {'mode': 'static'},
                'applied': {'mode': 'breathing'},
                'status': 'applied',
            })

            res_off = ctrl.set_logo_lighting('off')
            self.assertEqual(res_off['mode'], 'off')
            self.assertEqual(ctrl.snapshot_features(('logo_lighting',))['features']['logo_lighting']['mode'], 'off')

            # Restoring only logo_lighting returns hardware to original 'static' and clears entry
            restored = ctrl.restore(only=('logo_lighting',))
            self.assertEqual(restored['restored'], ['logo_lighting'])
            self.assertEqual(restored['errors'], {})
            self.assertEqual((tr.state, tr.effect), (1, 0))
            saved_after = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertNotIn('logo_lighting', saved_after['entries'])

    def test_readback_mismatch_rolls_back_and_leaves_backup_uncorrupted(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(state=1, effect=0, mismatch_effect=True)
            ctrl = blade.Controller(transport=tr, backup_dir=folder)
            with self.assertRaisesRegex(blade.BladeError, '读回值不一致'):
                ctrl.set_logo_lighting('breathing')
            self.assertEqual((tr.state, tr.effect), (1, 0))
            saved = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['entries'], {})

    def test_external_change_archives_prior_baseline_and_rebases(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(state=1, effect=0)
            ctrl = blade.Controller(transport=tr, backup_dir=folder)
            ctrl.set_logo_lighting('breathing')
            # Simulate external app turning logo off behind Vagus's back
            tr.state, tr.effect = 0, 0
            ctrl.set_logo_lighting('static')
            archives = list(Path(folder).glob('before_external_change_*.json'))
            self.assertEqual(len(archives), 1)
            saved = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['entries']['logo_lighting']['original'], {'mode': 'off'})
            self.assertEqual(saved['entries']['logo_lighting']['applied'], {'mode': 'static'})

    def test_invalid_mode_is_rejected_without_touching_hid(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport()
            ctrl = blade.Controller(transport=tr, backup_dir=folder)
            with self.assertRaises(blade.BladeError):
                ctrl.set_logo_lighting('wave')
            self.assertEqual(tr.calls, [])

    def test_webview_rpc_and_remote_api_logo_lighting_wiring(self):
        fake_bc = Mock()
        fake_bc.LOGO_MODE_LABELS = blade.LOGO_MODE_LABELS
        fake_bc.snapshot_features.return_value = {
            'available': True,
            'features': {'logo_lighting': {'available': True, 'mode': 'breathing', 'label': '呼吸'}},
            'restore_features': ['logo_lighting'],
        }
        fake_bc.snapshot.side_effect = [
            {
                'available': True,
                'features': {'logo_lighting': {'available': True, 'mode': 'breathing', 'label': '呼吸'}},
                'restore_features': ['logo_lighting'],
            },
            {
                'available': True,
                'features': {'logo_lighting': {'available': True, 'mode': 'static', 'label': '常亮'}},
                'restore_features': [],
            },
        ]
        fake_bc.restore.return_value = {'restored': ['logo_lighting'], 'errors': {}}

        ctrl = object.__new__(web._AppController)
        ctrl._mod = lambda name: fake_bc
        api = web.Api(ctrl)

        out = api.set_logo_lighting('breathing')
        self.assertTrue(out['ok'])
        fake_bc.set_logo_lighting.assert_called_once_with('breathing')
        fake_bc.snapshot_features.assert_called_once_with(('logo_lighting',))
        self.assertIn('呼吸', out['summary'])

        restored = api.blade_restore(['logo_lighting'])
        self.assertTrue(restored['ok'])
        fake_bc.restore.assert_called_once_with(only=('logo_lighting',))
        self.assertIn('灯光', restored['summary'])

        cli = Mock()
        remote = object.__new__(web.RemoteApi)
        remote._cli = cli
        remote.set_logo_lighting('off')
        cli.call.assert_called_once_with('set_logo_lighting', 'off')

    def test_logo_brightness_snapshot_and_bad_selector_rejection(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(bright_vs1=128)
            ctrl = blade.Controller(transport=tr, backup_dir=folder)
            feat = ctrl.snapshot_features(('logo_brightness',))['features']['logo_brightness']
            self.assertTrue(feat['available'])
            self.assertEqual(feat['raw'], 128)
            self.assertEqual(feat['percent'], 50)

            bad = blade.Controller(transport=_FakeLogoTransport(bad_bright_selector=True), backup_dir=folder)
            bad_feat = bad.snapshot_features(('logo_brightness',))['features']['logo_brightness']
            self.assertFalse(bad_feat['available'])

    def test_set_logo_brightness_writes_both_varstores_verifies_and_restores(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(bright_vs1=255, bright_vs0=255)
            ctrl = blade.Controller(transport=tr, backup_dir=folder)

            res = ctrl.set_logo_brightness(50)
            self.assertEqual(res['raw'], 128)
            self.assertEqual(res['percent'], 50)
            set_writes = [(cls, cmd, args) for cls, cmd, args, *_ in tr.calls if cmd < 0x80]
            self.assertEqual(set_writes, [
                (0x0F, 0x04, [1, 4, 128]),
                (0x0F, 0x04, [0, 4, 128]),
            ])
            self.assertEqual((tr.bright_vs1, tr.bright_vs0), (128, 128))
            saved = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['entries']['logo_brightness'], {
                'original': {'raw': 255},
                'applied': {'raw': 128},
                'status': 'applied',
            })

            restored = ctrl.restore(only=('logo_brightness',))
            self.assertEqual(restored['restored'], ['logo_brightness'])
            self.assertEqual(restored['errors'], {})
            self.assertEqual((tr.bright_vs1, tr.bright_vs0), (255, 255))
            saved_after = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertNotIn('logo_brightness', saved_after['entries'])

    def test_logo_brightness_mismatch_rolls_back_and_rejects_invalid_percent(self):
        with TemporaryDirectory() as folder:
            tr = _FakeLogoTransport(bright_vs1=255, bright_vs0=255, mismatch_bright=True)
            ctrl = blade.Controller(transport=tr, backup_dir=folder)
            with self.assertRaisesRegex(blade.BladeError, '读回值不一致'):
                ctrl.set_logo_brightness(50)
            self.assertEqual((tr.bright_vs1, tr.bright_vs0), (255, 255))
            saved = json.loads((Path(folder) / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['entries'], {})

            tr_clean = _FakeLogoTransport()
            ctrl_clean = blade.Controller(transport=tr_clean, backup_dir=folder)
            for bad_pct in (-1, 101, '50'):
                with self.assertRaises(blade.BladeError):
                    ctrl_clean.set_logo_brightness(bad_pct)
            self.assertEqual(tr_clean.calls, [])

    def test_webview_rpc_and_remote_api_logo_brightness_wiring(self):
        fake_bc = Mock()
        fake_bc.LOGO_MODE_LABELS = blade.LOGO_MODE_LABELS
        fake_bc.snapshot_features.return_value = {
            'available': True,
            'features': {'logo_brightness': {'available': True, 'raw': 128, 'percent': 50}},
            'restore_features': ['logo_brightness'],
        }
        fake_bc.snapshot.side_effect = [
            {
                'available': True,
                'features': {
                    'logo_lighting': {'available': True, 'mode': 'breathing', 'label': '呼吸'},
                    'logo_brightness': {'available': True, 'raw': 128, 'percent': 50},
                },
                'restore_features': ['logo_lighting', 'logo_brightness'],
            },
            {
                'available': True,
                'features': {
                    'logo_lighting': {'available': True, 'mode': 'static', 'label': '常亮'},
                    'logo_brightness': {'available': True, 'raw': 255, 'percent': 100},
                },
                'restore_features': [],
            },
        ]
        fake_bc.restore.return_value = {'restored': ['logo_lighting', 'logo_brightness'], 'errors': {}}

        ctrl = object.__new__(web._AppController)
        ctrl._mod = lambda name: fake_bc
        api = web.Api(ctrl)

        out = api.set_logo_brightness(50)
        self.assertTrue(out['ok'])
        self.assertEqual(out['percent'], 50)
        fake_bc.set_logo_brightness.assert_called_once_with(50)
        fake_bc.snapshot_features.assert_called_once_with(('logo_brightness',))
        self.assertIn('50%', out['summary'])

        restored = api.blade_restore(['logo_lighting', 'logo_brightness'])
        self.assertTrue(restored['ok'])
        fake_bc.restore.assert_called_once_with(only=('logo_lighting', 'logo_brightness'))
        self.assertIn('灯光', restored['summary'])

        cli = Mock()
        remote = object.__new__(web.RemoteApi)
        remote._cli = cli
        remote.set_logo_brightness(75)
        cli.call.assert_called_once_with('set_logo_brightness', 75)

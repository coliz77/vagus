"""Offline replay against the archived AML. No access to a physical device."""
import ctypes as C
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import build_release
import gpio_signed
import probe_acpi as acpi
import probe_intel as intel
import vagus_probe

BIOS = Path(__file__).resolve().parents[1] / 'bios' / 'analysis'
VERSIONS = ('SO6100_v0108', 'SO6120_v0300', 'SO6120_v0401')
# Synthetic POST allocations, deliberately unaligned. None are hardware defaults.
GNVS, SANV, TPNV, PNVA = 0x70100018, 0x70400121, 0x70300661, 0x70200218
RPL, PTL = 0xFD000000, 0x4000000000
RPL_COMM, PTL_COMM = RPL + 0x6E0000, PTL + 0x5B0000


def checksum(data):
    data[4:8] = len(data).to_bytes(4, 'little')
    data[9] = (data[9] - sum(data)) & 255
    return bytes(data)


def firmware(version, post=True):
    path = next((BIOS / version).glob('*DSDT*.aml'), None)
    if not path:
        raise unittest.SkipTest('optional archived test DSDT missing')
    data = bytearray(path.read_bytes())
    if not post:
        return bytes(data)
    for name, base, size in [('SANB', SANV, 0x1BC), ('TPNB', TPNV, 0x100),
                             ('PNVB', PNVA, 0x588), ('GNVS', GNVS, 0xD09)]:
        if name == 'GNVS':
            start = data.index(b'\x5b\x80GNVS\x00\x0c') + 8
            length = start + 5
        else:
            pattern = b'\x08' + name.encode() + b'\x0c'
            if pattern not in data:
                continue
            start = data.index(pattern) + 6
            length = start + 10
        data[start:start+4] = base.to_bytes(4, 'little')
        data[length:length+2] = size.to_bytes(2, 'little')
    return checksum(data)


def inventory(board, bdf=None):
    newer = board == 'SO6120'
    smbios = {'board': {'product': board},
              'system': {'sku': 'RZ09-0581' if newer else 'RZ09-0510',
                         'manufacturer': 'Razer', 'product': 'Blade 16'},
              'bios': {'version': '4.01', 'serial': 'private'}}
    root = {'vendor_id': '8086', 'hops': 1,
            'bdf': bdf or ('00:06.2' if newer else '00:01.0')}
    gpu = {'vendor_id': '10DE', 'root_port': root, 'dn_started': True,
           'last_power_state': 'D0'}
    return smbios, {'gpus': [{'vendor_id': '8086'}, gpu]}


def memory(board):
    if board == 'SO6120':
        # Community 2, group 1, pins 3 and 6. PAD_OWN format for revision 0x110.
        result = {(TPNV + 0x3A, 2): 12, (TPNV + 0x3C, 1): 4,
                  (TPNV + 0x44, 4): 0x11000883, (TPNV + 0x48, 1): 1,
                  (TPNV + 0x49, 4): 0x11000886, (TPNV + 0x4D, 1): 1,
                  (TPNV + 0x5D, 1): 6, (TPNV + 0x5E, 1): 2,
                  (PNVA + 0x118, 8): PTL}
        base = PTL_COMM
        regs = {0: 0x01100000, 0xC: 0x800, 0x920: 1, 0x950: 0, 0x298: 0,
                0x29C: 64, 0x2C4: 8, 0x178: 0, 0x184: 0}
    else:
        # Group 1, pins 3 and 6. PCH alternative in a different community.
        result = {(GNVS + 0xA43, 4): 0x05010003, (GNVS + 0xA47, 1): 0,
                  (GNVS + 0xA48, 4): 0x05010006, (GNVS + 0xA4C, 1): 0,
                  (SANV + 0x8B, 4): 0x05050006, (SANV + 0x8F, 1): 1,
                  (SANV + 0x91, 4): 0x05050003, (SANV + 0x95, 1): 1,
                  (PNVA + 0x9C, 4): RPL}
        base = RPL_COMM
        regs = {0: 0x00940000, 0xC: 0x700, 0x8C0: 0, 0x8F0: 1, 0x118: 0,
                0x11C: 0, 0x154: 64, 0xB0: 0}
    result.update({(base + offset, 4): value for offset, value in regs.items()})
    return result


class FirmwareTests(unittest.TestCase):
    def test_api_endianness_and_short_read(self):
        get = Mock(side_effect=[100, 99])
        with patch.object(C, 'WinDLL', create=True, return_value=Mock(GetSystemFirmwareTable=get)):
            with self.assertRaisesRegex(ValueError, 'dsdt_read_failed'):
                acpi.read_dsdt()
        self.assertEqual(get.call_args.args[:2], (0x41435049, 0x54445344))

    def test_static_placeholders_never_return_readable_addresses(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                meta, groups = acpi.inspect_dsdt(firmware(version, False), version[:6])
                self.assertTrue(groups)
                for name in acpi._LAYOUT[version[:6]]:
                    self.assertEqual(meta['regions'][name]['status'], 'placeholder')
                    self.assertIsNone(meta['regions'][name]['base'])

    def test_truncated_checksum_duplicate_field_and_package_changes(self):
        original = firmware(VERSIONS[0])
        for bad in (original[:35], original[:-1], original + b'!', b'SSDT' + original[4:],
                    original[:-1] + bytes([original[-1] ^ 1])):
            with self.assertRaises(ValueError):
                acpi.inspect_dsdt(bad, 'SO6100')
        for marker, replacement, name in [(b'P1PE ', b'P1XX ', 'GNVS'),
                                           (b'\x08PNVB', b'\x08PNVB\x08PNVB', 'PNVA'),
                                           (b'\x80SANV\0', b'\x80SANV\1', 'SANV')]:
            bad = checksum(bytearray(original.replace(marker, replacement, 1)))
            self.assertNotEqual(acpi.inspect_dsdt(bad, 'SO6100')[0]['regions'][name]['status'],
                                'verified')
        bad = bytearray(original)
        bad[bad.index(b'\x08GPCS\x12') + 14] ^= 1
        self.assertIsNone(acpi.inspect_dsdt(checksum(bad), 'SO6100')[1])

    def test_overlapping_and_short_regions(self):
        original = firmware(VERSIONS[2])
        for base, size, status in [(PNVA, 95, 'overlapping_regions'),
                                    (TPNV, 94, 'short_region'),
                                    (0xFFFF008B, 95, 'invalid_range')]:
            data = bytearray(original)
            start = data.index(b'\x08TPNB') + 6
            data[start:start+4] = base.to_bytes(4, 'little')
            data[start+10:start+12] = size.to_bytes(2, 'little')
            meta, _ = acpi.inspect_dsdt(checksum(data), 'SO6120')
            self.assertEqual(meta['regions']['TPNV']['status'], status)


class SignalTests(unittest.TestCase):
    def replay(self, version, *, changes=None, bdf=None, windows=None, state='D0'):
        board = version[:6]
        meta, groups = acpi.inspect_dsdt(firmware(version), board)
        _, devices = inventory(board, bdf)
        gpu = devices['gpus'][1]
        gpu['last_power_state'] = state
        data = memory(board)
        data.update(changes or {})
        self.reads = []

        def read(addr, width):
            self.reads.append((addr, width))
            value = data[addr, width]  # also rejects reads of the wrong width
            if value is None:
                raise OSError('simulated')
            return value

        return intel._measure(board, meta, groups, gpu,
                              {RPL_COMM, PTL_COMM} if windows is None else windows, read)

    def test_peg1_and_rp01_independent(self):
        report = self.replay(VERSIONS[0])
        self.assertEqual(report['status'], 'observed')
        self.assertEqual(report['port'], 'PEG1')
        self.assertEqual(report['nvs']['PWG0'], 0x05050003)
        self.assertEqual(report['pads']['P1RE']['HOSTSW_OWN'], 1)
        self.assertTrue(report['both_locks_clear'])
        self.assertTrue(report['matches_d0'])
        self.assertIsNone(report['high_mmio_observed'])
        self.assertEqual(report['pads']['PWG0']['status'], 'inactive')
        alt = RPL + 0x6D0000
        changes = {(alt + k, 4): v for k, v in
                   {0: 0x940000, 0xC: 0x700, 0x730: 1, 0x760: 0, 0x150: 8,
                    0xA0: 0, 0x110: 64, 0x114: 0}.items()}
        report = self.replay(VERSIONS[0], bdf='00:1C.0', windows={alt}, changes=changes)
        self.assertEqual(report['port'], 'RP01')
        self.assertEqual(report['pads']['HRG0']['PADCFG_LOCK'], 1)
        self.assertFalse(report['both_locks_clear'])
        self.assertTrue(report['matches_d0'])
        self.assertEqual(report['pads']['P1PE']['status'], 'inactive')
        self.assertNotIn((RPL_COMM, 4), self.reads)

    def test_panther_lake_both_versions_64_bit_and_locks(self):
        for version in VERSIONS[1:]:
            report = self.replay(version)
            self.assertEqual(report['nvs']['SBRG'], PTL)
            self.assertEqual(report['nvs']['P0DL'], 12)
            self.assertEqual(report['nvs']['P1SN'], 4)
            self.assertTrue(report['high_mmio_observed'])
            self.assertTrue(report['p2sb_mmio_readable'])
            self.assertEqual(report['pads']['TPWG']['addresses']['PADCFG_DW0'], 0x40005B0920)
            self.assertEqual(report['pads']['TRSG']['PADCFG_LOCK_TX'], 1)
            self.assertFalse(report['both_locks_clear'])
            self.assertTrue(report['matches_d0'])
            self.assertEqual(self.reads.count((PTL_COMM + 0x29C, 4)), 1)

    def test_no_mmio_on_bad_nvs_or_windows(self):
        for key, value in [((TPNV + 0x5D, 1), 1), ((TPNV + 0x5E, 1), 1),
                           ((TPNV + 0x44, 4), 0), ((TPNV + 0x48, 1), 255),
                           ((TPNV + 0x44, 4), 0xFFFFFFFF), ((TPNV + 0x44, 4), 0x1C03),
                           ((TPNV + 0x44, 4), 0x8FF), ((TPNV + 0x44, 4), 0x886),
                           ((PNVA + 0x118, 8), 0), ((PNVA + 0x118, 8), None)]:
            report = self.replay(VERSIONS[2], changes={key: value})
            self.assertIsNone(report['both_locks_clear'])
            self.assertNotIn((PTL_COMM, 4), self.reads)
        for windows in (set(), {PTL_COMM & 0xFFFFFFFF}):
            report = self.replay(VERSIONS[2], windows=windows)
            self.assertIsNone(report['high_mmio_observed'])
            self.assertNotIn((PTL_COMM, 4), self.reads)

    def test_windows_hint_never_substitutes_for_missing_or_mismatched_sbrg(self):
        for version, sbrg, offsets in [(VERSIONS[0], RPL, [0x69, 0x6A, 0x6B, 0x6D, 0x6E]),
                                       (VERSIONS[1], PTL, range(0x59, 0x5E))]:
            _, groups = acpi.inspect_dsdt(firmware(version), version[:6])
            windows = {sbrg + (off << 16) for off in offsets}
            self.assertEqual(intel._resource_hint(version[:6], groups, windows), sbrg)
            self.assertIsNone(intel._resource_hint(version[:6], groups, {min(windows)}))
        for value in (None, PTL + 0x10000):
            report = self.replay(VERSIONS[2], windows=windows,
                                 changes={(PNVA + 0x118, 8): value})
            self.assertIsNone(report['p2sb_mmio_readable'])
            self.assertFalse(any(address >= PTL for address, width in self.reads))

    def test_unknown_and_mismatched_levels(self):
        for offset, value in [(0, 0xFFFFFFFF), (0xC, 0x700), (0x920, 0xFFFFFFFF),
                              (0x298, 0xFFFFFFFF), (0x29C, None)]:
            report = self.replay(VERSIONS[1], changes={(PTL_COMM + offset, 4): value})
            self.assertIsNone(report['both_locks_clear'])
            if offset in (0x298, 0x29C):
                self.assertTrue(report['matches_d0'])
                self.assertEqual(report['pads']['TPWG']['HOSTSW_OWN'], 1)
                self.assertTrue(report['pads']['TPWG']['unknown'])
            else:
                self.assertIsNone(report['matches_d0'])
            self.assertEqual(report['status'], 'partial')
        for state in ('D3', None):
            self.assertIsNone(self.replay(VERSIONS[1], state=state)['matches_d0'])
        mismatch = self.replay(VERSIONS[1], changes={(PTL_COMM + 0x920, 4): 0})
        self.assertIs(mismatch['matches_d0'], False)

    def test_no_voltage_inference_for_unknown_output_or_owner(self):
        for offset, value, reason in ((0x920, 0x2001, 'gpio_output_unconfirmed'),
                                      (0x920, 0x101, 'gpio_output_unconfirmed'),
                                      (0x178, 1, 'host_ownership_unconfirmed')):
            report = self.replay(VERSIONS[1], changes={(PTL_COMM + offset, 4): value})
            self.assertIsNone(report['matches_d0'])
            self.assertEqual(report['d0_check_skipped'], reason)


class ProbeTests(unittest.TestCase):
    def prepare(self, board='SO6120', data=None):
        smbios, devices = inventory(board)
        self.enterContext(patch.object(intel.gpu_profiles, 'read_smbios', return_value=smbios))
        self.enterContext(patch.object(intel.probe_devices, 'collect_devices', return_value=devices))
        self.enterContext(patch.object(acpi, 'read_dsdt', return_value=data or firmware(VERSIONS[2])))
        self.enterContext(patch.object(intel.probe_resources, 'gpio_windows', return_value={PTL_COMM}))
        self.driver_check = self.enterContext(patch.object(gpio_signed, 'inpout_problem', return_value=''))
        self.kernel = Mock()
        self.kernel.CreateFileW.return_value = 123
        self.kernel.IsUserAnAdmin.return_value = 1
        self.enterContext(patch.object(C, 'WinDLL', create=True, return_value=self.kernel))
        return smbios, devices

    def test_gate_and_no_hardware_open(self):
        smbios, devices = self.prepare()
        self.assertEqual(intel.collect(basic=True)['intel']['status'], 'basic_only')
        root = devices['gpus'][1]['root_port']
        with patch.dict(root, hops=2):
            self.assertEqual(intel.collect()['intel']['status'], 'unsupported_root_port')
        with patch.dict(root, bdf='00:1C.0'):
            self.assertEqual(intel.collect()['intel']['status'], 'unsupported_root_port')
        with patch.dict(smbios['system'], manufacturer='Other'):
            self.assertEqual(intel.collect()['intel']['status'], 'smbios_mismatch')
        with patch.dict(smbios['board'], product='SO6110'):
            self.assertEqual(intel.collect()['intel']['status'], 'not_intel_blade')
        with patch.object(acpi, 'read_dsdt', return_value=firmware(VERSIONS[2], False)):
            self.assertEqual(intel.collect()['intel']['status'], 'unverified_primary_region')
        self.kernel.IsUserAnAdmin.return_value = 0
        self.assertEqual(intel.collect()['intel']['status'], 'requires_admin')
        self.driver_check.assert_not_called()
        self.kernel.IsUserAnAdmin.return_value = 1
        self.driver_check.return_value = 'untrusted'
        self.assertEqual(intel.collect()['intel']['status'], 'trusted_driver_unavailable')
        self.kernel.CreateFileW.assert_not_called()

    def test_driver_mock_64bit_no_writes_release_even_on_failure(self):
        self.prepare()
        data = memory('SO6120')
        opened, released = [], []
        views = {}

        def ioctl(handle, code, req, size, out, n, done, overlap):
            req = req._obj
            if code == gpio_signed.IOCTL_MAP:
                opened.append(req.physical)
                req.address = 0x10000000 + len(opened) * 0x100000
                req.section = len(opened)
                views[req.address] = req.physical
                done._obj.value = size
            else:
                self.assertEqual(code, gpio_signed.IOCTL_UNMAP)
                released.append(views.pop(req.address))
            return 1

        def copy(handle, ptr, buf, size, done):
            self.assertEqual(handle, -1)
            base = max(v for v in views if v <= ptr)
            buf._obj.value = data[views[base] + ptr - base, size]
            done._obj.value = size
            return 1

        self.kernel.DeviceIoControl.side_effect = ioctl
        self.kernel.ReadProcessMemory.side_effect = copy
        report = intel.collect()
        self.assertEqual(report['intel']['status'], 'observed')
        self.assertNotIn('private', json.dumps(report))
        self.assertEqual(self.kernel.CreateFileW.call_args.args[1], 0x80000000)
        self.assertTrue(any(address > 0xFFFFFFFF for address in opened))
        self.assertEqual(opened[::-1], released)
        self.kernel.CloseHandle.assert_called_once_with(123)
        self.kernel.ReadProcessMemory.side_effect = OSError('failed')
        self.assertEqual(intel.collect()['intel']['status'], 'partial')
        self.assertFalse(views)
        self.assertEqual(self.kernel.CloseHandle.call_count, 2)

    def test_json_default_and_new_file_only(self):
        self.prepare()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(vagus_probe.main(['--basic']), 0)
        self.assertTrue(json.loads(output.getvalue())['read_only'])
        with TemporaryDirectory() as folder:
            filename = Path(folder) / 'report.json'
            args = ['--basic', '--output', str(filename)]
            self.assertEqual(vagus_probe.main(args), 0)
            first = filename.read_bytes()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(vagus_probe.main(args), 1)
            self.assertEqual(filename.read_bytes(), first)
        self.kernel.CreateFileW.assert_not_called()

    def test_release_contains_probe(self):
        for name in ('probe_devices.py', 'probe_resources.py', 'probe_acpi.py', 'probe_intel.py',
                     'vagus_probe.py', 'vagus-probe.cmd', 'blade_models.py'):
            self.assertIn(name, build_release.FILES)

    def test_portable_package_imports_without_application_or_site_packages(self):
        self.assertTrue(set(build_release.PROBE_FILES) <= set(build_release.FILES))
        with TemporaryDirectory() as folder:
            for name in build_release.PROBE_FILES:
                if name.endswith('.py'):
                    (Path(folder) / name).write_bytes(build_release._payload(build_release.ROOT, name))
            subprocess.run([sys.executable, '-B', '-E', '-S', '-c', 'import probe_intel, vagus_probe'],
                           cwd=folder, check=True, timeout=10)


class WebviewProbeExportTests(unittest.TestCase):
    def test_export_hardware_probe_writes_utf8_json_and_delegates_rpc(self):
        import webview_app as web

        sample = {
            'schema_version': 1,
            'probe': 'vagus-probe',
            'read_only': True,
            'baseboard': 'SO6120/Test\\Path',
            'bios_version': '4.01',
            'devices': {
                'gpus': [{'vendor_id': '8086'}, {'vendor_id': '10DE', 'bdf': '01:00.0'}],
                'razer_hid': ['1532:02B7'],
                'blade_hid_candidates': ['1532:02B7'],
                'errors': [],
            },
            'intel': {'status': 'basic_only'},
        }
        ctrl = object.__new__(web._AppController)
        ctrl.backends = {'probe_intel': Mock(collect=Mock(return_value=dict(sample)))}
        ctrl._log_error = Mock()

        with TemporaryDirectory() as folder:
            res = ctrl.export_hardware_probe(basic=True, output_dir=folder, reveal=False)
            self.assertTrue(res['ok'])
            out_path = Path(res['path'])
            self.assertTrue(out_path.is_file())
            self.assertEqual(out_path.parent, Path(folder))
            self.assertRegex(out_path.name, r'^vagus-probe-SO6120TestPath-\d{8}-\d{6}-[0-9a-f]{4}\.json$')
            loaded = json.loads(out_path.read_text(encoding='utf-8'))
            self.assertTrue(loaded['read_only'])
            self.assertIsInstance(loaded['elapsed_ms'], int)
            self.assertEqual(res['intel_status'], 'basic_only')
            self.assertEqual(res['blade_hid_candidates'], ['1532:02B7'])
            self.assertIn('basic_only', res['summary'])
            ctrl.backends['probe_intel'].collect.assert_called_once_with(basic=True)

            # Explorer delegation is best-effort and only invokes explorer.exe /select,<path>
            fake_ctrl = Mock()
            fake_ctrl.export_hardware_probe.return_value = res
            api = web.Api(fake_ctrl)
            self.assertEqual(api.export_hardware_probe(True), res)
            fake_ctrl.export_hardware_probe.assert_called_once_with(basic=True)

            fake_cli = Mock()
            fake_cli.call.return_value = res
            remote = web.RemoteApi(fake_cli)
            self.assertEqual(remote.export_hardware_probe(False), res)
            fake_cli.call.assert_called_once_with('export_hardware_probe', False)

    def test_export_hardware_probe_logs_and_returns_error_on_failure(self):
        import webview_app as web

        ctrl = object.__new__(web._AppController)
        ctrl.backends = {'probe_intel': Mock(collect=Mock(side_effect=RuntimeError('boom\ndetail')))}
        ctrl._log_error = Mock()

        res = ctrl.export_hardware_probe(reveal=False)
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'boom')
        ctrl._log_error.assert_called_once()
        self.assertEqual(ctrl._log_error.call_args.args[0], 'probe.export')

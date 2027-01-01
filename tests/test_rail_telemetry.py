"""Read-only rail telemetry, PIN_STS readback and sensor compatibility tests."""
import ctypes as C
from unittest import TestCase
from unittest.mock import Mock, patch
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import struct

import gpio_signed
import gpu_mode_board
import rail_telemetry
import system_monitor


def _tpnv(ptof=1):
    raw = bytearray(rail_telemetry.TPNV_SIZE)
    struct.pack_into('<I', raw, 0x20, 0xE0000000)
    struct.pack_into('<I', raw, 0x2C, 0x12345678)
    raw[0x44] = ptof
    return bytes(raw)


def _gpp9(link_up=True, power_state=0, width=8, speed=4, max_width=8, max_speed=4):
    raw = bytearray(rail_telemetry.GPP9_SIZE)
    struct.pack_into('<I', raw, 0x00, 0x150B1022)
    struct.pack_into('<H', raw, 0x04, 0x0007)
    struct.pack_into('<H', raw, 0x54, power_state)
    struct.pack_into('<H', raw, 0x62, 0x0001)
    struct.pack_into('<I', raw, 0x64, (0x70 << 24) | (max_width << 4) | max_speed)
    link_status = 0x2000 | (width << 4) | speed if link_up else 0
    struct.pack_into('<H', raw, 0x6A, link_status)
    struct.pack_into('<H', raw, 0x68, 0x0040)  # Common Clock Configuration only.
    struct.pack_into('<H', raw, 0x70, 0x1028)  # Slot Control: DLLSCE + hot-plug bits.
    struct.pack_into('<I', raw, 0x80, 0x0400)
    return bytes(raw)


class TelemetryDecodeTests(TestCase):
    def test_tpnv_decode(self):
        info = rail_telemetry.decode_tpnv(_tpnv(ptof=1))
        self.assertEqual(info['ebas'], '0xE0000000')
        self.assertEqual(info['hyss'], '0x12345678')
        self.assertEqual(info['ptof'], 1)
        self.assertEqual(info['timings']['TM02'], 0)
        self.assertEqual(info['effective_ms'], {'TM02': 10, 'TM03': 100, 'TM04': 10})
        self.assertEqual(len(info['raw_hex']), rail_telemetry.TPNV_SIZE * 2)

    def test_gpp9_decode(self):
        info = rail_telemetry.decode_gpp9(_gpp9(link_up=True, power_state=0))
        self.assertTrue(info['identity_ok'])
        self.assertEqual(info['vendor_device'], '1022:150B')
        self.assertEqual(info['power_state'], 'D0')
        self.assertTrue(info['correctable_error'])
        self.assertEqual(info['link_capabilities']['max_speed_code'], 4)
        self.assertEqual(info['link_capabilities']['max_width'], 8)
        self.assertEqual(info['link_capabilities']['port_number'], 0x70)
        self.assertEqual(info['link_status']['speed_code'], 4)
        self.assertEqual(info['link_status']['width_code'], 8)
        self.assertTrue(info['link_status']['link_up'])
        self.assertFalse(info['link_control']['rcb'])
        self.assertFalse(info['link_control']['link_disable'])
        self.assertFalse(info['link_control']['retrain'])
        self.assertTrue(info['link_control']['common_clock'])
        self.assertFalse(info['link_control']['extended_sync'])
        self.assertTrue(info['slot_control']['dll_state_changed_enable'])
        self.assertTrue(info['devctl2']['ltr_enable'])

    def test_gpp9_link_control_uses_standard_pcie_bits(self):
        raw = bytearray(_gpp9())
        struct.pack_into('<H', raw, 0x68, 0x0008)
        info = rail_telemetry.decode_gpp9(raw)
        self.assertTrue(info['link_control']['rcb'])
        self.assertFalse(info['link_control']['link_disable'])
        self.assertFalse(info['link_control']['retrain'])

        struct.pack_into('<H', raw, 0x68, 0x00F0)
        info = rail_telemetry.decode_gpp9(raw)
        self.assertTrue(info['link_control']['link_disable'])
        self.assertTrue(info['link_control']['retrain'])
        self.assertTrue(info['link_control']['common_clock'])
        self.assertTrue(info['link_control']['extended_sync'])

        struct.pack_into('<H', raw, 0x68, 0x0300)
        info = rail_telemetry.decode_gpp9(raw)
        self.assertTrue(info['link_control']['clock_pm'])
        self.assertTrue(info['link_control']['hw_autonomous_width_disable'])

    def test_gpp9_link_down_and_identity_mismatch(self):
        down = rail_telemetry.decode_gpp9(_gpp9(link_up=False, power_state=3))
        self.assertEqual(down['power_state'], 'D3')
        self.assertFalse(down['link_status']['link_up'])
        raw = bytearray(rail_telemetry.GPP9_SIZE)
        struct.pack_into('<I', raw, 0, 0xFFFFFFFF)
        bad = rail_telemetry.decode_gpp9(raw)
        self.assertFalse(bad['identity_ok'])
        self.assertEqual(bad['vendor_device'], 'FFFF:FFFF')

    def test_snapshot_skips_without_confirmed_identity(self):
        reader = Mock()
        out = rail_telemetry.snapshot(identity={}, reader=reader)
        self.assertFalse(out['available'])
        self.assertEqual(out['skipped'], 'so6110_identity_unconfirmed')
        reader.assert_not_called()
        self.assertEqual(rail_telemetry.snapshot(reader=reader)['skipped'],
                         'so6110_identity_unconfirmed')
        reader.assert_not_called()

    def test_snapshot_reads_after_identity_confirmed(self):
        calls = []

        def reader(address, size):
            calls.append((address, size))
            return _tpnv() if address == rail_telemetry.TPNV_BASE else _gpp9()

        out = rail_telemetry.snapshot(identity={'target_root_identity': 'CONFIRMED'}, reader=reader)
        self.assertTrue(out['available'])
        self.assertEqual(out['tpnv']['ptof'], 1)
        self.assertTrue(out['gpp9']['link_status']['link_up'])
        self.assertEqual(calls, [(rail_telemetry.GPP9_BASE, rail_telemetry.GPP9_SIZE),
                                 (rail_telemetry.TPNV_BASE, rail_telemetry.TPNV_SIZE)])

    def test_snapshot_root_instance_gate_and_errors(self):
        reader = Mock(side_effect=OSError('no driver'))
        out = rail_telemetry.snapshot(
            root_instance=r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\gpu', reader=reader)
        self.assertFalse(out['available'])
        self.assertEqual(out['skipped'], 'so6110_identity_unconfirmed')
        reader.assert_not_called()
        out = rail_telemetry.snapshot(
            root_instance=r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\root', reader=reader)
        self.assertFalse(out['available'])
        self.assertEqual(len(out['errors']), 1)
        reader.assert_called_once_with(rail_telemetry.GPP9_BASE, rail_telemetry.GPP9_SIZE)

    def test_gpp9_mismatch_prevents_tpnv_read(self):
        reader = Mock(return_value=bytes(rail_telemetry.GPP9_SIZE))
        out = rail_telemetry.snapshot(identity={'target_root_identity': 'CONFIRMED'}, reader=reader)
        self.assertFalse(out['available'])
        reader.assert_called_once_with(rail_telemetry.GPP9_BASE, rail_telemetry.GPP9_SIZE)

    def test_real_reader_uses_only_verified_inpout_path(self):
        with patch.object(gpio_signed, 'supported', return_value=True), \
                patch.object(gpio_signed, 'read_physical', side_effect=[_gpp9(), _tpnv()]) as read:
            result = rail_telemetry.snapshot(identity={'target_root_identity': 'CONFIRMED'})
        self.assertTrue(result['available'])
        self.assertEqual(result['backend'], 'inpoutx64')
        self.assertEqual(read.call_count, 2)


class LinkWaitTests(TestCase):
    def _clock(self):
        state = {'now': 0.0}
        return state, lambda: state['now']

    def test_polls_until_link_down(self):
        state, clock = self._clock()
        sequence = iter((True, True, False))
        calls = []

        def reader(address, size):
            calls.append(address)
            return _gpp9(next(sequence))

        out = rail_telemetry.wait_link_down(
            identity={'target_root_identity': 'CONFIRMED'}, reader=reader,
            timeout=0.5, interval=0.05, sleep=lambda dt: state.update(now=state['now'] + dt),
            clock=clock)
        self.assertTrue(out['available'])
        self.assertFalse(out['link_up'])
        self.assertEqual(out['samples'], 3)
        self.assertEqual(calls, [rail_telemetry.GPP9_BASE] * 3)

    def test_timeout_is_bounded(self):
        state, clock = self._clock()
        calls = []

        def reader(address, size):
            calls.append(address)
            return _gpp9(True)

        out = rail_telemetry.wait_link_down(
            identity={'target_root_identity': 'CONFIRMED'}, reader=reader,
            timeout=0.2, interval=0.05, sleep=lambda dt: state.update(now=state['now'] + dt),
            clock=clock)
        self.assertTrue(out['available'])
        self.assertTrue(out['timed_out'])
        self.assertTrue(out['link_up'])
        self.assertEqual(len(calls), out['samples'])
        self.assertLessEqual(out['samples'], 5)

    def test_skipped_identity_never_reads(self):
        reader = Mock()
        out = rail_telemetry.wait_link_down(identity={}, reader=reader)
        self.assertFalse(out['available'])
        self.assertEqual(out['skipped'], 'so6110_identity_unconfirmed')
        reader.assert_not_called()

    def test_training_must_finish_before_a_down_sample(self):
        for status in (0x0800, 0x2800):
            with self.subTest(status=status):
                training = bytearray(_gpp9(False))
                struct.pack_into('<H', training, 0x6A, status)
                state, clock = self._clock()
                out = rail_telemetry.wait_link_down(
                    identity={'target_root_identity': 'CONFIRMED'},
                    reader=Mock(side_effect=[training, _gpp9(False)]),
                    sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
                self.assertTrue(out['link_down'])
                self.assertEqual(out['samples'], 2)

    def test_timeout_never_sleeps_past_deadline_even_during_training(self):
        for timeout in (0.5, 0.123):
            with self.subTest(timeout=timeout):
                state, clock = self._clock()
                raw = bytearray(_gpp9(False))
                struct.pack_into('<H', raw, 0x6A, 0x0800)
                out = rail_telemetry.wait_link_down(
                    identity={'target_root_identity': 'CONFIRMED'}, reader=Mock(return_value=raw),
                    timeout=timeout, sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
                self.assertTrue(out['timed_out'])
                self.assertFalse(out['link_down'])
                self.assertLessEqual(state['now'], timeout)


class FakeTransport:
    def __init__(self, values):
        self.regs = dict(values)

    def read(self, offset):
        return self.regs[offset]

    def write(self, offset, value):
        old = self.regs[offset]
        self.regs[offset] = (value & 0xC0) | (old & 0x3E) | (0x01 if value & 0x40 else 0)


class PhysicalReadTests(TestCase):
    @staticmethod
    def fake_mapping(region):
        mapped = object.__new__(gpio_signed.InpOutTransport)
        mapped.handle, mapped._region, mapped._address = None, region, 0x10000
        mapped.section = None
        return mapped

    def test_only_exact_telemetry_requests_can_open_driver(self):
        with patch.object(gpio_signed, 'InpOutTransport') as opened:
            for base, size in gpio_signed._BLOCKS.values():
                for request in ((base - 1, size), (base + 1, size), (base, size + 1),
                                (base, size - 1), (base, True), (float(base), size),
                                (gpio_signed.GPIO_BASE, 1), (0x20003, 5)):
                    with self.subTest(request=request), self.assertRaises(gpio_signed.GpioError):
                        gpio_signed.read_physical(*request)
            opened.assert_not_called()

    def test_fixed_reads_never_touch_unused_pci_fields_or_past_tpnv(self):
        for region, (base, length) in gpio_signed._BLOCKS.items():
            mapped = self.fake_mapping(region)
            start = mapped._address + base % gpio_signed.READ_ALIGN
            reads = []

            def read(address, size):
                reads.append((address - start, size))
                return b'X' * size

            with patch.object(gpio_signed, 'InpOutTransport', return_value=mapped) as opened, \
                    patch.object(gpio_signed.C, 'string_at', side_effect=read), \
                    patch.object(gpio_signed.C, 'c_uint32') as scalar:
                def dword(address):
                    data = read(address, 4)
                    return Mock(value=gpio_signed.GPP9_VENDOR_DEVICE if address == start
                                else int.from_bytes(data, 'little'))
                scalar.from_address.side_effect = dword
                data = gpio_signed.read_physical(base, length)
            opened.assert_called_once_with(region=region)
            self.assertEqual(len(data), length)
            if region == 'tpnv':
                self.assertEqual(reads, [(i, 4) for i in range(0, 76, 4)] + [(76, 1)])
                self.assertEqual(data, b'X' * length)
            else:
                self.assertEqual(reads, [(i, 4) for i in (0, 4, 0x54, 0x60, 0x64, 0x68, 0x70, 0x80)])
                self.assertEqual(data[:4], gpio_signed.GPP9_VENDOR_DEVICE.to_bytes(4,'little'))
                self.assertEqual(data[4:].count(b'X'), 28)
                self.assertEqual(data[8:0x54], bytes(0x54 - 8))

    def test_gpio_and_telemetry_are_separate(self):
        with patch.object(gpio_signed.C, 'string_at') as read, patch.object(gpio_signed.C, 'memmove') as write:
            for region, offset in [('gpio', 0), ('gpio', 0x1527), ('gpp9', 0x1526), ('tpnv', 0x15A2)]:
                mapped = self.fake_mapping(region)
                with self.assertRaises(gpio_signed.GpioError):
                    mapped.read(offset)
                with self.assertRaises(gpio_signed.GpioError):
                    mapped.write(offset, 0x80)
            with self.assertRaises(gpio_signed.GpioError):
                self.fake_mapping('gpio').read_block()
            read.assert_not_called()
            read.return_value = b'\xd5'
            with self.assertRaises(gpio_signed.GpioError):
                self.fake_mapping('gpio').write(0x1526, 0x80)
            write.assert_not_called()

    def test_gpp9_aligned_whitelist_and_identity_guard(self):
        buf = (C.c_ubyte * 0x100)()
        raw = bytearray(0x100)
        struct.pack_into('<I', raw, 0x00, gpio_signed.GPP9_VENDOR_DEVICE)
        struct.pack_into('<H', raw, 0x04, 0x0400)
        struct.pack_into('<H', raw, 0x54, 0x0000)
        struct.pack_into('<H', raw, 0x62, 0x0003)  # CEDR + bit 1
        struct.pack_into('<H', raw, 0x68, 0x0040)  # Common Clock
        struct.pack_into('<H', raw, 0x6A, 0x2084)  # DLLLA + Gen4 x8
        struct.pack_into('<H', raw, 0x70, 0x1028)
        C.memmove(buf, bytes(raw), 0x100)

        mapped = self.fake_mapping('gpp9')
        mapped._address = C.addressof(buf) - (gpio_signed.GPP9_BASE & (gpio_signed.READ_ALIGN - 1))

        self.assertEqual(mapped.read_gpp9_u16(0x68), 0x0040)
        self.assertEqual(mapped.read_gpp9_u16(0x6A), 0x2084)
        self.assertEqual(mapped.read_gpp9_u16(0x70), 0x1028)
        for bad_off in (0x00, 0x64, 0x80, '68', True):
            with self.subTest(bad_off=bad_off), self.assertRaises(gpio_signed.GpioError):
                mapped.read_gpp9_u16(bad_off)

        with self.assertRaises(gpio_signed.GpioError):
            self.fake_mapping('gpio').read_gpp9_u16(0x68)
        with self.assertRaises(gpio_signed.GpioError):
            self.fake_mapping('gpio').write_gpp9_u16(0x68, 0x0050)
        for bad_off, bad_val in ((0x00, 0), (0x64, 0), (0x70, 0x0028), (0x80, 0),
                                 (0x62, 0x0000), (0x62, 0x0002), (0x62, 0x0003),
                                 (0x68, 0x0060), (0x68, 0x0000), (0x68, -1), (0x68, 0x10000), (0x68, True)):
            with self.subTest(bad_off=bad_off, bad_val=bad_val), self.assertRaises(gpio_signed.GpioError):
                mapped.write_gpp9_u16(bad_off, bad_val)

        mapped.write_gpp9_u16(0x68, 0x0050)
        self.assertEqual(mapped.read_gpp9_u16(0x68), 0x0050)
        mapped.write_gpp9_u16(0x68, 0x0040)
        self.assertEqual(mapped.read_gpp9_u16(0x68), 0x0040)
        mapped.write_gpp9_u16(0x62, 0x0001)
        self.assertEqual(mapped.read_gpp9_u16(0x62), 0x0001)

        struct.pack_into('<I', buf, 0x00, 0xFFFFFFFF)
        with self.assertRaisesRegex(gpio_signed.GpioError, '身份不匹配'):
            mapped.read_gpp9_u16(0x68)
        with self.assertRaisesRegex(gpio_signed.GpioError, '身份不匹配'):
            mapped.write_gpp9_u16(0x62, 0x0001)


class _FakeGpp9LinkTransport:
    def __init__(self, *, dev_status=0, link_ctrl=0x0040, link_status=0x2084, slot_ctrl=0x1028,
                 poll_statuses=None, sticky_cedr=False):
        self.regs = {0x04: 0x0400, 0x54: 0x0000, 0x62: dev_status,
                     0x68: link_ctrl, 0x6A: link_status, 0x70: slot_ctrl}
        self.poll_statuses = list(poll_statuses or [])
        self.sticky_cedr = sticky_cedr
        self.writes = []

    def read_gpp9_u16(self, offset):
        if offset == 0x6A and self.poll_statuses:
            val = self.poll_statuses.pop(0)
            self.regs[0x6A] = val
            return val
        return self.regs[offset]

    def write_gpp9_u16(self, offset, value):
        self.writes.append((offset, value))
        if offset == 0x62:
            if not self.sticky_cedr:
                self.regs[0x62] &= ~value
        else:
            self.regs[offset] = value

    def close(self):
        pass


class Gpp9LinkControlTests(TestCase):
    def _clock(self):
        state = {'now': 0.0}
        return state, lambda: state['now']

    def test_disable_link_sets_bit_and_polls_down(self):
        state, clock = self._clock()
        t = _FakeGpp9LinkTransport(
            link_ctrl=0x0040, link_status=0x2084, poll_statuses=[0x2084, 0x2081, 0x0081])
        ctrl = gpio_signed.Gpp9LinkControl(
            transport=t, sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
        res = ctrl.disable_link(timeout=0.5)
        self.assertTrue(res['write']['link_disable'])
        self.assertTrue(res['poll_down']['reached'])
        self.assertEqual(t.writes, [(0x68, 0x0050)])

    def test_enable_link_normal_x8_clears_disable_and_cedr(self):
        state, clock = self._clock()
        t = _FakeGpp9LinkTransport(dev_status=0x0003, link_ctrl=0x0050, link_status=0x0081,
                                   poll_statuses=[0x0081, 0x2084])
        ctrl = gpio_signed.Gpp9LinkControl(
            transport=t, sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
        res = ctrl.enable_link(timeout=0.5, expected_width=8)
        self.assertFalse(res['release']['link_disable'])
        self.assertEqual(res['poll_up']['link_status']['width_code'], 8)
        self.assertNotIn('width_retry', res)
        self.assertNotIn('cedr_warning', res)
        self.assertEqual(t.writes, [(0x68, 0x0040), (0x62, 0x0001)])
        # Only bit 0 (0x0001) was cleared; bit 1 (0x0002) remained untouched.
        self.assertEqual(t.regs[0x62], 0x0002)

    def test_enable_link_degraded_x4_performs_single_bounded_retry(self):
        for retry_width, expected_after in ((0x2084, 8), (0x2044, 4)):
            with self.subTest(retry_width=retry_width):
                state, clock = self._clock()
                t = _FakeGpp9LinkTransport(
                    link_ctrl=0x0050, link_status=0x0041,
                    poll_statuses=[0x0041, 0x2044, 0x0041, retry_width])
                ctrl = gpio_signed.Gpp9LinkControl(
                    transport=t, sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
                res = ctrl.enable_link(timeout=0.5, expected_width=8, retry_degraded=True)
                self.assertEqual(res['width_retry']['initial_width'], 4)
                self.assertEqual(res['width_retry']['poll_up']['link_status']['width_code'], expected_after)
                self.assertEqual(t.writes, [(0x68, 0x0040), (0x68, 0x0050), (0x68, 0x0040)])

    def test_enable_link_warns_when_cedr_reasserts(self):
        state, clock = self._clock()
        t = _FakeGpp9LinkTransport(dev_status=0x0001, link_ctrl=0x0050, link_status=0x0081,
                                   poll_statuses=[0x0081, 0x2084], sticky_cedr=True)
        ctrl = gpio_signed.Gpp9LinkControl(
            transport=t, sleep=lambda dt: state.update(now=state['now'] + dt), clock=clock)
        res = ctrl.enable_link(timeout=0.5, expected_width=8)
        self.assertTrue(res['cedr_clear']['was_set'])
        self.assertTrue(res['cedr_clear']['reasserted'])
        self.assertIn('CEDR', res['cedr_warning'])


class GpioPinStatusTests(TestCase):
    def test_decode_reports_pin_status(self):
        self.assertEqual(gpio_signed.decode(0xD5)['pin_status'], 'high')
        self.assertEqual(gpio_signed.decode(0x94)['pin_status'], 'low')

    def test_cut_and_restore_verify_pin_status(self):
        transport = FakeTransport({0x1526: 0xD5, 0x15A2: 0xC5})
        gpio = gpio_signed.InpOutGpio(transport=transport, sleep=lambda _: None)
        cut = gpio.cut()
        self.assertEqual(cut['after'], {9: 0x94, 40: 0x84})
        self.assertEqual(cut['readbacks'][-1]['values'], {9: 0x94, 40: 0x84})
        restored = gpio.restore()
        self.assertEqual(restored['after'], {9: 0xD5, 40: 0xC5})
        self.assertEqual(restored['readbacks'][-1]['values'], {9: 0xD5, 40: 0xC5})

    def test_pin_status_mismatch_rejects_write(self):
        class StuckHigh(FakeTransport):
            def write(self, offset, value):
                old = self.regs[offset]
                self.regs[offset] = (value & 0xC0) | (old & 0x3E) | 0x01

        transport = StuckHigh({0x1526: 0xD5, 0x15A2: 0xC5})
        gpio = gpio_signed.InpOutGpio(transport=transport, sleep=lambda _: None)
        with self.assertRaisesRegex(gpio_signed.GpioError, '引脚回读不符'):
            gpio.write(40, False)


class DriverInfoCacheTests(TestCase):
    def test_driver_info_reuses_verification_until_file_changes(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'inpoutx64.sys'
            path.write_bytes(b'one')
            with patch.object(gpio_signed, 'DRIVER_PATH', path), \
                    patch.object(gpio_signed, 'signed_file', return_value=True) as signed, \
                    patch.dict(gpio_signed._DRIVER_CACHE, {'key': None, 'info': None}):
                first = gpio_signed.driver_info()
                second = gpio_signed.driver_info()
                self.assertEqual(first, second)
                signed.assert_called_once_with(path)
                stat = path.stat()
                path.write_bytes(b'two')
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertNotEqual(first['sha256'], gpio_signed.driver_info()['sha256'])
                self.assertEqual(signed.call_count, 2)

    def test_both_transports_require_hash_signature_service_and_device(self):
        approved = dict(exists=True, signed=True, sha256=next(iter(gpio_signed.INPOUT_SHA256)))
        with patch.object(gpio_signed, 'supported', return_value=True), \
                patch.object(gpio_signed, 'driver_info') as info, \
                patch.object(gpio_signed, '_inpout_device_present') as registered, \
                patch.object(gpio_signed.C, 'WinDLL', create=True) as kernel:
            for changes, reason in [({'exists': False}, '未安装'), ({'signed': False}, '签名'),
                                    ({'sha256': '0' * 64}, 'SHA-256'), ({}, '未运行')]:
                info.return_value = dict(approved, **changes)
                registered.return_value = False
                for constructor in (gpio_signed.InpOutTransport, gpu_mode_board.PortTransport):
                    with self.subTest(reason=reason, transport=constructor), self.assertRaisesRegex(RuntimeError, reason):
                        constructor()
            kernel.assert_not_called()
            registered.return_value = True
            self.assertEqual(gpio_signed.inpout_problem(), '')

    def test_missing_inpout_disables_physical_power_without_a_fallback(self):
        with patch.object(gpio_signed, 'driver_info', return_value={'exists': False}), \
                patch.object(gpio_signed, 'supported', return_value=True), \
                patch.object(gpio_signed.C, 'WinDLL', create=True) as kernel:
            self.assertFalse(gpio_signed.backend_present())
            self.assertIn('InpOutx64', gpio_signed.backend_problem())
            with self.assertRaisesRegex(gpio_signed.GpioError, 'InpOutx64'):
                gpio_signed.open_transport()
            kernel.assert_not_called()


class SensorCompatibilityTests(TestCase):
    def test_tray_skips_gpio_when_idle_or_backend_missing(self):
        identity = {'target_root_identity': 'CONFIRMED', 'nvidia_functions': [
            r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\TEST']}
        api = Mock()
        api._status.return_value = dict(status_known=True, problem_code=22,
                                        has_problem=True, started=False)
        for pending in (False, True):
            sensor = system_monitor.GpuSensor(clock=lambda: 100.0)
            with self.subTest(pending=pending), \
                    patch('gpu_runtime.WindowsDevices', return_value=api), \
                    patch('gpu_power_state.WindowsPowerData', return_value=Mock()), \
                    patch('device_identity.get_identity', return_value=identity), \
                    patch('gpu_domain.read_session', return_value={'pending': pending}), \
                    patch.object(gpio_signed, 'backend_present', return_value=False) as check, \
                    patch.object(gpio_signed, 'snapshot') as pins:
                self.assertEqual(sensor._running(), 'disabled')
                self.assertEqual(check.call_count, int(pending))
                pins.assert_not_called()

    def test_unconfirmed_identity_skips_gpio_probe(self):
        sensor = system_monitor.GpuSensor(clock=lambda: 100.0)
        identity = {'target_root_identity': 'UNKNOWN', 'nvidia_functions': []}
        with patch('gpu_runtime.WindowsDevices', return_value=Mock()), \
                patch('gpu_power_state.WindowsPowerData', return_value=Mock()), \
                patch('device_identity.get_identity', return_value=identity), \
                patch('gpu_power.classify_gpio') as classify:
            self.assertEqual(sensor._running(), 'missing')
            classify.assert_not_called()

"""SO6110 host and driver eligibility tests with no hardware access."""
from unittest import TestCase
from unittest.mock import patch

import device_identity
import gpio_signed
import gpu_domain
import gpu_power
import gpu_profiles
import gpu_runtime
import rail_telemetry


ROOT = r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\PORT'
IDENTITY = dict(target_root_identity='CONFIRMED', target_root=[
    dict(InstanceId=ROOT, LocationPaths=['PCIROOT(0)#PCI(0301)'],
         parent_instance=r'ACPI\PNP0A08\0')])


class DeviceGateTests(TestCase):
    def setUp(self):
        gpio_signed._verified_host_root.cache_clear()
        self.addCleanup(gpio_signed._verified_host_root.cache_clear)
        self.devices = self.enterContext(patch.object(gpu_runtime, 'WindowsDevices')).return_value
        self.devices.snapshot.return_value = {
            'root_identity': IDENTITY,
            'devices': [dict(instance_id=r'PCI\VEN_1002&DEV_150E&SUBSYS_300E1A58&REV_00\IGPU',
                             pci_identity=gpu_runtime.AMD)]}
        self.smbios = self.enterContext(patch.object(gpu_profiles, 'read_smbios', return_value={
            'system': {'manufacturer': 'Razer', 'product': 'Blade 16', 'sku': 'RZ09-0528'},
            'board': {'product': 'SO6110'}, 'bios': {'version': '2.02'}}))

    def test_known_powered_off_host_and_fresh_mismatch(self):
        self.assertTrue(gpio_signed.supported(IDENTITY))
        self.assertTrue(gpio_signed.supported(root_instance=ROOT))
        self.assertFalse(gpio_signed.supported({'target_root_identity': 'UNKNOWN'}))
        self.assertFalse(gpio_signed.supported(root_instance=ROOT + 'other'))
        self.devices.snapshot.assert_called_once()

    def test_unregistered_board_cannot_open_gpio_or_telemetry(self):
        self.smbios.return_value['board'] = {'product': 'Another board'}
        with patch.object(gpio_signed, 'open_transport') as transport, \
                patch.object(gpio_signed, 'read_physical') as physical:
            self.assertFalse(gpio_signed.snapshot()['available'])
            self.assertFalse(rail_telemetry.snapshot(identity=IDENTITY)['available'])
            self.assertFalse(rail_telemetry.wait_link_down(root_instance=ROOT)['available'])
            with self.assertRaises(gpio_signed.GpioError):
                gpio_signed.InpOutTransport()
            transport.assert_not_called()
            physical.assert_not_called()

    def test_visible_gpu_requires_matching_card_and_pci_path(self):
        gpu = dict(instance_id=r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\GPU',
                   pci_identity=gpu_runtime.NVIDIA, parent_id=ROOT, location_paths=['other'])
        self.devices.snapshot.return_value['devices'].append(gpu)
        self.assertFalse(gpio_signed.supported(IDENTITY))
        gpu['location_paths'] = ['PCIROOT(0)#PCI(0301)#PCI(0000)']
        gpu['pci_identity'] = ('10DE', 'FFFF', '300E1A58')
        self.assertFalse(gpio_signed.supported(IDENTITY))
        gpu['pci_identity'] = gpu_runtime.NVIDIA
        self.assertTrue(gpio_signed.supported(IDENTITY))

    def test_missing_backend_skips_diagnostic_and_journal_gpio(self):
        with patch.object(device_identity, 'get_identity', return_value=IDENTITY), \
                patch.object(gpio_signed, 'supported', return_value=True), \
                patch.object(gpio_signed, 'backend_problem', return_value='缺少驱动。'), \
                patch.object(gpu_power, 'functions_snapshot', return_value={}), \
                patch.object(gpu_power.display_paths, 'snapshot', return_value={}), \
                patch.object(gpu_power, 'security_snapshot', return_value={}), \
                patch.object(gpu_power.gpu_power_state, 'snapshot', return_value={}), \
                patch.object(gpio_signed, 'snapshot') as pins, \
                patch.object(gpu_domain, 'snapshot') as journal, \
                patch.object(gpu_power, '_rail_telemetry') as rail:
            report = gpu_power.snapshot()
            self.assertFalse(report['can_cut'])
            self.assertFalse(report['can_cut_gpio_only'])
            self.assertEqual(report['rail_telemetry']['skipped'], 'gpio_backend_unavailable')
            self.assertFalse(gpu_power.preflight({'root_identity': IDENTITY, 'cut_supported': False})['ok'])
            for fn in (pins, journal, rail):
                fn.assert_not_called()

    def test_unknown_identity_skips_diagnostic_and_journal_gpio(self):
        unknown = {'target_root_identity': 'UNKNOWN'}
        with patch.object(device_identity, 'get_identity', return_value=unknown), \
                patch.object(gpu_power.display_paths, 'snapshot', return_value={}), \
                patch.object(gpu_power, 'security_snapshot', return_value={}), \
                patch.object(gpu_power.gpu_power_state, 'snapshot', return_value={}), \
                patch.object(gpio_signed, 'snapshot') as pins, \
                patch.object(gpu_domain, 'snapshot') as journal, \
                patch.object(gpu_power, '_rail_telemetry') as rail:
            report = gpu_power.snapshot()
            self.assertFalse(report['can_cut'])
            self.assertFalse(report['can_restore'])
            self.assertFalse(gpu_power.preflight({'root_identity': unknown})['ok'])
            for fn in (pins, journal, rail):
                fn.assert_not_called()

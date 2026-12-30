"""In-memory and temp-dir unit tests for cross-model Stage 1 P0 GPU capabilities.

No real PnP disable/enable, GPIO writes, service mutations, or host file writes.
"""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import json

import display_paths
import gpu_capabilities as caps
import gpu_cleanup as cleanup
import gpu_profiles as profiles
import gpu_runtime as runtime
import gpu_switch as switch


def _smbios_struct(rec_type, min_len, fields_bytes, strings=()):
    fmt = bytearray(min_len)
    fmt[0] = rec_type
    fmt[1] = min_len
    for off, val in fields_bytes.items():
        fmt[off] = val
    tail = b''.join(s.encode('utf-8') + b'\x00' for s in strings)
    if strings:
        return bytes(fmt) + tail + b'\x00'
    return bytes(fmt) + b'\x00\x00'


def _raw_smbios(structs):
    body = b''.join(structs) + _smbios_struct(127, 4, {})
    header = bytes([0, 3, 2, 0]) + len(body).to_bytes(4, 'little')
    return header + body


def _make_pnp(instance_id, *, healthy=True, disabled=False, problem=0, disableable=True,
              parent_id=r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\3&10000000&2&19',
              location_paths=('PCIROOT(0)#PCI(0301)#PCI(0000)',), name='GPU'):
    return {
        'instance_id': instance_id,
        'pci_identity': runtime.pci_identity(instance_id),
        'status_known': True,
        'status': 25174026 if healthy else 0,
        'raw_problem_code': 22 if disabled else problem,
        'problem_code': 22 if disabled else problem,
        'has_problem': bool(disabled or problem),
        'started': bool(healthy and not disabled and not problem),
        'disableable': bool(disableable),
        'needs_restart': False,
        'name': name,
        'location_paths': list(location_paths),
        'parent_id': parent_id,
    }


def _make_dx(ven, dev, subsys, rev='A1', *, luid=(100, 0), is_hw=True, is_igpu=False, desc='Adapter'):
    return {
        'luid': luid,
        'vendor_id': ven,
        'device_id': dev,
        'subsys_id': subsys,
        'revision': rev,
        'is_hardware': is_hw,
        'is_integrated': is_igpu,
        'is_detachable': False,
        'driver_version': '32.0.100.1',
        'description': desc,
    }


def _make_display(igpu_inst, *, external_on_dgpu=False, internal_on_dgpu=False,
                  dgpu_inst=r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\00000000',
                  igpu_luid=(84879, 0), dgpu_luid=(99999, 0), internal_active=True):
    paths = []
    if internal_active:
        inst = dgpu_inst if internal_on_dgpu else igpu_inst
        luid = dgpu_luid if internal_on_dgpu else igpu_luid
        dev_path = f'\\\\?\\{inst.replace("\\", "#")}#{{5b45201d}}'
        paths.append({
            'source': r'\\.\DISPLAY1', 'name': 'Panel', 'active': True, 'available': True,
            'source_size': (2560, 1600), 'refresh_rate': (240, 1),
            'internal': True, 'adapter_luid': list(luid),
            'adapter_device_path': dev_path, 'source_adapter_device_path': dev_path,
            'target_info_known': True,
        })
    else:
        inst = igpu_inst
        dev_path = f'\\\\?\\{inst.replace("\\", "#")}#{{5b45201d}}'
        paths.append({
            'source': r'\\.\DISPLAY1', 'name': 'Panel', 'active': False, 'available': True,
            'internal': True, 'adapter_luid': list(igpu_luid),
            'adapter_device_path': dev_path, 'source_adapter_device_path': dev_path,
            'target_info_known': True,
        })
    if external_on_dgpu:
        dev_path = f'\\\\?\\{dgpu_inst.replace("\\", "#")}#{{5b45201d}}'
        paths.append({
            'source': r'\\.\DISPLAY2', 'name': 'HDMI-OLED', 'active': True, 'available': True,
            'internal': False, 'adapter_luid': list(dgpu_luid),
            'adapter_device_path': dev_path, 'source_adapter_device_path': dev_path,
            'target_info_known': True,
        })
    elif not internal_active:
        dev_path = f'\\\\?\\{igpu_inst.replace("\\", "#")}#{{5b45201d}}'
        paths.append({
            'source': r'\\.\DISPLAY2', 'name': 'USB-C Monitor', 'active': True, 'available': True,
            'internal': False, 'adapter_luid': list(igpu_luid),
            'adapter_device_path': dev_path, 'source_adapter_device_path': dev_path,
            'target_info_known': True,
        })
    return {'active_paths_known': True, 'paths': paths}


class SmbiosAndProfileTests(TestCase):
    def test_smbios_zero_string_structure_and_fields(self):
        # Include a Type 126 empty structure with 0 strings before Type 0/1/2
        raw = _raw_smbios([
            _smbios_struct(126, 4, {}, ()),
            _smbios_struct(0, 20, {4: 1, 5: 2, 8: 3}, ('Razer', '2.02', '03/02/2026')),
            _smbios_struct(1, 27, {4: 1, 5: 2, 6: 3, 25: 4, 26: 5},
                           ('Razer', 'Blade 16 - RZ09-0528', '11.04', 'RZ09-05289EN4', '1A58300E')),
            _smbios_struct(2, 8, {4: 1, 5: 2, 6: 3}, ('Razer', 'SO6110', '4')),
        ])
        parsed = profiles.parse_smbios_raw(raw)
        self.assertEqual(parsed['bios']['version'], '2.02')
        self.assertEqual(parsed['system']['sku'], 'RZ09-05289EN4')
        self.assertEqual(parsed['board']['product'], 'SO6110')

        so6110_dgpu = {'vendor_id': '10DE', 'device_id': '2C58', 'subsys_id': '300E1A58',
                       'location_paths': ['PCIROOT(0)#PCI(0301)#PCI(0000)']}
        amd_igpu = {'vendor_id': '1002'}
        matched = profiles.match_profile(parsed, so6110_dgpu, amd_igpu)
        self.assertIsNotNone(matched)
        self.assertEqual(matched['profile_id'], 'razer_blade16_2025_so6110')

        # Same Blade 16 2025 SKU with RTX 5080 (2C19) must NOT match SO6110 cut profile
        rtx5080 = {'vendor_id': '10DE', 'device_id': '2C19', 'subsys_id': '300E1A58',
                   'location_paths': ['PCIROOT(0)#PCI(0301)#PCI(0000)']}
        self.assertIsNone(profiles.match_profile(parsed, rtx5080, amd_igpu))

        # BIOS out of 2.00..2.99 range must invalidate profile match
        newer_bios = dict(parsed, bios={'vendor': 'Razer', 'version': '3.01'})
        self.assertIsNone(profiles.match_profile(newer_bios, so6110_dgpu, amd_igpu))

    def test_blade16_2024_so6100_and_2026_so6120_profiles(self):
        intel_igpu = {'vendor_id': '8086'}
        cases = [
            (
                {
                    'bios': {'vendor': 'Razer', 'version': '1.08'},
                    'system': {'manufacturer': 'Razer', 'product': 'Blade 16 - RZ09-0510', 'sku': 'RZ09-0510TEJ3'},
                    'board': {'manufacturer': 'Razer', 'product': 'SO6100'},
                },
                {'vendor_id': '10DE', 'device_id': '2757', 'subsys_id': '20111A58',
                 'location_paths': ['PCIROOT(0)#PCI(0100)#PCI(0000)']},
                'razer_blade16_2024_so6100',
                '\\_SB.PC00.PEG1',
                'P1PE',
            ),
            (
                {
                    'bios': {'vendor': 'Razer', 'version': '4.01'},
                    'system': {'manufacturer': 'Razer', 'product': 'Blade 16 - RZ09-0581', 'sku': 'RZ09-0581UEJ4'},
                    'board': {'manufacturer': 'Razer', 'product': 'SO6120'},
                },
                {'vendor_id': '10DE', 'device_id': '2C58', 'subsys_id': '30101A58',
                 'location_paths': ['PCIROOT(0)#PCI(0602)#PCI(0000)']},
                'razer_blade16_2026_so6120',
                '\\_SB.PC00.RP11',
                'TPWG',
            ),
        ]
        base_facts = {
            'admin': True, 'dgpu_state': 'enabled', 'target_known': True, 'igpu_ready': True,
            'outputs_on_igpu': True, 'activity_known': True, 'activity_deferred': False,
            'pnp_ready': True, 'cut_ready': True, 'recovery_pending': False,
        }
        for smbios, dgpu, expected_id, rp_path, pwr_field in cases:
            with self.subTest(profile=expected_id):
                matched = profiles.match_profile(smbios, dgpu, intel_igpu)
                self.assertIsNotNone(matched)
                self.assertEqual(matched['profile_id'], expected_id)
                summary = profiles.summarize_profile(matched)
                self.assertFalse(summary['pnp_verified'])
                self.assertFalse(summary['cut_verified'])
                self.assertIsNone(summary['power_backend'])
                self.assertEqual(summary['cut_probe_status'], 'acpi_mapped_pending_live_probe')
                self.assertEqual(summary['acpi_probe']['root_port_path'], rp_path)
                self.assertEqual(summary['acpi_probe']['fields']['power_enable'], pwr_field)
                act, reason = caps.choose_action(base_facts, matched)
                self.assertEqual(act, 'release')
                self.assertIn('释放', reason)
                # AMD iGPU mismatch must not match Intel Blade profiles
                self.assertIsNone(profiles.match_profile(smbios, dgpu, {'vendor_id': '1002'}))


class CapabilityMappingAndDecisionTests(TestCase):
    def test_dxcore_mapping_software_excluded_multi_dgpu_and_disabled_state(self):
        intel_inst = r'PCI\VEN_8086&DEV_A7A0&SUBSYS_20101A58&REV_04\3&10000000&0&10'
        dgpu_inst = r'PCI\VEN_10DE&DEV_2717&SUBSYS_20101A58&REV_A1\4&2000&0&0008'
        pnp = [
            _make_pnp(intel_inst, location_paths=('PCIROOT(0)#PCI(0200)',), name='Intel UHD'),
            _make_pnp(dgpu_inst, location_paths=('PCIROOT(0)#PCI(0100)#PCI(0000)',), name='RTX 4090'),
        ]
        dx = [
            _make_dx('1414', '008C', '00000000', '00', luid=(1, 0), is_hw=False, is_igpu=False, desc='MS Basic'),
            _make_dx('8086', 'A7A0', '20101A58', '04', luid=(2, 0), is_hw=True, is_igpu=True, desc='Intel UHD'),
            _make_dx('10DE', '2717', '20101A58', 'A1', luid=(3, 0), is_hw=True, is_igpu=False, desc='RTX 4090'),
        ]
        mapped = caps.map_adapters_to_pnp(dx, pnp)
        self.assertTrue(mapped['igpu_ready'])
        self.assertTrue(mapped['target_known'])
        self.assertEqual(mapped['dgpu_state'], 'enabled')
        self.assertEqual(mapped['adapter_luid'], (3, 0))
        self.assertEqual(mapped['target']['instance_id'], dgpu_inst)

        # Two dGPUs -> refuse
        dx_two = dx + [_make_dx('10DE', '28E0', '000010DE', 'A1', luid=(4, 0), is_hw=True, is_igpu=False)]
        mapped_two = caps.map_adapters_to_pnp(dx_two, pnp)
        self.assertFalse(mapped_two['target_known'])
        self.assertEqual(mapped_two['dgpu_count'], 2)

        # Code 22 disabled (DXCore hides disabled adapter, PnP retains it)
        pnp_disabled = [pnp[0], _make_pnp(dgpu_inst, healthy=False, disabled=True)]
        mapped_dis = caps.map_adapters_to_pnp(dx[:2], pnp_disabled)
        self.assertTrue(mapped_dis['target_known'])
        self.assertEqual(mapped_dis['dgpu_state'], 'disabled')
        self.assertIsNone(mapped_dis['adapter_luid'])

    def test_display_outputs_matrix(self):
        igpu = r'PCI\VEN_8086&DEV_A7A0&SUBSYS_20101A58&REV_04\3&10000000&0&10'
        dgpu = r'PCI\VEN_10DE&DEV_2717&SUBSYS_20101A58&REV_A1\4&2000&0&0008'

        ok_internal = display_paths.evaluate_outputs(_make_display(igpu), igpu, dgpu)
        self.assertTrue(ok_internal['outputs_on_igpu'])

        ok_lid_closed_usbc = display_paths.evaluate_outputs(
            _make_display(igpu, internal_active=False), igpu, dgpu)
        self.assertTrue(ok_lid_closed_usbc['outputs_on_igpu'])

        bad_hdmi = display_paths.evaluate_outputs(
            _make_display(igpu, external_on_dgpu=True, dgpu_inst=dgpu), igpu, dgpu)
        self.assertFalse(bad_hdmi['outputs_on_igpu'])
        self.assertIn('外接显示器', bad_hdmi['display_reason'])

        bad_mux = display_paths.evaluate_outputs(
            _make_display(igpu, internal_on_dgpu=True, dgpu_inst=dgpu), igpu, dgpu)
        self.assertFalse(bad_mux['outputs_on_igpu'])
        self.assertIn('独显直连', bad_mux['display_reason'])

    def test_choose_action_tiers(self):
        base = {
            'admin': True, 'dgpu_state': 'enabled', 'target_known': True, 'igpu_ready': True,
            'outputs_on_igpu': True, 'activity_known': True, 'activity_deferred': False,
            'pnp_ready': True, 'cut_ready': True, 'recovery_pending': False,
        }
        rel_only_prof = {'profile_id': 'legacy', 'capabilities': {'pnp_verified': False, 'cut_verified': False}}
        pnp_prof = {'profile_id': 'b16_intel', 'capabilities': {'pnp_verified': True, 'cut_verified': False}}
        cut_prof = {'profile_id': 'so6110', 'capabilities': {'pnp_verified': True, 'cut_verified': True, 'power_backend': 'so6110_gpio'}}

        act_none, reason_none = caps.choose_action(base, None)
        self.assertEqual(act_none, 'release')
        self.assertTrue('释放' in reason_none or '功耗' in reason_none)
        self.assertEqual(caps.choose_action(base, rel_only_prof)[0], 'release')
        self.assertEqual(caps.choose_action(dict(base, admin=False), None)[0], 'release')
        self.assertEqual(caps.choose_action(dict(base, pnp_ready=False), pnp_prof)[0], 'release')
        self.assertEqual(caps.choose_action(dict(base, admin=False), cut_prof)[0], 'release')
        self.assertEqual(caps.choose_action(base, pnp_prof)[0], 'disable')
        self.assertEqual(caps.choose_action(dict(base, cut_ready=False), cut_prof)[0], 'disable')
        self.assertEqual(caps.choose_action(base, cut_prof)[0], 'cut')
        self.assertEqual(caps.choose_action(dict(base, recovery_pending=True), cut_prof)[0], 'blocked')

        deferred = dict(base, activity_known=False, activity_deferred=True)
        self.assertEqual(caps.choose_action(deferred, pnp_prof, allow_deferred_activity=True)[0], 'disable')
        self.assertEqual(caps.choose_action(deferred, None, allow_deferred_activity=True)[0], 'release')
        self.assertEqual(caps.choose_action(deferred, pnp_prof, allow_deferred_activity=False)[0], 'blocked')


class AdapterExecutionAndIsolationTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(switch.gpu_modes, 'operation_lock', nullcontext))

    def _intel_blade_controller(self, tmp_dir, *, profile_caps, cut_preflight=None):
        igpu_inst = r'PCI\VEN_8086&DEV_A7A0&SUBSYS_20101A58&REV_04\3&10000000&0&10'
        dgpu_inst = r'PCI\VEN_10DE&DEV_2717&SUBSYS_20101A58&REV_A1\4&2000&0&0008'
        state = {'disabled': False, 'calls': []}

        class FakeDevices:
            def snapshot(self_dev):
                return {
                    'devices': [
                        _make_pnp(igpu_inst, location_paths=('PCIROOT(0)#PCI(0200)',), name='Intel UHD'),
                        _make_pnp(dgpu_inst, healthy=not state['disabled'], disabled=state['disabled'],
                                  location_paths=('PCIROOT(0)#PCI(0100)#PCI(0000)',), name='RTX 4090'),
                    ],
                    'root_identity': {'target_root_identity': 'UNKNOWN', 'target_root': []},
                }

            def is_admin(self_dev):
                return True

            def set_enabled(self_dev, instance, enabled):
                state['calls'].append(('set_enabled', instance, enabled))
                state['disabled'] = not enabled
                return 0

        dx_provider = lambda: (
            [_make_dx('8086', 'A7A0', '20101A58', '04', luid=(2, 0), is_igpu=True, desc='Intel UHD')]
            + ([] if state['disabled'] else [
                _make_dx('10DE', '2717', '20101A58', 'A1', luid=(3, 0), is_igpu=False, desc='RTX 4090')
            ])
        )
        smbios = {
            'bios': {'vendor': 'Razer', 'version': '1.05'},
            'system': {'manufacturer': 'Razer', 'product': 'Blade 16 - RZ09-0483', 'sku': 'RZ09-0483UEJ4'},
            'board': {'manufacturer': 'Razer', 'product': 'RZ09-0483'},
        }
        prof_list = None
        if profile_caps is not None:
            prof_list = [{
                'profile_id': 'razer_blade16_2023_test',
                'display_name': 'Blade 16 2023',
                'match': {'manufacturer': ['Razer'], 'product_prefix': ['Blade 16'], 'igpu_vendor': '8086'},
                'capabilities': profile_caps,
                'services': {'approved_stop': ['NVDisplay.ContainerLocalSystem']},
            }]
        ctrl = runtime.Controller(
            devices=FakeDevices(),
            dxcore_provider=dx_provider,
            display_provider=lambda: _make_display(igpu_inst, dgpu_inst=dgpu_inst, igpu_luid=(2, 0), dgpu_luid=(3, 0)),
            activity_provider=lambda adapter_luid=None: {'known': True, 'processes': []},
            smbios_provider=lambda: smbios,
            profiles=prof_list,
            backup_dir=Path(tmp_dir) / 'backups',
            sleep=lambda _: None,
            firmware_gate=lambda: (_ for _ in ()).throw(AssertionError('firmware_gate must not run')),
            cut_preflight=cut_preflight,
        )
        return ctrl, state, igpu_inst, dgpu_inst

    def test_release_only_profile_never_runs_driver_or_gpio(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, _, _ = self._intel_blade_controller(
                tmp, profile_caps={'pnp_verified': False, 'cut_verified': False})
            native = Mock(service_pids={}, service_by_name={}, session=1, include_system=False,
                          rights={10: {'can_terminate': True}})
            native.open.return_value = (10, r'C:\Apps\app.exe')
            native.kind_of.return_value = ('app', None)
            native.request_close_many.return_value = ({10: 1}, {})
            native.is_exited.return_value = True

            # Mock an occupying user app and an unselected app
            procs = [
                {'pid': 10, 'name': 'app.exe', 'luid': '0x00000000_0x00000003', 'dedicated_bytes': 1024},
                {'pid': 20, 'name': 'keep.exe', 'luid': '0x00000000_0x00000003', 'dedicated_bytes': 1024},
            ]
            ctrl.activity_provider = lambda adapter_luid=None: {'known': True, 'processes': list(procs)}
            native.open.side_effect = lambda pid: (pid, rf'C:\Apps\{pid}.exe')
            native.rights[20] = {'can_terminate': True}

            table = {
                10: {'pid': 10, 'ppid': 1, 'exe': r'C:\Apps\app.exe', 'created': 10, 'session': 1, 'role': '', 'protected': False},
                20: {'pid': 20, 'ppid': 1, 'exe': r'C:\Apps\keep.exe', 'created': 20, 'session': 1, 'role': '', 'protected': False},
            }
            services = Mock()
            power = Mock()
            with patch.object(cleanup, 'inspect_process', lambda pid, *a: table.get(pid)), \
                    patch.object(switch, 'gpu_power', power):
                plan = switch.OffPlan(
                    ctrl, services_backend=services, power_backend=power,
                    cleanup_factory=lambda *a, **kw: cleanup.Plan(
                        ctrl, native, include_system=kw.get('include_system', False),
                        record=kw['record'], self_tree=lambda: (set(), {999})),
                )
                self.assertEqual(plan.action, 'release')
                services.discover_for_gpu_off.assert_not_called()
                power.preflight.assert_not_called()

                # Uncheck pid 20 (app:20): release only closes app:10 cleanly without aborting
                procs[:] = [procs[1]]
                res = plan.execute(True, {'close_ids': ['app:10'], 'force_ids': [], 'restart_ids': []})
            self.assertTrue(res['success'])
            self.assertEqual(res['action'], 'release')
            self.assertFalse(res['driver_off_verified'])
            self.assertEqual(state['calls'], [])
            services.execute_for_gpu_off.assert_not_called()
            power.cut.assert_not_called()
            self.assertIsNone(ctrl._op_store().read())

    def test_unregistered_laptop_defaults_to_release_only_never_disables_or_cuts(self):
        with TemporaryDirectory() as tmp:
            # 1. Unregistered NVIDIA dual-GPU laptop (e.g., Lenovo Legion)
            ctrl, state, _, _ = self._intel_blade_controller(tmp, profile_caps=None)
            ctrl.smbios_provider = lambda: {
                'bios': {'vendor': 'LENOVO', 'version': '1.0'},
                'system': {'manufacturer': 'LENOVO', 'product': 'Legion Pro 7', 'sku': '83DE'},
                'board': {'manufacturer': 'LENOVO', 'product': 'LNVNB161216'},
            }
            services = Mock()
            power = Mock(side_effect=AssertionError('gpu_power must never run on unregistered laptop'))
            with patch.object(switch, 'gpu_power', power):
                plan = switch.OffPlan(ctrl, services_backend=services, power_backend=power, op_id='UNIV1')
                self.assertEqual(plan.action, 'release')
                self.assertIsNone(plan.profile)
                services.discover_for_gpu_off.assert_not_called()
                power.preflight.assert_not_called()
                res = plan.execute(True, {'close_ids': [], 'force_ids': [], 'restart_ids': []})
            self.assertTrue(res['success'])
            self.assertEqual(res['action'], 'release')
            self.assertFalse(res['driver_off_verified'])
            self.assertEqual(state['calls'], [])
            services.execute_for_gpu_off.assert_not_called()
            power.cut.assert_not_called()
            self.assertIsNone(ctrl._op_store().read())

            # 2. Unregistered AMD dGPU dual-GPU laptop (e.g., Dell)
            igpu_inst = r'PCI\VEN_8086&DEV_A7A0&SUBSYS_12341028&REV_04\3&10000000&0&10'
            dgpu_inst = r'PCI\VEN_1002&DEV_7480&SUBSYS_12341028&REV_C0\4&2000&0&0008'

            class FakeAmdDevices:
                def snapshot(self_dev):
                    return {
                        'devices': [
                            _make_pnp(igpu_inst, location_paths=('PCIROOT(0)#PCI(0200)',), name='Intel iGPU'),
                            _make_pnp(dgpu_inst, healthy=True, disabled=False,
                                      location_paths=('PCIROOT(0)#PCI(0100)#PCI(0000)',), name='Radeon RX'),
                        ],
                        'root_identity': {'target_root_identity': 'UNKNOWN', 'target_root': []},
                    }

                def is_admin(self_dev):
                    return True

                def set_enabled(self_dev, instance, enabled):
                    raise AssertionError('CM_Disable_DevNode must not run on unregistered laptop')

            amd_ctrl = runtime.Controller(
                devices=FakeAmdDevices(),
                dxcore_provider=lambda: [
                    _make_dx('8086', 'A7A0', '12341028', '04', luid=(2, 0), is_igpu=True),
                    _make_dx('1002', '7480', '12341028', 'C0', luid=(3, 0), is_igpu=False),
                ],
                display_provider=lambda: _make_display(igpu_inst, dgpu_inst=dgpu_inst, igpu_luid=(2, 0), dgpu_luid=(3, 0)),
                activity_provider=lambda adapter_luid=None: {'known': True, 'processes': []},
                smbios_provider=lambda: {'bios': {}, 'system': {'manufacturer': 'Dell', 'product': 'X'}, 'board': {}},
                backup_dir=Path(tmp) / 'backups_amd',
                sleep=lambda _: None,
            )
            services_amd = Mock()
            with patch.object(switch, 'gpu_power', power):
                plan_amd = switch.OffPlan(amd_ctrl, services_backend=services_amd, power_backend=power, op_id='AMD1')
                self.assertEqual(plan_amd.action, 'release')
                self.assertIsNone(plan_amd.profile)
                self.assertEqual(plan_amd.service_items, [])
                services_amd.discover_for_gpu_off.assert_not_called()
                power.preflight.assert_not_called()
                res_amd = plan_amd.execute(True, {'close_ids': [], 'force_ids': [], 'restart_ids': []})
            self.assertTrue(res_amd['success'])
            self.assertEqual(res_amd['action'], 'release')
            self.assertFalse(res_amd['driver_off_verified'])
            services_amd.execute_for_gpu_off.assert_not_called()
            self.assertIsNone(amd_ctrl._op_store().read())

    def test_pnp_disable_and_restore_isolated_from_gpio_and_explorer(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, _, dgpu_inst = self._intel_blade_controller(
                tmp, profile_caps={'pnp_verified': True, 'cut_verified': False})
            ctrl.shell_probe = Mock(side_effect=AssertionError('standard PnP must stay isolated'))
            services = Mock()
            services.discover_for_gpu_off.return_value = {'items': [
                {'id': 'svc:nv', 'kind': 'service', 'name': 'NVDisplay.ContainerLocalSystem',
                 'service_name': 'NVDisplay.ContainerLocalSystem', 'pid': 500, 'action': 'stop_service'},
                {'id': 'svc:other', 'kind': 'service', 'name': 'NvContainerLocalSystem',
                 'service_name': 'NvContainerLocalSystem', 'pid': 501, 'action': 'stop_service'},
            ]}
            services.execute_for_gpu_off.return_value = {'stopped_services': ['NVDisplay.ContainerLocalSystem']}
            services.restore_op.return_value = {'success': True, 'results': [], 'summary': 'ok'}
            power = Mock(side_effect=AssertionError('gpu_power must never run'))

            with patch.object(switch, 'gpu_power', power):
                plan = switch.OffPlan(ctrl, services_backend=services, power_backend=power, op_id='OP123')
                self.assertEqual(plan.action, 'disable')
                # Filtered to Profile's approved_stop only (only NVDisplay, not NvContainer)
                self.assertEqual([s['service_name'] for s in plan.service_items], ['NVDisplay.ContainerLocalSystem'])
                res = plan.execute(True, {'close_ids': [], 'force_ids': [], 'restart_ids': []})

            self.assertTrue(res['success'])
            self.assertEqual(res['action'], 'disable')
            self.assertTrue(res['driver_off_verified'])
            self.assertEqual(state['calls'], [('set_enabled', dgpu_inst, False)])
            power.preflight.assert_not_called()
            power.cut.assert_not_called()

            op_data = ctrl._op_store().read()
            self.assertIsNotNone(op_data)
            self.assertEqual(op_data['action'], 'disable')
            self.assertEqual(op_data['status'], 'completed')
            self.assertIsNone(op_data['power_backend'])
            self.assertEqual(op_data['target_instance_id'], dgpu_inst)

            # Verify restore runs CM_Enable_DevNode + service restore and NEVER touches gpu_power
            with patch.object(switch, 'gpu_power', power):
                r_res = switch.restore(ctrl, service_backend=services)
            self.assertTrue(r_res['success'])
            self.assertEqual(r_res['action'], 'disable')
            self.assertEqual(state['calls'], [
                ('set_enabled', dgpu_inst, False),
                ('set_enabled', dgpu_inst, True),
            ])
            services.restore_op.assert_called_once_with('OP123')
            power.restore.assert_not_called()
            self.assertIsNone(ctrl._op_store().read())

    def test_external_reenable_before_restore_skips_redundant_enable(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, _, dgpu_inst = self._intel_blade_controller(
                tmp, profile_caps={'pnp_verified': True, 'cut_verified': False})
            ctrl._op_store().write({
                'op_id': 'OP999', 'action': 'disable', 'target_instance_id': dgpu_inst,
                'pending_restore': True, 'status': 'completed',
            })
            services = Mock()
            services.restore_op.return_value = {'success': True, 'results': [], 'summary': 'ok'}
            power = Mock()
            with patch.object(switch, 'gpu_power', power):
                r_res = switch.restore(ctrl, service_backend=services)
            self.assertTrue(r_res['success'])
            self.assertEqual(state['calls'], [])
            services.restore_op.assert_called_once_with('OP999')
            power.restore.assert_not_called()
            self.assertIsNone(ctrl._op_store().read())

    def test_blocked_when_external_dgpu_output_active(self):
        with TemporaryDirectory() as tmp:
            igpu_inst = r'PCI\VEN_8086&DEV_A7A0&SUBSYS_20101A58&REV_04\3&10000000&0&10'
            dgpu_inst = r'PCI\VEN_10DE&DEV_2717&SUBSYS_20101A58&REV_A1\4&2000&0&0008'
            ctrl, _, _, _ = self._intel_blade_controller(
                tmp, profile_caps={'pnp_verified': True, 'cut_verified': False})
            ctrl.display_provider = lambda: _make_display(
                igpu_inst, external_on_dgpu=True, dgpu_inst=dgpu_inst, igpu_luid=(2, 0), dgpu_luid=(3, 0))
            snap = ctrl.snapshot(include_activity=True)
            self.assertEqual(snap['action'], 'blocked')
            self.assertIn('外接显示器', snap['action_reason'])
            with self.assertRaises(RuntimeError):
                switch.OffPlan(ctrl)

    def test_cut_verified_downgrades_to_disable_when_cut_preflight_fails(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, _, dgpu_inst = self._intel_blade_controller(
                tmp,
                profile_caps={'pnp_verified': True, 'cut_verified': True, 'power_backend': 'so6110_gpio'},
                cut_preflight=lambda rec: {'ok': False, 'blockers': ['无 inpoutx64']},
            )
            # Even if cut_verified is True, cut_preflight returns ok=False (also root identity fails on Intel board)
            snap = ctrl.snapshot(include_activity=True)
            self.assertEqual(snap['action'], 'disable')
            self.assertEqual(snap['target_instance_id'], dgpu_inst)

    def test_webview_get_gpu_status_and_gpio_guard_non_cut(self):
        import webview_app as web
        ctrl = object.__new__(web._AppController)
        ctrl._lock, ctrl._display_lock, ctrl._ui_proc_lock = (
            __import__('threading').RLock(),
            __import__('threading').RLock(),
            __import__('threading').Lock(),
        )
        ctrl._gpu_job_done, ctrl._changed = __import__('threading').Event(), __import__('threading').Event()
        ctrl._gpu_plans = {}
        ctrl._gpu_open_pending = ctrl._gpu_switching = ctrl.closing = False
        ctrl._display_pending = ctrl._resume_timer = ctrl.poller = ctrl.eco = None
        ctrl._pause_gpu_sensor = Mock()
        ctrl._cancel_resume_timer = Mock()
        ctrl._log_error = Mock()

        gr = Mock()
        gr.snapshot.return_value = {
            'target_state': 'disabled', 'nvidia_state': 'disabled',
            'cut_supported': False, 'action': 'blocked',
            'action_reason': '独显驱动已停用', 'can_restore': True,
            'restore_action': 'disable', 'profile_id': 'b16_2023',
            'target_name': 'NVIDIA RTX 4090', 'active_op': {'action': 'disable'},
        }
        gp = Mock(side_effect=AssertionError('gpu_power must not be read on disable-only laptop'))
        ctrl.backends = {'gpu_runtime': gr, 'gpu_power': gp}
        status = ctrl.get_gpu_status(False)
        self.assertEqual(status['phase'], 'off_disabled')
        self.assertFalse(status['cut_supported'])
        self.assertTrue(status['can_restore'])
        self.assertEqual(status['dgpu_name'], 'NVIDIA RTX 4090')
        gpio_res = ctrl.gpu_cut_gpio_only()
        self.assertFalse(gpio_res['ok'])
        self.assertIn('不支持', gpio_res['error'])
        ctrl._log_error.assert_called_once()
        gr.snapshot.return_value.update(
            active_op={'action': 'cut'}, cut_driver_reason='未安装 InpOutx64 驱动。',
            cut_restore_blocked=True, can_restore=False, restore_action='cut')
        status = ctrl.get_gpu_status(False)
        self.assertEqual(status['phase'], 'recovery_blocked')
        self.assertFalse(status['can_restore'])
        self.assertFalse(status['runtime_allowed'])
        self.assertIn('InpOutx64', ctrl.gpu_cut_gpio_only()['error'])
        gp.read_gpio_state.assert_not_called()
        gp.cut_gpio_only.assert_not_called()

    def _so6110_controller(self, tmp_dir):
        igpu_inst = r'PCI\VEN_1002&DEV_150E&SUBSYS_300E1A58&REV_C1\4&10000000&0&0041'
        dgpu_inst = r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\0000000000000001'
        root_inst = r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\3&10000000&2&19'
        state = {'mode': 'enabled', 'calls': [], 'op_during_disable': None, 'transient_missing': 0}

        class FakeDevices:
            def snapshot(self_dev):
                if state['transient_missing'] > 0:
                    state['transient_missing'] -= 1
                    devs = [_make_pnp(igpu_inst, location_paths=('PCIROOT(0)#PCI(0801)#PCI(0000)',), name='AMD 890M')]
                elif state['mode'] == 'missing':
                    devs = [_make_pnp(igpu_inst, location_paths=('PCIROOT(0)#PCI(0801)#PCI(0000)',), name='AMD 890M')]
                else:
                    devs = [
                        _make_pnp(igpu_inst, location_paths=('PCIROOT(0)#PCI(0801)#PCI(0000)',), name='AMD 890M'),
                        _make_pnp(dgpu_inst, healthy=(state['mode'] == 'enabled'),
                                  disabled=(state['mode'] == 'disabled'),
                                  parent_id=root_inst,
                                  location_paths=('PCIROOT(0)#PCI(0301)#PCI(0000)',), name='RTX 5090'),
                    ]
                return {
                    'devices': devs,
                    'root_identity': {'target_root_identity': 'CONFIRMED', 'target_root': [{'InstanceId': root_inst}]},
                }

            def is_admin(self_dev):
                return True

            def set_enabled(self_dev, instance, enabled):
                state['calls'].append(('set_enabled', instance, enabled))
                state['op_during_disable'] = ctrl._op_store().read()
                state['mode'] = 'enabled' if enabled else 'disabled'
                return 0

        dx_provider = lambda: (
            [_make_dx('1002', '150E', '300E1A58', 'C1', luid=(84879, 0), is_igpu=True, desc='AMD 890M')]
            + ([_make_dx('10DE', '2C58', '300E1A58', 'A1', luid=(29692765, 0), is_igpu=False, desc='RTX 5090')]
               if state['mode'] == 'enabled' else [])
        )
        smbios = {
            'bios': {'vendor': 'Razer', 'version': '2.02'},
            'system': {'manufacturer': 'Razer', 'product': 'Blade 16 - RZ09-0528', 'sku': 'RZ09-05289EN4'},
            'board': {'manufacturer': 'Razer', 'product': 'SO6110'},
        }
        ctrl = runtime.Controller(
            devices=FakeDevices(),
            dxcore_provider=dx_provider,
            display_provider=lambda: _make_display(igpu_inst, dgpu_inst=dgpu_inst, igpu_luid=(84879, 0), dgpu_luid=(29692765, 0)),
            activity_provider=lambda adapter_luid=None: {'known': True, 'processes': []},
            smbios_provider=lambda: smbios,
            firmware_gate=lambda: {'allowed': True, 'mode': 'standard'},
            cut_preflight=lambda rec: {'ok': True, 'blockers': []},
            backup_dir=Path(tmp_dir) / 'backups',
            sleep=lambda _: None,
        )
        return ctrl, state, dgpu_inst

    def _missing_backend(self):
        tmp = self.enterContext(TemporaryDirectory())
        ctrl, state, instance = self._so6110_controller(tmp)
        ctrl._production_devices = True
        ctrl.cut_preflight = Mock(side_effect=AssertionError('must not probe GPIO'))
        self.enterContext(patch('gpio_signed.backend_problem', return_value='未安装 InpOutx64 驱动。'))
        self.enterContext(patch('gpu_power.has_pending_resume_session', return_value=False))
        self.enterContext(patch('gpu_domain.read_session', return_value={}))
        self.enterContext(patch.object(runtime, '_has_stopped_op_services', return_value=False))
        return ctrl, state, instance

    def test_unavailable_gpio_keeps_ordinary_pnp_actions(self):
        ctrl, state, _ = self._missing_backend()
        for full in [False, True]:
            snap = ctrl.snapshot(full)
            self.assertFalse(snap['cut_supported'])
            self.assertIn('InpOutx64', snap['cut_driver_reason'])
            self.assertEqual(snap['action'], 'disable', snap.get('action_reason'))
        state['mode'] = 'disabled'
        snap = ctrl.snapshot(False)
        self.assertEqual(snap['restore_action'], 'disable')
        self.assertTrue(snap['can_restore'])
        self.assertFalse(snap['cut_restore_blocked'])
        ctrl.cut_preflight.assert_not_called()
        self.assertFalse(state['calls'])

    def test_missing_driver_cannot_be_overridden_with_explicit_cut(self):
        ctrl, state, _ = self._missing_backend()
        with self.assertRaisesRegex(RuntimeError, 'InpOutx64'):
            switch.prepare_off(ctrl, action='cut')
        ctrl.cut_preflight.assert_not_called()
        self.assertFalse(state['calls'])
        self.assertIsNone(ctrl._op_store().read())

    def test_lost_driver_never_converts_a_pending_power_cut_to_pnp(self):
        ctrl, state, instance = self._missing_backend()
        journal = ctrl._op_store()
        journal.write(dict(action='cut', op_id='HOT', status='completed',
                           pending_restore=True, target_instance_id=instance))
        before = journal.read()
        power = Mock()
        for state['mode'] in ('disabled', 'missing'):
            snap = ctrl.snapshot(False)
            self.assertTrue(snap['cut_restore_blocked'])
            self.assertFalse(snap['can_restore'])
            self.assertFalse(snap['can_enable'])
            with self.assertRaisesRegex(RuntimeError, 'InpOutx64'):
                switch.restore(ctrl, power_backend=power)
            self.assertEqual(journal.read(), before)
        ctrl.cut_preflight.assert_not_called()
        power.restore.assert_not_called()
        self.assertFalse(state['calls'])

    def test_lost_driver_blocks_legacy_pending_domain_without_active_op(self):
        ctrl, state, _ = self._missing_backend()
        state['mode'] = 'disabled'
        with patch('gpu_domain.read_session', return_value={'pending': True}):
            snap = ctrl.snapshot(False)
        self.assertTrue(snap['cut_restore_blocked'])
        self.assertFalse(snap['can_restore'])

    def test_sleep_resume_skips_missing_driver_without_touching_pins(self):
        import gpu_power
        with patch.object(gpu_power, 'has_pending_resume_session', return_value=True), \
                patch('gpio_signed.backend_present', return_value=False), \
                patch('gpio_signed.snapshot') as pins, patch.object(gpu_power, 'cut') as cut:
            result = gpu_power.reassert_after_resume()
        self.assertEqual(result['reason'], 'gpio_backend_unavailable')
        pins.assert_not_called()
        cut.assert_not_called()

    def test_so6110_explorer_context_migrates_without_shell_exit(self):
        ctrl, state, instance = self._so6110_controller(self.enterContext(TemporaryDirectory()))
        before = ctrl.snapshot()
        before['system_display_processes'] = [
            {'name': 'explorer.exe', 'pid': 9960, 'identity_confirmed': True},
            {'name': 'dwm.exe', 'pid': 1234, 'identity_confirmed': True},
        ]
        shell = {'alive': True, 'pid': 9960}
        ctrl.shell_probe = Mock(return_value=shell)
        original = ctrl.snapshot
        ctrl.snapshot = lambda include_activity=True: before if include_activity else original(False)
        report = ctrl.set_enabled(False, acknowledged=True)
        self.assertTrue(report['applied'])
        self.assertTrue(report['desktop']['same_pid'])
        self.assertNotIn('shell_veto_recycle', report)
        self.assertNotIn('context_cleanup', report)
        self.assertEqual(state['calls'], [('set_enabled', instance, False)])

    def test_so6110_veto_is_final_and_restores_services_without_cut(self):
        ctrl, state, instance = self._so6110_controller(self.enterContext(TemporaryDirectory()))
        ctrl.shell_probe = Mock(return_value={'alive': True, 'pid': 9960})
        ctrl.devices.set_enabled = Mock(return_value=runtime.CR_REMOVE_VETOED)
        services, power = Mock(), Mock()
        services.discover_for_gpu_off.return_value = {'items': [
            dict(id='svc:nv', kind='service', name='NvContainerLocalSystem',
                 service_name='NvContainerLocalSystem', pid=500, action='stop_service')]}
        services.execute_for_gpu_off.return_value = {'stopped_services': ['NvContainerLocalSystem']}
        services.restore_op.return_value = {'success': True, 'results': []}
        power.preflight.return_value = {'ok': True}
        plan = switch.OffPlan(ctrl, services_backend=services, power_backend=power)
        result = plan.execute(True, plan.normal_choices())
        self.assertFalse(result['success'])
        self.assertIn('0x00000017', result['summary'])
        ctrl.devices.set_enabled.assert_called_once_with(instance, False)
        services.restore_op.assert_called_once_with(plan.op_id)
        power.cut.assert_not_called()
        self.assertIsNone(ctrl._op_store().read())

    def test_so6110_shell_loss_or_replacement_rolls_back_before_cut(self):
        for current in ({'alive': False, 'pid': 0}, {'alive': True, 'pid': 88}):
            with self.subTest(current=current), TemporaryDirectory() as tmp:
                ctrl, state, instance = self._so6110_controller(tmp)
                ctrl.shell_probe = Mock(side_effect=[{'alive': True, 'pid': 9960}] + [current] * 5)
                with self.assertRaisesRegex(runtime.GpuError, '任务栏') as error:
                    ctrl.set_enabled(False, acknowledged=True)
                self.assertTrue(error.exception.report['rollback']['restored'])
                self.assertEqual(state['calls'], [('set_enabled', instance, False),
                                                  ('set_enabled', instance, True)])

    def test_so6110_unresponsive_desktop_prevents_disable(self):
        ctrl, state, _ = self._so6110_controller(self.enterContext(TemporaryDirectory()))
        ctrl.shell_probe = Mock(return_value={'alive': False, 'pid': 0})
        with self.assertRaisesRegex(runtime.GpuError, '任务栏'):
            ctrl.set_enabled(False, acknowledged=True)
        self.assertEqual(state['calls'], [])

    def test_so6110_brief_shell_timeout_after_driver_readback_never_retries_disable(self):
        ctrl, state, instance = self._so6110_controller(self.enterContext(TemporaryDirectory()))
        responsive = {'alive': True, 'pid': 10224}
        busy = dict(responsive, alive=False, shell_responding=False, tray_responding=True)
        probes = iter([responsive, busy, responsive])
        readback = Mock(wraps=ctrl._wait_for)
        ctrl._wait_for = readback

        def probe():
            if state['mode'] == 'disabled':
                readback.assert_called_once_with(instance, False)
            return next(probes)

        ctrl.shell_probe = probe
        report = ctrl.set_enabled(False, acknowledged=True)
        self.assertTrue(report['applied'])
        self.assertTrue(report['desktop']['same_pid'])
        self.assertEqual(report['desktop']['after_samples'], 2)
        self.assertEqual(state['calls'], [('set_enabled', instance, False)])

    def test_so6110_cut_with_real_controller_and_active_op_store(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, dgpu_inst = self._so6110_controller(tmp)
            services = Mock()
            services.discover_for_gpu_off.return_value = {'items': [
                {'id': 'svc:nv', 'kind': 'service', 'name': 'NVDisplay.ContainerLocalSystem',
                 'service_name': 'NVDisplay.ContainerLocalSystem', 'pid': 500, 'action': 'stop_service'},
            ]}
            services.execute_for_gpu_off.return_value = {'stopped_services': ['NVDisplay.ContainerLocalSystem']}
            services.restore_op.return_value = {'success': True, 'results': [], 'summary': 'ok'}
            power = Mock()
            power.preflight.return_value = {'ok': True, 'blockers': []}

            def fake_cut(op_id=None):
                state['mode'] = 'missing'
                return {'op_id': op_id, 'summary': 'GPIO 已拉低。'}

            def fake_restore():
                state['transient_missing'] = 1
                state['mode'] = 'disabled'
                return {'op_id': 'CUT_OP', 'summary': '供电已恢复。'}

            power.cut.side_effect = fake_cut
            power.restore.side_effect = fake_restore

            with patch.object(switch, 'gpu_power', power), patch.object(switch.time, 'sleep'):
                plan = switch.OffPlan(ctrl, services_backend=services, power_backend=power, op_id='CUT_OP')
                self.assertEqual(plan.action, 'cut')
                res = plan.execute(True, {'close_ids': [], 'force_ids': [], 'restart_ids': []})
                self.assertTrue(res['success'], res.get('summary'))
                self.assertEqual(res['action'], 'cut')
                self.assertEqual(state['calls'], [('set_enabled', dgpu_inst, False)])
                self.assertEqual((state['op_during_disable'] or {}).get('status'), 'in_progress')
                saved = ctrl._op_store().read()
                self.assertEqual(saved['status'], 'completed')
                self.assertEqual(saved['action'], 'cut')

                r_res = switch.restore(ctrl, power_backend=power, service_backend=services)
                self.assertTrue(r_res['success'], r_res.get('summary'))
                self.assertEqual(state['calls'], [
                    ('set_enabled', dgpu_inst, False),
                    ('set_enabled', dgpu_inst, True),
                ])
                services.restore_op.assert_called_once_with('CUT_OP')
                self.assertIsNone(ctrl._op_store().read())
                self.assertEqual(r_res['checks']['driver']['samples'], 3)
                self.assertEqual(r_res['checks']['display']['samples'], 3)

    def _restoring_so6110(self):
        tmp = self.enterContext(TemporaryDirectory())
        ctrl, state, instance = self._so6110_controller(tmp)
        self.enterContext(patch.object(switch.time, 'sleep'))
        ctrl._op_store().write(dict(action='cut', op_id='HOT', status='completed',
                                    pending_restore=True, target_instance_id=instance))
        state['mode'] = 'disabled'
        power, services = Mock(), Mock()
        power.restore.return_value = {'op_id': 'HOT'}
        services.restore_op.return_value = {'success': True, 'summary': 'ok'}
        ctrl.activity_provider = Mock(side_effect=AssertionError('no PDH during restore'))
        return ctrl, state, instance, power, services

    def test_transient_absence_and_new_adapter_do_not_start_services_early(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        original_enable = ctrl.devices.set_enabled

        def slow_enable(dev, enabled):
            state['transient_missing'] = 7
            return original_enable(dev, enabled)

        ctrl.devices.set_enabled = slow_enable
        sequence = []
        values = iter([(1,), (1,), RuntimeError('arriving'), (1,), (2,), (2,), (2,)])

        def probe(dev, *, check_display):
            sequence.append('display' if check_display else 'driver')
            if check_display:
                return ('current',)
            sample = next(values)
            if isinstance(sample, Exception):
                raise sample
            return sample

        ctrl.restore_sample = probe
        services.restore_op.side_effect = lambda _: sequence.append('start') or {'success': True}
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertTrue(result['success'], result['summary'])
        self.assertEqual(sequence, ['driver'] * 7 + ['start'] + ['display'] * 3)
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])
        ctrl.activity_provider.assert_not_called()

    def test_display_timeout_keeps_retry_without_replaying_power_or_services(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        good = ctrl.display_provider

        def no_mode():
            result = good()
            result['paths'][0]['source_size'] = None
            return result

        ctrl.display_provider = no_mode
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertFalse(result['success'])
        self.assertEqual(result['failed_stage'], 'display')
        self.assertEqual(result['checks']['display']['samples'], 13)
        self.assertEqual(ctrl._op_store().read()['restore_stage'], 'display')
        snap = ctrl.snapshot(include_activity=False)
        self.assertTrue(snap['can_restore'])
        self.assertEqual(snap['action'], 'blocked')
        ctrl.display_provider = good
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertTrue(result['success'], result['summary'])
        self.assertIsNone(ctrl._op_store().read())
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])
        power.restore.assert_called_once_with()
        power.cut.assert_not_called()
        services.restore_op.assert_called_once_with('HOT')
        ctrl.activity_provider.assert_not_called()

    def test_driver_instability_leaves_owned_services_pending(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        ctrl.restore_sample = Mock(side_effect=runtime.GpuError('no adapter'))
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertFalse(result['success'])
        self.assertEqual(result['failed_stage'], 'driver')
        self.assertEqual(ctrl._op_store().read()['status'], 'recovery_needed')
        services.restore_op.assert_not_called()
        power.cut.assert_not_called()
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])

    def test_same_gpu_on_unexpected_port_does_not_confirm_restore(self):
        ctrl, state, instance, _, _ = self._restoring_so6110()
        state['mode'] = 'enabled'
        data = ctrl.devices.snapshot()
        data['devices'][1]['parent_id'] = 'different'
        ctrl.devices.snapshot = lambda: data
        for display in (False, True):
            with self.assertRaisesRegex(runtime.GpuError, 'GPP9'):
                ctrl.restore_sample(instance, check_display=display)
        self.assertFalse(state['calls'])

    def test_platform_warning_is_visible_and_does_not_change_startup_policy(self):
        ctrl, _, _, power, _ = self._restoring_so6110()
        power.restore.return_value.update(log_path='mock', record={'domain': {}})
        with patch.object(switch.gpu_services, 'restore_op',
                          return_value={'success': True, 'started': ['NvContainerLocalSystem']}), \
                patch.object(switch.gpu_services, 'platform_snapshot', return_value={'nvpcf': 1}), \
                patch.object(switch.gpu_services, 'restore_for_gpu') as repair:
            result = switch.restore(ctrl, power_backend=power)
        self.assertTrue(result['success'])
        self.assertIn('nvpcf', result['summary'].splitlines()[0])
        self.assertEqual(result['services_started'], ['NvContainerLocalSystem'])
        checks = power.record_restore_checks.call_args.args[1]
        self.assertEqual(checks['platform']['nvpcf'], 1)
        self.assertEqual(checks['services']['started'], result['services_started'])
        repair.assert_not_called()

    def test_performance_degradation_warning_is_visible(self):
        ctrl, _, instance, power, _ = self._restoring_so6110()
        record = {'domain': {}, 'root_instance': r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\ROOT',
                  'performance_baseline': {'available': True, 'observed_width': 8}}
        power.restore.return_value.update(log_path='mock', record=record)
        perf = {'available': True, 'ok': False, 'degraded': True,
                'headline': 'PCIe 链路降为 x1（本机最高 x8），请重启电脑恢复后再测功率。',
                'warnings': ['PCIe 链路宽度降级：恢复前 x8 → 恢复后 x1，请重启电脑恢复后再测功率。']}
        with patch.object(switch.gpu_services, 'restore_op', return_value={'success': True}), \
                patch.object(switch.gpu_services, 'platform_snapshot', return_value={'nvpcf': 3}), \
                patch.object(switch.gpu_performance, 'verify', return_value=perf) as verify:
            result = switch.restore(ctrl, power_backend=power)
        self.assertTrue(result['success'])
        self.assertIn('x1', result['summary'].splitlines()[0])
        self.assertEqual(result['warnings'], perf['warnings'])
        verify.assert_called_once_with(record, instance=instance)
        checks = power.record_restore_checks.call_args.args[1]
        self.assertFalse(checks['performance']['ok'])
        self.assertEqual(checks['performance']['warnings'], perf['warnings'])

    def test_enable_timeout_keeps_recovery_and_never_reissues_enable(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        original_enable = ctrl.devices.set_enabled

        def very_slow(dev, enabled):
            state['transient_missing'] = 22
            return original_enable(dev, enabled)

        ctrl.devices.set_enabled = very_slow
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertFalse(result['success'])
        self.assertEqual(ctrl._op_store().read()['restore_stage'], 'driver')
        services.restore_op.assert_not_called()
        power.cut.assert_not_called()
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertTrue(result['success'], result['summary'])
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])
        services.restore_op.assert_called_once_with('HOT')
        power.restore.assert_called_once_with()

    def test_gpio_restore_verifies_current_desktop_not_future_mux_target(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        original = ctrl.display_provider

        def hybrid():
            display = original()
            display['paths'].append(dict(display['paths'][0], active=False, source_size=None,
                                         target_info_known=False, available=False))
            return display

        ctrl.display_provider = hybrid
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertTrue(result['success'], result['summary'])
        self.assertNotIn('直连', result['summary'])
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])

    def test_mismatched_instance_never_enables_a_different_gpu(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        ctrl._op_store().write(dict(ctrl._op_store().read(), target_instance_id=instance + 'OTHER'))
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertFalse(result['success'])
        self.assertEqual(state['calls'], [])
        services.restore_op.assert_not_called()
        with self.assertRaises(runtime.GpuError):
            ctrl.set_enabled(True, expected_instance=instance + 'OTHER')
        self.assertEqual(state['calls'], [])

    def test_stale_display_luid_and_zero_size_do_not_confirm_recovery(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        state['mode'] = 'enabled'
        display = ctrl.display_provider()
        ctrl.display_provider = lambda: display
        path = display['paths'][0]
        for field, value in [('adapter_luid', (7, 7)), ('source_size', (0, 1600)), ('available', False)]:
            with self.subTest(field=field), patch.dict(path, {field: value}):
                with self.assertRaises(runtime.GpuError):
                    ctrl.restore_sample(instance, check_display=True)
        self.assertTrue(ctrl.restore_sample(instance, check_display=True))

    def test_service_failure_keeps_restore_available_for_an_enabled_device(self):
        ctrl, state, instance, power, services = self._restoring_so6110()
        services.restore_op.return_value = {'success': False, 'summary': 'SCM pending'}
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertFalse(result['success'])
        self.assertEqual(result['failed_stage'], 'services')
        self.assertTrue(ctrl.snapshot(include_activity=False)['can_restore'])
        services.restore_op.return_value = {'success': True}
        result = switch.restore(ctrl, power_backend=power, service_backend=services)
        self.assertTrue(result['success'])
        self.assertIsNone(ctrl._op_store().read())
        self.assertEqual(state['calls'], [('set_enabled', instance, True)])
        power.restore.assert_called_once_with()

    def test_stale_in_progress_active_op_blocks_and_gives_non_empty_error(self):
        with TemporaryDirectory() as tmp:
            ctrl, state, dgpu_inst = self._so6110_controller(tmp)
            ctrl._op_store().write({
                'op_id': 'CRASHED_OP', 'action': 'cut', 'target_instance_id': dgpu_inst,
                'status': 'in_progress', 'pending_restore': True,
            })
            snap = ctrl.snapshot(include_activity=True)
            self.assertEqual(snap['action'], 'blocked')
            self.assertTrue(snap['facts']['recovery_pending'])
            self.assertTrue(snap['reasons']['disable'])
            with self.assertRaises(runtime.GpuError) as ctx:
                ctrl.set_enabled(False, acknowledged=True)
            self.assertTrue(str(ctx.exception).strip())
            self.assertEqual(state['calls'], [])



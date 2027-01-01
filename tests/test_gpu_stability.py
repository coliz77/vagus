"""Display and sensor regressions using synthetic records and temporary journals."""
from contextlib import nullcontext
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch
import json
import uuid

import cooling_pad
import desktop_presence
import display_paths
import gpu_domain
import gpu_modes
import gpu_power
import gpu_runtime
import gpu_services
import gpu_switch
import system_monitor
import webview_app


class DisplayTests(TestCase):
    def test_source_mode_is_matched_within_the_same_query(self):
        path = display_paths._Path()
        modes = (display_paths._ModeInfo * 2)()
        path.source.id = modes[1].id = 3
        path.source.adapter.low = modes[1].adapter.low = 827
        modes[1].kind = 1
        modes[1].data[0], modes[1].data[1] = 2560, 1600
        for flags, index, invalid in [(0, 1, 0xffffffff), (8, 0x1ffff, 0xffff0000)]:
            path.flags, path.source.mode = flags, index
            self.assertEqual(display_paths._source_size(path, modes, 2), (2560, 1600))
            self.assertIsNone(display_paths._source_size(path, modes, 1))
            path.source.mode = invalid
            self.assertIsNone(display_paths._source_size(path, modes, 2))
        path.source.mode = 0x1ffff
        modes[1].adapter.low = 999
        self.assertIsNone(display_paths._source_size(path, modes, 2))
        modes[1].adapter.low = 827
        modes[1].kind = 2
        self.assertIsNone(display_paths._source_size(path, modes, 2))

    def test_changed_path_and_transient_failure_reset_streak(self):
        sample = Mock(side_effect=['amd', 'amd', None, 'amd', 'nv', 'nv', 'nv'])
        with patch.object(gpu_switch.time, 'sleep'):
            result = gpu_switch._wait_restore_stable(sample, 'gpu', check_display=True)
        self.assertTrue(result['stable'])
        self.assertEqual(result['samples'], 7)

    def test_checks_are_separate_from_gpio_readback_in_existing_log(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'restore.json'
            power = dict(log_path=str(path), record={'status': 'applied', 'operation': 'restore'})
            checks = {'driver': {'stable': True}, 'display': {'stable': False}}
            gpu_power.record_restore_checks(power, checks, 'display')
            log = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(log['status'], 'applied')
            self.assertEqual(log['windows_restore']['failed_stage'], 'display')
            self.assertEqual(log['windows_restore']['checks'], checks)


class DomainTests(TestCase):
    root = r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\PORT'
    gpu = r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\GPU'
    audio = r'PCI\VEN_10DE&DEV_22E9&SUBSYS_000010DE&REV_A1\AUDIO'

    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(gpu_modes, 'operation_lock', nullcontext))
        self.identity = dict(target_root_identity='CONFIRMED', target_root=[
            dict(InstanceId=self.root, LocationPaths=['PCIROOT(0)#PCI(0301)'],
                 parent_instance=r'ACPI\PNP0A08\0')])
        self.on = {self.root: True, self.audio: True, self.gpu: False}
        self.api = Mock()
        self.api._locate.side_effect = lambda instance: instance
        self.api._status.side_effect = self.status
        self.api.set_enabled.side_effect = self.enable
        self.ctrl = gpu_domain.Controller(
            devices=self.api, path=Path(folder) / 'session.json', sleep=Mock(),
            identity_provider=lambda: self.identity, firmware_gate=lambda: dict(allowed=True),
            gpio_provider=lambda: dict(available=True, gpio9=0xd5, gpio40=0xc5),
            functions_provider=lambda _: dict(known=True, functions=[
                dict(instance_id=i, **self.status(i)) for i in (self.audio, self.gpu)]))

    def enable(self, instance, enabled):
        self.on[instance] = enabled
        return 0

    def status(self, instance):
        if instance != self.root and not self.on[self.root]:
            raise gpu_runtime.GpuError('absent', configret=gpu_runtime.CR_NO_SUCH_DEVNODE)
        running = self.on[instance]
        return dict(status_known=True, problem_code=0 if running else 22,
                    started=running, has_problem=not running, disableable=True)

    def prepare(self):
        return self.ctrl.prepare(dict(identity=self.identity), op_id='cycle')

    def test_parent_reenabled_during_settle_rolls_back_before_gpio(self):
        self.ctrl.sleep.side_effect = lambda _: self.enable(self.root, True)
        with self.assertRaisesRegex(RuntimeError, 'GPP9') as caught:
            self.prepare()
        self.assertTrue(caught.exception.domain_restored)
        self.assertFalse(self.ctrl._load()['pending'])
        self.assertTrue(self.on[self.audio])
        self.assertFalse(self.on[self.gpu])

    def test_stopped_parent_can_hide_children_and_pre_disabled_audio_is_left_alone(self):
        self.on[self.audio] = False
        record = self.prepare()
        self.assertEqual(record['root_after_settle']['problem_code'], 22)
        self.ctrl.sleep.assert_called_once_with(0.2)
        self.assertFalse(self.ctrl.restore()['pending'])
        self.assertEqual(self.api.set_enabled.call_args_list,
                         [call(self.root, False), call(self.root, True)])
        self.assertFalse(self.on[self.audio])

    def test_late_audio_start_does_not_issue_second_enable(self):
        self.prepare()
        pending = [True, True]

        def starting(instance):
            if instance == self.audio and pending:
                pending.pop()
                return dict(status_known=True, problem_code=0, started=False)
            return self.status(instance)

        self.api._status.side_effect = starting
        self.on[self.audio] = True  # Windows will start it with the parent
        record = self.ctrl.restore()
        self.assertFalse(pending)
        self.assertFalse(record['pending'])
        self.assertNotIn(call(self.audio, True), self.api.set_enabled.call_args_list)
        self.assertTrue(all(d['after_restore']['started'] for d in record['devices']))

    def test_lost_audio_during_final_check_keeps_retry_without_cycling_port(self):
        self.prepare()
        self.on[self.audio] = True
        first = [True]

        def vanished(instance):
            if instance == self.audio:
                if not first:
                    raise gpu_runtime.GpuError('temporarily unavailable')
                first.pop()
            return self.status(instance)

        self.api._status.side_effect = vanished
        with self.assertRaises(RuntimeError):
            self.ctrl.restore()
        self.assertTrue(self.ctrl._load()['pending'])
        self.api._status.side_effect = self.status
        self.assertFalse(self.ctrl.restore()['pending'])
        self.assertEqual(self.api.set_enabled.call_args_list.count(call(self.root, True)), 1)


class MonitorTests(TestCase):
    def setUp(self):
        self.now = 50.0
        self.gpu, self.cpu = Mock(), Mock()
        self.cpu.sample.return_value = dict(temperature_c=61.0, power_w=20.0)
        self.gpu.sample.return_value = dict(state='active', temperature_c=62, power_w=35)
        self.monitor = system_monitor.Controller(self.cpu, self.gpu, clock=lambda: self.now)
        self.enterContext(patch.object(system_monitor, '_ram_snapshot', return_value=None))

    def test_short_notifications_do_not_shorten_user_pause_or_mask_a_switch(self):
        c = object.__new__(webview_app._AppController)
        c.poller, c._push_event = Mock(sensors=self.monitor), Mock()
        c.prefs = {'auto_reassert_gpio': False}
        c._changed = Mock()
        self.assertIn('gpu_quiet', desktop_presence.tray_command_ids())
        c._handle_tray_event('gpu_quiet')
        self.now += 10
        c._handle_tray_event('display_change')
        c._handle_tray_event('power_resume')
        self.now += 19.99
        for profile in ('ui', 'pad'):
            record = self.monitor.sample({}, profile=profile)
            self.assertTrue(record['gpu']['paused'])
            self.assertEqual(record['cpu']['temperature_c'], 61.0)
            self.assertEqual(cooling_pad.automatic_target(record, record['sampled_at'])[0],
                             cooling_pad.MAX_RPM)
        self.monitor.set_gpu_switching(True)
        self.now += 1
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])
        self.gpu.sample.assert_not_called()
        self.monitor.set_gpu_switching(False)
        self.assertEqual(self.monitor.sample({})['gpu']['state'], 'active')
        self.gpu.sample.assert_called_once_with()

    def test_display_change_extends_quiet_window_after_resume(self):
        c = object.__new__(webview_app._AppController)
        c.poller, c._changed = Mock(sensors=self.monitor), Mock()
        c.prefs = {'auto_reassert_gpio': False}
        c._handle_tray_event('power_resume')
        self.assertEqual(self.monitor.gpu_quiet_until, self.now + 8)
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])
        self.now += 3
        c._handle_tray_event('display_change')
        self.assertEqual(self.monitor.gpu_quiet_until, self.now + 10)
        self.now += 9
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])
        self.now += 1
        self.assertEqual(self.monitor.sample({})['gpu']['state'], 'active')

    def test_only_service_start_or_unstable_display_extends_automatic_pause(self):
        c = object.__new__(webview_app._AppController)
        c.poller = Mock(sensors=self.monitor)
        for result, delay in [({'services_started': []}, 4),
                              ({'services_started': ['NvContainerLocalSystem']}, 10),
                              ({'failed_stage': 'display'}, 10)]:
            c._pause_gpu_sensor(True)
            c._settle_gpu_result(result)
            c._pause_gpu_sensor(False, settle=True)
            self.assertEqual(self.monitor.gpu_quiet_until, self.now + delay)
            self.now += delay
        c._defer_gpu_monitor(30)
        c._settle_gpu_result({'failed_stage': 'display'})
        self.assertEqual(self.monitor.gpu_quiet_until, self.now + 30)
        self.gpu.sample.assert_not_called()

    def test_settle_is_atomic_with_sensor_resume_and_hud_shows_pause(self):
        c = object.__new__(webview_app._AppController)
        c.poller = Mock(sensors=self.monitor)
        c._pause_gpu_sensor(True)
        c._pause_gpu_sensor(False, settle=True)
        self.assertFalse(self.monitor.gpu_switching)
        record = self.monitor.sample({})
        hud = desktop_presence.MonitorFloat._metrics(Mock(), dict(ac_online=True, monitor=record))
        self.assertEqual(hud['gpu_str'], '暂停')
        self.assertFalse(hud['gpu_off'])
        self.assertEqual(hud['pwr_str'], '—')
        self.gpu.sample.assert_not_called()
        self.now += 4
        self.assertEqual(self.monitor.sample({})['gpu']['state'], 'active')

    def test_sleep_to_d0_waits_before_opening_nvml_even_much_later(self):
        sensor = system_monitor.GpuSensor(clock=lambda: self.now)
        sensor._running = Mock(side_effect=['sleeping', 'active', 'active', 'active'])
        dll = Mock()
        dll.nvmlDeviceGetTemperature.return_value = 1
        dll.nvmlDeviceGetPowerUsage.return_value = 1
        sensor._open = Mock(side_effect=lambda: setattr(sensor, 'dll', dll))
        self.assertEqual(sensor.sample()['state'], 'sleeping')
        self.now += 19 * 60
        self.assertTrue(sensor.sample()['paused'])
        self.now += 1
        self.assertTrue(sensor.sample()['paused'])
        sensor._open.assert_not_called()
        self.now += 1
        self.assertEqual(sensor.sample()['state'], 'active')
        sensor._open.assert_called_once_with()
        dll.nvmlShutdown.assert_called_once_with()

    def test_monitor_does_not_enumerate_inactive_paths(self):
        sensor = system_monitor.GpuSensor(clock=lambda: self.now)
        with patch.object(display_paths, 'snapshot', return_value={'paths': []}) as read:
            self.assertFalse(sensor._active_output())
            self.assertFalse(sensor._active_output())
        read.assert_called_once_with(active_only=True)

    def test_display_power_state_parser_and_win32_constants(self):
        self.assertEqual(desktop_presence.DBT_DEVNODES_CHANGED, 0x0007)
        self.assertEqual(desktop_presence.PBT_APMSUSPEND, 0x0004)
        self.assertEqual(desktop_presence.PBT_POWERSETTINGCHANGE, 0x8013)
        self.assertIsNone(desktop_presence._parse_display_power_state(0))

        console_guid = desktop_presence._PowerGuid.from_buffer_copy(
            desktop_presence.GUID_CONSOLE_DISPLAY_STATE.bytes_le)
        other_guid = desktop_presence._PowerGuid.from_buffer_copy(
            uuid.UUID('00000000-0000-0000-0000-000000000001').bytes_le)

        for guid, length, data, expected in [
            (console_guid, 4, 0, 'display_power_off'),
            (console_guid, 4, 1, 'display_power_on'),
            (console_guid, 4, 2, None),
            (console_guid, 2, 0, None),
            (other_guid, 4, 0, None),
        ]:
            buf = desktop_presence._PowerBroadcastSetting(guid=guid, data_length=length, data=data)
            self.assertEqual(desktop_presence._parse_display_power_state(C.addressof(buf)), expected)

    def test_d3_throttles_query_display_config_until_interval_or_defer(self):
        sensor = system_monitor.GpuSensor(clock=lambda: self.now)
        sensor.instance = 'PCI\\VEN_10DE&DEV_2C58\\0'
        sensor.api = Mock()
        sensor.api._locate.return_value = 1
        sensor.api._status.return_value = {'status_known': True, 'problem_code': 0, 'started': True}
        sensor.power = Mock()
        sensor.power.read.return_value = {'most_recent': 'D3'}
        with patch.object(gpu_runtime, '_disabled', return_value=False), \
                patch.object(gpu_runtime, '_healthy', return_value=True), \
                patch.object(display_paths, 'snapshot', return_value={'active_paths_known': True, 'paths': []}) as snap:
            self.assertEqual(sensor._running(), 'sleeping')
            self.now += 2
            self.assertEqual(sensor._running(), 'sleeping')
            self.now += 6
            self.assertEqual(sensor._running(), 'sleeping')
            self.assertEqual(snap.call_count, 1)
            self.now += 2.1
            self.assertEqual(sensor._running(), 'sleeping')
            self.assertEqual(snap.call_count, 2)
            sensor.on_defer()
            self.assertEqual(sensor._running(), 'sleeping')
            self.assertEqual(snap.call_count, 3)

    def test_on_defer_rearms_was_inactive_for_two_second_wake_guard(self):
        sensor = system_monitor.GpuSensor(clock=lambda: self.now)
        sensor._running = Mock(return_value='active')
        dll = Mock()
        dll.nvmlDeviceGetTemperature.return_value = 1
        dll.nvmlDeviceGetPowerUsage.return_value = 1
        sensor._open = Mock(side_effect=lambda: setattr(sensor, 'dll', dll))
        sensor.on_defer()
        paused = sensor.sample()
        self.assertTrue(paused['paused'])
        sensor._open.assert_not_called()
        self.now += 1.9
        self.assertTrue(sensor.sample()['paused'])
        sensor._open.assert_not_called()
        self.now += 0.2
        self.assertEqual(sensor.sample()['state'], 'active')
        sensor._open.assert_called_once_with()

    def test_nvml_error_triggers_backoff_cleared_by_reset_backoff(self):
        sensor = system_monitor.GpuSensor(clock=lambda: self.now)
        sensor._running = Mock(return_value='active')
        sensor._open = Mock(side_effect=RuntimeError('nvml busy'))
        first = sensor.sample()
        self.assertEqual(first['state'], 'unavailable')
        self.assertIn('nvml busy', first['error'])
        self.assertEqual(sensor._open.call_count, 1)
        self.now += 9.5
        second = sensor.sample()
        self.assertEqual(second['state'], 'unavailable')
        self.assertEqual(sensor._open.call_count, 1)
        sensor.reset_backoff()
        third = sensor.sample()
        self.assertEqual(third['state'], 'unavailable')
        self.assertEqual(sensor._open.call_count, 2)
        self.now += 10.1
        dll = Mock()
        dll.nvmlDeviceGetTemperature.return_value = 0
        dll.nvmlDeviceGetPowerUsage.return_value = 0
        sensor._open = Mock(side_effect=lambda: setattr(sensor, 'dll', dll))
        fourth = sensor.sample()
        self.assertEqual(fourth['state'], 'active')
        sensor._open.assert_called_once_with()

    def test_suspend_and_display_off_pause_gpu_and_settle_on_wake(self):
        c = object.__new__(webview_app._AppController)
        c.poller = Mock(sensors=self.monitor)
        c.prefs = {'auto_reassert_gpio': False}
        c._changed = Mock()
        c._lock = self.monitor.lock
        c._resume_seq = 0
        c._resume_timer = Mock()

        c._handle_tray_event('display_power_off')
        self.assertTrue(self.monitor.display_off)
        row_off = self.monitor.sample({})['gpu']
        self.assertTrue(row_off['paused'])
        self.gpu.sample.assert_not_called()

        c._handle_tray_event('display_power_on')
        self.assertFalse(self.monitor.display_off)
        self.assertEqual(self.monitor.gpu_quiet_until, self.now + 8.0)
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])
        self.now += 8.0
        self.assertEqual(self.monitor.sample({})['gpu']['state'], 'active')
        self.assertEqual(self.gpu.sample.call_count, 1)

        prev_timer = c._resume_timer
        c._handle_tray_event('power_suspend')
        prev_timer.cancel.assert_called_once_with()
        self.assertTrue(self.monitor.power_suspended)
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])

        c._handle_tray_event('power_resume')
        self.assertFalse(self.monitor.power_suspended)
        self.assertFalse(self.monitor.display_off)
        self.assertEqual(self.monitor.gpu_quiet_until, self.now + 8.0)
        self.assertTrue(self.monitor.sample({})['gpu']['paused'])
        self.now += 8.0
        self.assertEqual(self.monitor.sample({})['gpu']['state'], 'active')
        self.assertEqual(self.gpu.sample.call_count, 2)


class ServiceTests(TestCase):
    def test_platform_check_never_starts_stopped_or_unavailable_services(self):
        api = Mock()
        api.get.side_effect = [{'state': 1}, {'state': 4}, OSError()]
        states = gpu_services.platform_snapshot(api)
        self.assertEqual(states, {'nvpcf': 1, 'NVDisplay.ContainerLocalSystem': 4,
                                  'NvContainerLocalSystem': None})
        self.assertEqual(len(api.method_calls), 3)

    def test_pending_service_transitions_are_observed_before_start(self):
        for states, starts, success in [([2, 4, 4], 0, True), ([3, 1, 4], 1, True),
                                         ([2] * 21, 0, False)]:
            api = Mock()
            api.get.side_effect = [{'state': s} for s in states]
            with self.subTest(states=states), TemporaryDirectory() as folder, patch.object(
                    gpu_services.time, 'sleep'):
                journal = Path(folder) / 'stopped.json'
                journal.write_text('{"NV": {"status": "pending", "op_id": "A"}}', encoding='utf-8')
                result = gpu_services.restore_op('A', api=api, path=journal)
                self.assertEqual(result['success'], success)
                self.assertEqual(result['started'], ['NV'] if starts else [])
                self.assertEqual(api.start.call_count, starts)
                api.stop.assert_not_called()
                self.assertEqual(bool(gpu_services.load(journal)), not success)

    def test_manual_repair_preserves_running_containers(self):
        with TemporaryDirectory() as folder:
            api = Mock()
            target = 'NVDisplay.ContainerLocalSystem'
            states = {n: dict(state=4, start_type=t)
                      for n, t in gpu_services.S.NVIDIA_RECOVERY_START_TYPES.items()}
            states['FvSvc']['state'] = 1
            api.get.side_effect = lambda name: dict(states[name])

            def recover(name, start_type):
                states[name].update(state=4, start_type=start_type)
                return {'action': 'started'}

            api.recover_nvidia.side_effect = recover
            journal = Path(folder) / 'stopped.json'
            journal.write_text(json.dumps({target: {'status': 'pending'}}), encoding='utf-8')
            for _ in range(2):
                result = gpu_services.restore_for_gpu(api, journal, Path(folder) / 'other.json')
                self.assertTrue(result['success'], result['summary'])
            self.assertFalse(gpu_services.load(journal))
            self.assertEqual(api.recover_nvidia.call_args_list, [call('FvSvc', 3)])
            api.restart_nvidia.assert_not_called()
            api.stop.assert_not_called()

    def test_execute_for_gpu_off_stops_local_before_display_and_aborts_on_phase1_error(self):
        items = [
            {'id': 'svc:disp', 'kind': 'service', 'name': 'NVDisplay.ContainerLocalSystem',
             'service_name': 'NVDisplay.ContainerLocalSystem', 'pid': 10, 'action': 'stop_service'},
            {'id': 'svc:loc', 'kind': 'service', 'name': 'NvContainerLocalSystem',
             'service_name': 'NvContainerLocalSystem', 'pid': 20, 'action': 'stop_service'},
        ]
        with TemporaryDirectory() as folder:
            journal = Path(folder) / 'stopped.json'
            states = {
                'NVDisplay.ContainerLocalSystem': {'state': 4, 'start_type': 2},
                'NvContainerLocalSystem': {'state': 4, 'start_type': 2},
            }
            stopped_order = []
            api = Mock(spec=['get', 'stop', 'start'])
            api.get.side_effect = lambda name: dict(states[name])
            api.stop.side_effect = lambda name: (
                stopped_order.append(name),
                states[name].update(state=1),
            )
            res = gpu_services.execute_for_gpu_off(items, op_id='OP1', api=api, path=journal)
            self.assertEqual(res['service_errors'], [])
            self.assertEqual(stopped_order, ['NvContainerLocalSystem', 'NVDisplay.ContainerLocalSystem'])
            self.assertEqual(res['stopped_services'], ['NvContainerLocalSystem', 'NVDisplay.ContainerLocalSystem'])
            saved = gpu_services.load(journal)
            self.assertEqual(saved['NvContainerLocalSystem']['op_id'], 'OP1')
            self.assertEqual(saved['NVDisplay.ContainerLocalSystem']['op_id'], 'OP1')
            self.assertEqual(saved['NvContainerLocalSystem']['status'], 'stopped')
            self.assertEqual(saved['NVDisplay.ContainerLocalSystem']['status'], 'stopped')

            journal_err = Path(folder) / 'stopped_err.json'
            states_err = {
                'NVDisplay.ContainerLocalSystem': {'state': 4, 'start_type': 2},
                'NvContainerLocalSystem': {'state': 4, 'start_type': 2},
            }
            api_err = Mock(spec=['get', 'stop'])
            api_err.get.side_effect = lambda name: dict(states_err[name])
            api_err.stop.side_effect = RuntimeError('phase 1 stop failed')
            res_err = gpu_services.execute_for_gpu_off(items, op_id='OP2', api=api_err, path=journal_err)
            self.assertEqual(len(res_err['service_errors']), 1)
            self.assertEqual(api_err.stop.call_args_list, [call('NvContainerLocalSystem')])
            saved_err = gpu_services.load(journal_err)
            self.assertEqual(list(saved_err), ['NvContainerLocalSystem'])
            self.assertEqual(saved_err['NvContainerLocalSystem']['status'], 'pending')

    def test_restore_op_starts_display_container_before_local_with_settle(self):
        with TemporaryDirectory() as folder:
            journal = Path(folder) / 'stopped.json'
            journal.write_text(json.dumps({
                'NvContainerLocalSystem': {'status': 'stopped', 'op_id': 'A'},
                'NVDisplay.ContainerLocalSystem': {'status': 'stopped', 'op_id': 'A'},
            }), encoding='utf-8')
            states = {'NvContainerLocalSystem': 1, 'NVDisplay.ContainerLocalSystem': 1}
            api = Mock(spec=['get', 'start'])
            api.get.side_effect = lambda name: {'state': states[name]}
            api.start.side_effect = lambda name: states.__setitem__(name, 4)
            with patch.object(gpu_services.time, 'sleep') as sleep_mock:
                result = gpu_services.restore_op('A', api=api, path=journal)
            self.assertTrue(result['success'], result['summary'])
            self.assertEqual(result['started'], ['NVDisplay.ContainerLocalSystem', 'NvContainerLocalSystem'])
            self.assertEqual(
                api.start.call_args_list,
                [call('NVDisplay.ContainerLocalSystem'), call('NvContainerLocalSystem')],
            )
            sleep_mock.assert_called_once_with(gpu_services.DISPLAY_CONTAINER_SETTLE_S)
            self.assertEqual(gpu_services.load(journal), {})

            journal_single = Path(folder) / 'stopped_single.json'
            journal_single.write_text(json.dumps({
                'NVDisplay.ContainerLocalSystem': {'status': 'stopped', 'op_id': 'A'},
                'NvContainerLocalSystem': {'status': 'stopped', 'op_id': 'B'},
            }), encoding='utf-8')
            states_single = {'NVDisplay.ContainerLocalSystem': 1}
            api_single = Mock(spec=['get', 'start'])
            api_single.get.side_effect = lambda name: {'state': states_single[name]}
            api_single.start.side_effect = lambda name: states_single.__setitem__(name, 4)
            with patch.object(gpu_services.time, 'sleep') as sleep_single:
                res_single = gpu_services.restore_op('A', api=api_single, path=journal_single)
            self.assertTrue(res_single['success'])
            self.assertEqual(res_single['historical'], ['NvContainerLocalSystem'])
            self.assertEqual(res_single['started'], ['NVDisplay.ContainerLocalSystem'])
            self.assertEqual(api_single.start.call_args_list, [call('NVDisplay.ContainerLocalSystem')])
            sleep_single.assert_not_called()

            journal_other = Path(folder) / 'stopped_other.json'
            journal_other.write_text(json.dumps({
                'NVDisplay.ContainerLocalSystem': {'status': 'stopped', 'op_id': 'A'},
                'NvContainerLocalSystem': {'status': 'stopped', 'op_id': 'B'},
            }), encoding='utf-8')
            states_other = {'NVDisplay.ContainerLocalSystem': 1}
            api_other = Mock(spec=['get', 'start'])
            api_other.get.side_effect = lambda name: {'state': states_other[name]}
            api_other.start.side_effect = lambda name: states_other.__setitem__(name, 4)
            with patch.object(gpu_services.time, 'sleep') as sleep_other:
                res_other = gpu_services.restore_stopped(
                    ['NVDisplay.ContainerLocalSystem', 'NvContainerLocalSystem'],
                    api=api_other, path=journal_other, op_id='A',
                )
            self.assertFalse(res_other['success'])
            self.assertEqual(res_other['started'], ['NVDisplay.ContainerLocalSystem'])
            self.assertEqual(api_other.start.call_args_list, [call('NVDisplay.ContainerLocalSystem')])
            sleep_other.assert_not_called()


class PowerGpp9LinkTests(TestCase):
    def _cut_patches(self, events, *, gpio_raises=False):
        report = {
            'can_cut': True,
            'can_cut_gpio_only': True,
            'blocking_reasons': [],
            'gpio_only_blocking_reasons': [],
            'gpio_low': False,
            'gpio': {'driver': {'signed': True}},
            'identity': {'target_root_identity': 'CONFIRMED'},
            'security': {'test_signing': False, 'secure_boot_registry': True},
            'pci_functions': [],
            'device_power': {},
            'rail_telemetry': {'available': True},
        }
        gpp9 = Mock()
        gpp9.read_state.return_value = {'link_disable': False, 'link_status': {'link_up': True}}

        def disable_link(timeout=0.5):
            events.append('disable_link')
            gpp9.read_state.return_value = {'link_disable': True, 'link_status': {'link_down': True}}
            return {'before': {'link_disable': False}, 'poll_down': {'reached': True},
                    'write': {'before': 64, 'after': 80, 'link_disable': True}}

        def set_link_disable(enable):
            events.append(('set_link_disable', enable))
            gpp9.read_state.return_value = {'link_disable': enable, 'link_status': {'link_up': not enable}}
            return {'link_disable': enable}

        gpp9.disable_link.side_effect = disable_link
        gpp9.set_link_disable.side_effect = set_link_disable
        gpp9.poll_link.return_value = {'reached': True}

        gpio_cm = MagicMock()
        gpio = gpio_cm.__enter__.return_value
        if gpio_raises:
            gpio_cm.__enter__.side_effect = RuntimeError('gpio open failed')
        else:
            gpio.cut.side_effect = lambda: (events.append('gpio_cut') or {
                'before': {40: 0xC5, 9: 0xD5}, 'after': {40: 0x84, 9: 0x94}})

        domain = Mock()
        domain.prepare.side_effect = lambda *a, **kw: (events.append('domain_prepare') or {'root_stopped': True})
        domain.restore.side_effect = lambda: (events.append('domain_restore') or {'status': 'restored'})
        return report, gpp9, gpio_cm, domain

    def test_cut_disables_link_before_gpio_and_rolls_back_before_domain_on_failure(self):
        from unittest.mock import MagicMock
        events = []
        report, gpp9, gpio_cm, domain = self._cut_patches(events, gpio_raises=False)
        with patch.object(gpu_modes, 'operation_lock', nullcontext), \
                patch.object(gpu_power.gpu_runtime, '_firmware_gate', return_value={'allowed': True}), \
                patch.object(gpu_power, '_diagnose', return_value=report), \
                patch.object(gpu_power, '_save_record', return_value=Path('cut.json')), \
                patch.object(gpu_power, 'gpu_domain', domain), \
                patch.object(gpu_power, 'display_paths', Mock(snapshot=lambda: {'active_paths_known': True})), \
                patch.object(gpu_power, '_display_state', return_value=(True, True, True, False)), \
                patch.object(gpu_power, '_rail_telemetry', return_value={'available': True}), \
                patch.object(gpu_power, '_wait_link_down', side_effect=lambda *a, **kw: (events.append('wait_down') or {'link_down': True})), \
                patch.object(gpu_power, '_gpp9_link') as link_factory, \
                patch.object(gpu_power.gpio_signed, 'InpOutGpio', return_value=gpio_cm):
            link_factory.return_value.__enter__.return_value = gpp9
            res = gpu_power.cut(performance_baseline={'expected_width': 8})
        self.assertEqual(events, ['domain_prepare', 'disable_link', 'wait_down', 'gpio_cut'])
        self.assertIn('cut_disable', res['record']['gpp9_link'])

        events.clear()
        report2, gpp9_2, gpio_cm2, domain2 = self._cut_patches(events, gpio_raises=True)
        with patch.object(gpu_modes, 'operation_lock', nullcontext), \
                patch.object(gpu_power.gpu_runtime, '_firmware_gate', return_value={'allowed': True}), \
                patch.object(gpu_power, '_diagnose', return_value=report2), \
                patch.object(gpu_power, '_save_record', return_value=Path('cut2.json')), \
                patch.object(gpu_power, 'gpu_domain', domain2), \
                patch.object(gpu_power, 'display_paths', Mock(snapshot=lambda: {'active_paths_known': True})), \
                patch.object(gpu_power, '_display_state', return_value=(True, True, True, False)), \
                patch.object(gpu_power, '_rail_telemetry', return_value={'available': True}), \
                patch.object(gpu_power, '_wait_link_down', side_effect=lambda *a, **kw: (events.append('wait_down') or {'link_down': True})), \
                patch.object(gpu_power, '_gpp9_link') as link_factory2, \
                patch.object(gpu_power.gpio_signed, 'InpOutGpio', return_value=gpio_cm2):
            link_factory2.return_value.__enter__.return_value = gpp9_2
            with self.assertRaisesRegex(RuntimeError, 'gpio open failed'):
                gpu_power.cut(performance_baseline={'expected_width': 8})
        self.assertEqual(events, ['domain_prepare', 'disable_link', 'wait_down', ('set_link_disable', False), 'domain_restore'])

    def test_restore_releases_link_before_domain_and_recovers_stale_link_disable(self):
        from unittest.mock import MagicMock
        root = r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\PORT'
        for name, gpio_state, has_pending, link_disable, link_up, expect_enable in [
            ('normal_after_pon', 'low', True, True, False, True),
            ('stale_disable_no_journal', 'high', False, True, False, True),
            ('healthy_noop', 'high', False, False, True, False),
        ]:
            with self.subTest(name=name):
                events = []
                gpp9 = Mock()
                gpp9.read_state.return_value = {
                    'link_disable': link_disable, 'link_status': {'link_up': link_up}}
                gpp9.read_state.side_effect = [gpp9.read_state.return_value,
                    {'link_disable':False, 'link_status':{'link_up':True, 'width_code':8}}]
                gpp9.enable_link.side_effect = lambda **kw: (events.append('enable_link') or {
                    'poll_up':{'reached':True},
                    'cedr_warning': 'CEDR警告' if name == 'normal_after_pon' else None})
                gpio_cm = MagicMock()
                gpio_cm.__enter__.return_value.restore.side_effect = lambda: (events.append('gpio_restore') or {
                    'before': {40: 0x84, 9: 0x94}, 'after': {40: 0xC5, 9: 0xD5}})
                domain = Mock()
                domain.verify_restore_target.return_value = {
                    'root_instance': root, 'has_pending': has_pending, 'op_id': 'op1'}
                domain.restore.side_effect = lambda: (events.append('domain_restore') or {'status': 'restored'})
                with patch.object(gpu_modes, 'operation_lock', nullcontext), \
                        patch.object(gpu_power.gpu_runtime, '_firmware_gate', return_value={'allowed': True}), \
                        patch.object(gpu_power, 'gpu_domain', domain), \
                        patch.object(gpu_power.gpio_signed, 'backend_problem', return_value=''), \
                        patch.object(gpu_power.gpu_runtime, '_op_store', return_value=Mock(read=lambda:None)), \
                        patch.object(gpu_power.gpio_signed, 'supported', return_value=True), \
                        patch.object(gpu_power.gpio_signed, 'snapshot', return_value={'available': True}), \
                        patch.object(gpu_power, 'classify_gpio', return_value={'state': gpio_state}), \
                        patch.object(gpu_power, '_latest_cut', return_value=None), \
                        patch.object(gpu_power, '_save_record', return_value=Path('restore.json')), \
                        patch.object(gpu_power, '_rail_telemetry', return_value={'available': True}), \
                        patch('gpu_performance.load_baseline', return_value={'expected_width': 8}), \
                        patch.object(gpu_power, '_gpp9_link') as link_factory, \
                        patch.object(gpu_power.gpio_signed, 'InpOutGpio', return_value=gpio_cm):
                    link_factory.return_value.__enter__.return_value = gpp9
                    res = gpu_power.restore()
                if expect_enable:
                    expected_events = (['gpio_restore', 'enable_link', 'domain_restore']
                                       if gpio_state == 'low' else ['enable_link', 'domain_restore'])
                    self.assertEqual(events, expected_events)
                    gpp9.enable_link.assert_called_once_with(
                        timeout=0.5, expected_width=8, retry_degraded=True)
                else:
                    self.assertEqual(events, ['domain_restore'])
                    gpp9.enable_link.assert_not_called()
                    self.assertEqual(res['record']['gpp9_link']['skipped'], 'already_high_and_link_enabled')
                if name == 'normal_after_pon':
                    self.assertEqual(res['warnings'], ['CEDR警告'])
                    self.assertIn('CEDR警告', res['summary'])

"""In-memory GPU job regressions. No hardware, sockets or real processes."""
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch
import json
import threading
import time

import gpu_cleanup as cleanup
import gpu_power as power
import gpu_services as services
import gpu_switch as switch
import webview_app as web


def proc(pid, name, parent=0, role='', protected=False):
    return dict(pid=pid, ppid=parent, exe='C:\\Apps\\' + name, created=pid,
                session=1, role=role, protected=protected)


def choices(*ids, force=()):
    return dict(close_ids=list(ids), force_ids=list(force), restart_ids=[])


def snapshot(*pids, state='enabled'):
    rows = [dict(pid=pid, name='msedgewebview2.exe', luid='0x00000000_0x00000001',
                 dedicated_bytes=1) for pid in pids]
    return dict(admin=True, eco_gate={'allowed': True}, nvidia_state=state,
                nvidia_adapter_luid=(1, 0), target_instance_id='gpu_1',
                activity=dict(known=True, processes=rows), blocking_gpu_processes=rows,
                can_prepare_disable=True, can_disable=not rows, can_enable=state == 'disabled')


class CleanupTests(TestCase):
    def setUp(self):
        self.table = {
            10: proc(10, 'clash-verge.exe'),
            11: proc(11, 'msedgewebview2.exe', 10),
            12: proc(12, 'msedgewebview2.exe', 11, 'gpu-process'),
            13: proc(13, 'msedgewebview2.exe', 11, 'renderer'),
            14: proc(14, 'msedgewebview2.exe', 11, 'gpu-process'),
            20: proc(20, 'Code.exe'), 21: proc(21, 'Code.exe', 20, 'gpu-process'),
            30: proc(30, 'SearchHost.exe', protected=True),
            31: proc(31, 'msedgewebview2.exe', 30, 'gpu-process'),
            40: proc(40, 'Vagus.exe'), 41: proc(41, 'msedgewebview2.exe', 40, 'gpu-process'),
        }
        self.native = Mock(service_pids={}, service_by_name={}, session=1, include_system=True,
                           rights={10: {'can_terminate': True}, 20: {'can_terminate': True}})
        self.native.open.side_effect = lambda pid: (pid, self.table[pid]['exe'])
        self.native.kind_of.return_value = ('app', None)
        self.native.request_close_many.return_value = ({}, {})
        self.native.is_exited.return_value = False
        self.native.is_suspended.return_value = False
        self.native.terminate_many.return_value = {10: ('已结束', True)}
        self.backend = Mock()
        self.enterContext(patch.object(cleanup, 'inspect_process',
                                       lambda pid, *args: self.table.get(pid)))
        self.enterContext(patch.object(switch.gpu_modes, 'operation_lock', nullcontext))

    def plan(self, *pids):
        return cleanup.Plan(self.backend, self.native, record=snapshot(*pids),
                            self_tree=lambda: ({40, 41}, {40, 41, 50}))

    def test_webview_respawn_force_only_original_host(self):
        plan = self.plan(10, 13)
        self.assertEqual(plan.preview()[0]['member_count'], 2)
        self.native.open.assert_called_once_with(10)
        self.backend.snapshot.return_value = snapshot(14)
        plan.execute(True, choices('app:10', force=['app:10']), record=snapshot(14), check_after=False)
        self.native.request_close_many.assert_called_once_with([10])
        self.native.terminate_many.assert_called_once_with([10])
        self.native.close.assert_called_once_with(10)

    def test_amd_overlay_helper_can_be_force_closed(self):
        self.table[15] = proc(15, 'AMDRSSrcExt.exe')
        self.native.rights[15] = {'can_terminate': True}
        self.backend.snapshot.return_value = snapshot(15)
        item = self.plan(15).preview()[0]
        self.assertEqual(item['kind'], 'app')
        self.assertTrue(item['can_force'])
        self.assertIn('AMD', item['reason'])
        result = self.plan(15).execute(True, choices('app:15'), record=snapshot(15), check_after=False)
        self.assertIn('允许强制结束', result['items'][0]['status'])
        self.native.terminate_many.assert_not_called()
        self.native.terminate_many.return_value = {15: ('已结束', True)}
        self.plan(15).execute(True, choices('app:15', force=['app:15']),
                              record=snapshot(15), check_after=False)
        self.native.terminate_many.assert_called_once_with([15])

    def test_windowless_background_app_is_forceable_without_whitelist(self):
        self.table[16] = proc(16, 'SomeHelper.exe')
        self.native.rights[16] = {'can_terminate': True}
        self.native.has_visible_window.return_value = False
        self.backend.snapshot.return_value = snapshot(16)
        item = self.plan(16).preview()[0]
        self.assertTrue(item['can_force'])
        self.assertIn('无可见窗口', item['reason'])
        self.native.terminate_many.return_value = {16: ('已结束', True)}
        self.plan(16).execute(True, choices('app:16', force=['app:16']),
                              record=snapshot(16), check_after=False)
        self.native.terminate_many.assert_called_once_with([16])

    def test_unlisted_visible_app_requires_explicit_force_consent(self):
        self.table[17] = proc(17, 'Editor.exe')
        self.native.rights[17] = {'can_terminate': True}
        self.native.has_visible_window.return_value = True
        plan = self.plan(17)
        item = plan.preview()[0]
        self.assertTrue(item['can_force'])
        with self.assertRaises(ValueError):
            cleanup.validate_choices([item], choices(force=['app:17']))
        self.native.request_close_many.return_value = ({17: 1}, {})
        plan.execute(True, choices('app:17'), record=snapshot(17), check_after=False)
        self.native.terminate_many.assert_not_called()
        self.native.terminate_many.return_value = {17: ('已结束', True)}
        self.backend.snapshot.return_value = snapshot(17)
        self.plan(17).execute(True, choices('app:17', force=['app:17']),
                              record=snapshot(17), check_after=False)
        self.native.wait_graceful.assert_called_with([17], 3.0)
        self.native.terminate_many.assert_called_once_with([17])

    def test_suspended_app_never_queues_stale_window_close(self):
        self.table[20] = proc(20, 'ArbitraryStoreApp.exe')
        self.native.is_suspended.return_value = True
        plan = self.make_switch(snapshot(20), snapshot(20), snapshot(20))
        self.assertIn('挂起', plan.items[0]['reason'])
        self.assertTrue(plan.items[0]['can_force'])
        self.assertEqual(plan.normal_choices()['force_ids'], [])
        result = plan.execute(True, plan.normal_choices())
        self.assertFalse(result['success'])
        self.assertIn('允许强制结束', result['summary'])
        self.assertIn('挂起', result['remaining_processes'][0]['close_status'])
        self.native.request_close_many.assert_not_called()
        self.native.terminate_many.assert_not_called()
        self.services.execute_for_gpu_off.assert_not_called()
        self.backend.set_enabled.assert_not_called()
        self.power.cut.assert_not_called()

    def test_suspended_explicit_force_checks_live_host(self):
        self.native.is_suspended.return_value = True
        self.backend.snapshot.return_value = snapshot(20)
        self.native.terminate_many.return_value = {20: ('已结束', True)}
        self.native.is_exited.side_effect = [False, True]
        result = self.plan(20).execute(True, choices('app:20', force=['app:20']),
                                       record=snapshot(20), check_after=False)
        self.assertTrue(result['items'][0]['success'])
        self.native.request_close_many.assert_not_called()
        self.native.terminate_many.assert_called_once_with([20])

    def test_force_loses_authority_if_pid_reused_during_grace_period(self):
        def refreshed():
            self.table[20] = dict(self.table[20], created=100)
            return snapshot(20)
        self.backend.snapshot.side_effect = refreshed
        self.plan(20).execute(True, choices('app:20', force=['app:20']),
                              record=snapshot(20), check_after=False)
        self.native.terminate_many.assert_not_called()

    def test_unlisted_visible_host_retry_uses_handle_rights(self):
        self.native.rights[21] = {'can_terminate': True}
        plan = self.plan(21)
        target = plan.targets[0]
        self.assertEqual(target['kind'], 'gpu_child')
        self.assertTrue(plan._retry_item(target, None, 'retry')['can_force'])
        self.native.rights[20]['can_terminate'] = False
        self.assertFalse(plan._retry_item(target, None, 'retry')['can_force'])
        plan.close()

    def test_unchecked_new_or_protected_owner_stops_every_close(self):
        for pid in (21, 31, 99):
            with self.assertRaises(ValueError):
                self.plan(12, 21).execute(True, choices('app:10'), record=snapshot(12, pid))
        self.native.request_close_many.assert_not_called()

    def test_unchecked_disappeared_and_no_force_after_release(self):
        plan = self.plan(12, 21)
        self.backend.snapshot.return_value = snapshot()
        res = plan.execute(True, choices('app:10', force=['app:10']), record=snapshot(13), check_after=False)
        self.assertTrue(res['items'][0]['success'])
        self.assertFalse(res['items'][0]['closed_by_us'])
        self.native.request_close_many.assert_called_once_with([10])
        self.native.terminate_many.assert_not_called()

    def test_pid_reused_and_parent_cycle(self):
        plan = self.plan(12)
        self.table[10] = dict(self.table[10], created=9)
        with self.assertRaises(ValueError):
            plan.execute(True, choices('app:10'), record=snapshot(12))
        self.table[11]['ppid'] = 11
        self.assertEqual(self.plan(12).preview()[0]['kind'], 'unknown')
        self.native.request_close_many.assert_not_called()

    def test_query_only_never_force_regardless_of_name(self):
        self.native.rights[10]['can_terminate'] = False
        self.native.rights[20]['can_terminate'] = False
        items = self.plan(12, 21).preview()
        for item in items:
            self.assertFalse(item['can_force'])
            with self.assertRaises(ValueError):
                cleanup.validate_choices(items, choices(item['id'], force=[item['id']]))
        for bad in (None, [], dict(choices(), restart_ids=['app:10']), dict(choices(), x=[]),
                    dict(choices(), close_ids=[10]), choices('app:999')):
            with self.assertRaises(ValueError):
                cleanup.validate_choices(items, bad)

    def make_switch(self, *records, service_items=None):
        self.backend.snapshot.side_effect = records
        self.services = Mock()
        self.services.discover_for_gpu_off.return_value = {'items': service_items} if service_items is not None else {'items': [
            dict(kind='service', id='svc:nv', name='NV', service_name='NV')]}
        self.services.execute_for_gpu_off.return_value = {'stopped_services': ['NV']}
        self.services.restore_op.return_value = {'success': True, 'results': []}
        self.power = Mock()
        self.power.preflight.return_value = {'ok': True}
        self.power.cut.return_value = {'summary': 'done'}
        return switch.OffPlan(self.backend, services_backend=self.services, power_backend=self.power,
                              cleanup_factory=lambda *a, **kw: cleanup.Plan(
                                  self.backend, self.native, record=kw['record'],
                                  self_tree=lambda: ({40, 41}, {40, 41})), op_id='A')

    def test_unverified_driver_state_prevents_cut(self):
        plan = self.make_switch(snapshot(), snapshot(), snapshot(), snapshot(), snapshot())
        self.backend.set_enabled.return_value = {'applied': True}
        result = plan.execute(True, choices())
        self.assertEqual(result['failed_stage'], 'driver')
        self.power.cut.assert_not_called()
        self.services.restore_op.assert_called_once_with('A')

    def test_searchhost_and_core_are_never_targets(self):
        import desktop_guard
        self.assertNotIn('searchhost.exe', desktop_guard.BACKGROUND_EXPLORER_HOSTS)
        self.table[50] = proc(50, 'helper.exe')
        items = self.plan(31, 50).preview()
        self.assertEqual([r['kind'] for r in items], ['protected', 'protected'])
        self.assertEqual(items[0]['name'], 'SearchHost.exe')
        self.native.open.assert_not_called()

    def test_no_implicit_close_when_choices_omitted(self):
        plan = self.make_switch(snapshot(12))
        with self.assertRaises(ValueError):
            plan.execute(acknowledged=True)
        self.native.request_close_many.assert_not_called()
        self.assertIn(call(10), self.native.close.call_args_list)

    def test_gpu_child_migrates_without_closing_host(self):
        self.native.rights.update({12: {'can_terminate': True}, 14: {'can_terminate': True}})
        self.native.terminate_many.side_effect = lambda hs, **kw: {h: ('已结束', True) for h in hs}
        self.backend.snapshot.side_effect = [snapshot(12, 14), snapshot()]
        plan = self.plan(12, 14)
        self.assertEqual(plan.preview()[0]['kind'], 'gpu_child')
        self.assertEqual(plan.preview()[0]['action'], 'restart_gpu')
        self.assertFalse(plan.preview()[0]['close'])
        with patch.object(cleanup, 'set_gpu_power_saving', return_value={'changed': True}) as write:
            res = plan.execute(True, choices(), record=snapshot(12, 14), check_after=False,
                               keep_transient_prefs=True)
        write.assert_called_once_with('C:\\Apps\\msedgewebview2.exe')
        self.native.request_close_many.assert_not_called()
        self.native.terminate_many.assert_called_once_with([12, 14], timeout=1.5)
        self.assertEqual(res['preferences'], [dict(exe='C:\\Apps\\msedgewebview2.exe', shared=True, changed=True)])
        self.assertTrue(res['items'][0]['success'] and res['items'][0]['migrated'])
        self.assertFalse(res['items'][0]['closed_by_us'])
        self.assertNotIn('retry_plan', res)

    def test_gpu_child_retry_plan_when_respawn_stays_on_dgpu(self):
        self.native.rights.update({12: {'can_terminate': True}, 14: {'can_terminate': True},
                                   15: {'can_terminate': True}, 16: {'can_terminate': True}})
        self.table[15] = proc(15, 'msedgewebview2.exe', 11, 'gpu-process')
        self.table[16] = proc(16, 'msedgewebview2.exe', 11, 'gpu-process')
        self.native.terminate_many.side_effect = lambda hs, **kw: {h: ('已结束', True) for h in hs}
        self.backend.snapshot.side_effect = [snapshot(12, 14), snapshot(15), snapshot(16)]
        plan = self.plan(12, 14)
        with patch.object(cleanup, 'set_gpu_power_saving', return_value={'changed': True}) as write, \
                patch.object(cleanup.time, 'sleep'):
            res = plan.execute(True, choices(), record=snapshot(12, 14), check_after=False,
                               keep_transient_prefs=True)
        write.assert_called_once()
        self.assertEqual(self.native.terminate_many.call_count, 2)
        self.assertEqual(self.native.terminate_many.call_args_list[0], call([12, 14], timeout=1.5))
        self.assertEqual(self.native.terminate_many.call_args_list[1], call([15], timeout=1.5))
        self.assertFalse(res['items'][0]['success'])
        self.assertTrue(res['retry_plan']['attempted'])
        self.assertEqual(res['retry_plan']['items'][0]['id'], 'gpu:10')
        self.assertEqual([c['pid'] for c in res['retry_plan']['items'][0]['gpu_children']], [16])
        self.native.request_close_many.assert_not_called()

    def test_switch_restores_shared_preference_after_driver_off(self):
        self.native.rights[12] = {'can_terminate': True}
        self.native.terminate_many.side_effect = lambda hs, **kw: {h: ('已结束', True) for h in hs}
        disabled = snapshot(state='disabled')
        self.backend.snapshot.side_effect = [snapshot(12), snapshot(12), snapshot(12), snapshot(), snapshot()]
        self.backend.set_enabled.return_value = {'applied': True, 'after_snapshot': disabled}
        self.services = Mock()
        self.services.discover_for_gpu_off.return_value = {'items': []}
        self.power = Mock()
        self.power.preflight.return_value = {'ok': True}
        self.power.cut.return_value = {'summary': 'done'}
        plan = switch.OffPlan(self.backend, services_backend=self.services, power_backend=self.power,
                              cleanup_factory=lambda *a, **kw: cleanup.Plan(
                                  self.backend, self.native, record=kw['record'],
                                  self_tree=lambda: ({40, 41}, {40, 41})), op_id='A')
        with patch.object(cleanup, 'set_gpu_power_saving', return_value={'changed': True}), \
                patch.object(cleanup, 'restore_transient_preferences', return_value=[]) as restore:
            res = plan.execute(True, choices())
        self.assertTrue(res['success'])
        self.assertIn('gpu_child', [i['kind'] for i in res['items']])
        self.assertEqual(restore.call_count, 1)
        self.assertEqual(restore.call_args.args[0][0]['exe'], 'C:\\Apps\\msedgewebview2.exe')
        self.native.request_close_many.assert_not_called()

    def test_non_chromium_app_keeps_normal_close(self):
        self.native.rights[20] = {'can_terminate': True}
        self.table[22] = proc(22, 'game.exe', 0)
        plan = cleanup.Plan(self.backend, self.native, record=snapshot(22), self_tree=lambda: (set(), {50}))
        self.assertEqual(plan.preview()[0]['kind'], 'app')
        self.assertEqual(plan.preview()[0]['action'], 'close')
        self.assertTrue(plan.preview()[0]['close'])
        plan.close()

    def test_recheck_exception_rolls_back_even_after_partial_stop(self):
        for where in ('services', 'recheck'):
            plan = self.make_switch(snapshot(), snapshot(), RuntimeError('probe'))
            if where == 'services':
                self.services.execute_for_gpu_off.side_effect = RuntimeError('stop')
            result = plan.execute(True, choices())
            self.assertEqual(result['failed_stage'], where)
            self.services.restore_op.assert_called_once_with('A')
            self.power.cut.assert_not_called()
        self.backend.set_enabled.assert_not_called()

    def test_ui_release_failure_never_touches_apps(self):
        plan = self.make_switch(snapshot(12, 41), snapshot(12, 41), snapshot(12, 41), snapshot(12, 41))
        with patch.object(switch.time, 'sleep'):
            res = plan.execute(True, choices('app:10'), release_ui=Mock())
        self.assertEqual(res['failed_stage'], 'ui_release')
        self.native.request_close_many.assert_not_called()
        self.services.execute_for_gpu_off.assert_not_called()

    def test_ui_and_other_webview_are_distinct(self):
        plan = self.make_switch(snapshot(41, 12), snapshot(41, 12), snapshot(14),
                                snapshot(), snapshot(), snapshot(state='disabled'))
        self.native.request_close_many.return_value = ({10: 1}, {})
        self.native.is_exited.return_value = True
        release = Mock()
        result = plan.execute(True, choices('app:10'), release_ui=release)
        self.assertTrue(result['success'])
        release.assert_called_once()
        self.native.request_close_many.assert_called_once_with([10])
        self.backend.set_enabled.assert_called_once_with(False, acknowledged=True)
        self.power.cut.assert_called_once_with(op_id='A')

    def test_service_failure_not_hidden_by_driver_rollback(self):
        disabled = snapshot(state='disabled')
        plan = self.make_switch(snapshot(), snapshot(), snapshot(), disabled, disabled, snapshot())
        self.power.cut.side_effect = RuntimeError('preparation')
        self.power.cut.side_effect.gpio_attempted = False
        self.services.restore_op.return_value = {'success': False, 'summary': 'service error'}
        result = plan.execute(True, choices())
        self.assertTrue(result['recovery_needed'])
        self.assertEqual(result['rollback_status'], 'failed')
        self.assertIn('service error', result['summary'])

    def test_host_names_in_recheck(self):
        plan = self.make_switch(snapshot(12), snapshot(12), snapshot(14))
        result = plan.execute(True, choices('app:10'))
        self.assertEqual(result['remaining_processes'][0]['host_name'], 'clash-verge.exe')
        self.assertEqual(result['failed_stage'], 'recheck')
        self.services.execute_for_gpu_off.assert_not_called()
        self.services.restore_op.assert_not_called()
        self.backend.set_enabled.assert_not_called()
        self.power.cut.assert_not_called()

    def container_plan(self, *records, service_items=None):
        self.containers = {60: 'NvContainerLocalSystem', 61: 'NVDisplay.ContainerLocalSystem'}
        for pid, name in self.containers.items():
            self.native.service_pids[pid] = [{'name': name}]
            self.table[pid] = proc(pid, name)
        self.native.kind_of.side_effect = lambda h: (
            ('service', self.containers[h]) if h in self.containers else ('app', None))
        self.native.terminate.return_value = 'stopped'
        self.backend.set_enabled.return_value = {'after_snapshot': snapshot(state='disabled')}
        records[0]['profile'] = {'approved_services': list(self.containers.values())}
        return self.make_switch(*records, service_items=service_items)

    def test_cut_restarts_both_nvidia_containers(self):
        discovered = [
            {'id': 'svc:nvdisplay.containerlocalsystem', 'kind': 'service',
             'name': 'NVDisplay.ContainerLocalSystem',
             'service_name': 'NVDisplay.ContainerLocalSystem', 'pid': 61, 'action': 'stop_service'},
            {'id': 'svc:nvcontainerlocalsystem', 'kind': 'service',
             'name': 'NvContainerLocalSystem', 'service_name': 'NvContainerLocalSystem',
             'pid': 60, 'action': 'stop_service'},
        ]
        plan = self.container_plan(snapshot(), snapshot(), snapshot(), service_items=discovered)
        self.services.execute_for_gpu_off.return_value = {
            'stopped_services': ['NvContainerLocalSystem', 'NVDisplay.ContainerLocalSystem'],
            'summary': '',
        }
        self.assertEqual([item['service_name'] for item in plan.service_items],
                         ['NVDisplay.ContainerLocalSystem', 'NvContainerLocalSystem'])
        result = plan.execute(True, choices())
        self.assertTrue(result['success'], result['summary'])
        args, kwargs = self.services.execute_for_gpu_off.call_args
        self.assertEqual([item['service_name'] for item in args[0]],
                         ['NVDisplay.ContainerLocalSystem', 'NvContainerLocalSystem'])
        self.assertEqual(kwargs, {'op_id': 'A'})
        self.power.cut.assert_called_once_with(op_id='A')

    def test_empty_preview_skips_scm_and_rejects_new_owner(self):
        with patch.object(cleanup, 'Windows', return_value=self.native) as windows:
            plan = cleanup.Plan(self.backend, include_system=True, record=snapshot())
            windows.assert_called_once_with(include_system=False)
            with self.assertRaises(ValueError):
                plan.execute(True, choices(), record=snapshot(10))
        self.native.request_close_many.assert_not_called()
        self.native.terminate.assert_not_called()

    def test_preflight_reuse_never_spans_different_snapshots(self):
        owner = Mock(power=power)
        check = switch.So6110CutAdapter._check_power
        with patch.object(power, 'preflight', return_value={'ok': False}) as read:
            check(owner, {'cut_preflight': {'ok': True}})
            with self.assertRaises(RuntimeError):
                check(owner, {'cut_preflight': {'ok': False, 'blockers': ['changed']}})
            read.assert_not_called()
            with self.assertRaises(RuntimeError):
                check(owner, {})
            read.assert_called_once_with({})

    def test_only_container_still_holding_gpu_is_stopped(self):
        plan = self.container_plan(snapshot(10, 60, 61), snapshot(10, 60, 61),
                                   snapshot(61), snapshot())
        result = plan.execute(True, choices('app:10'))
        self.assertTrue(result['success'], result['summary'])
        self.assertEqual([r['pid'] for r in result['items'] if r['kind'] == 'service'], [61])
        self.native.terminate.assert_called_once_with(61, op_id='A')
        self.services.execute_for_gpu_off.assert_not_called()
        self.power.cut.assert_called_once_with(op_id='A')

    def test_blocker_or_new_service_after_app_cleanup_leaves_containers_alone(self):
        for live in (snapshot(10, 60), snapshot(60, 61), dict(snapshot(60), activity_deferred=True),
                     dict(snapshot(60), action='disable')):
            with self.subTest(live=live):
                plan = self.container_plan(snapshot(10, 60), snapshot(10, 60), live)
                result = plan.execute(True, choices('app:10'))
                self.assertEqual(result['failed_stage'], 'recheck')
                self.assertEqual(result['rollback_status'], 'not_needed')
                self.native.terminate.assert_not_called()
                self.services.restore_op.assert_not_called()
                self.backend.set_enabled.assert_not_called()
                self.power.cut.assert_not_called()

    def test_failed_stop_of_active_container_recovers_only_this_operation(self):
        plan = self.container_plan(snapshot(60), snapshot(60))
        self.native.terminate.side_effect = RuntimeError('timeout')
        self.services.restore_op.return_value = {'success': True, 'started': [self.containers[60]]}
        result = plan.execute(True, choices())
        self.assertEqual(result['failed_stage'], 'services')
        self.assertEqual(result['services_started'], [self.containers[60]])
        self.services.restore_op.assert_called_once_with('A')
        self.backend.set_enabled.assert_not_called()
        self.power.cut.assert_not_called()

    def test_failed_service_rollback_can_retry_without_any_power_action(self):
        plan = self.container_plan(snapshot(60), snapshot(60), snapshot(60))
        plan.op_store = store = MagicMock()
        self.services.restore_op.side_effect = [
            {'success': False}, {'success': True, 'started': [self.containers[60]]}]
        result = plan.execute(True, choices())
        self.assertTrue(result['recovery_needed'])
        entry = store.write.call_args.args[0]
        self.assertEqual(entry['restore_stage'], 'services')
        self.assertIsNone(entry['power_backend'])
        store.read.return_value = entry
        self.backend.snapshot.side_effect = [snapshot(state='disabled'), snapshot()]
        for expected in (False, True):
            retry = switch.restore(self.backend, service_backend=self.services,
                                   power_backend=self.power, op_store=store)
            self.assertEqual(retry['success'], expected)
        self.assertEqual(retry['services_started'], [self.containers[60]])
        self.assertEqual(self.services.restore_op.call_args_list, [call('A'), call('A')])
        self.backend.set_enabled.assert_not_called()
        self.power.restore.assert_not_called()
        self.power.cut.assert_not_called()
        store.clear.assert_called_once_with()

    def test_windows_auto_restart_during_rollback_never_reissues_enable(self):
        plan = self.container_plan(snapshot(60), snapshot(60), snapshot(),
                                   dict(snapshot(), cut_supported=True))
        self.power.cut.side_effect = RuntimeError('root recovered')
        self.power.cut.side_effect.gpio_attempted = False
        self.backend.restore_sample.return_value = 'stable'
        with patch.object(switch.time, 'sleep'):
            result = plan.execute(True, choices())
        self.assertFalse(result['success'])
        self.assertFalse(result['recovery_needed'])
        self.backend.set_enabled.assert_called_once_with(False, acknowledged=True)
        self.assertEqual(self.backend.restore_sample.call_count, 3)
        self.services.restore_op.assert_called_once_with('A')


class IdentityTests(TestCase):
    def test_inspect_reads_once_without_retaining_arguments(self):
        import sys
        ps = MagicMock()
        p = ps.Process.return_value
        p.exe.return_value = r'C:\Apps\msedgewebview2.exe'
        p.ppid.return_value = 11
        p.create_time.return_value = 12
        p.cmdline.return_value = ['app', '--type=gpu-process', '--private=PRIVATE']
        native = Mock(windows='c:\\windows\\')
        native.session_of.return_value = 1
        cache = {}
        with patch.dict(sys.modules, psutil=ps):
            row = cleanup.inspect_process(12, cache, native)
            self.assertIs(row, cleanup.inspect_process(12, cache, native))
        self.assertEqual(row['role'], 'gpu-process')
        self.assertNotIn('PRIVATE', repr(row))
        ps.Process.assert_called_once_with(12)

    def test_query_only_no_wait_or_force(self):
        import sys
        api = object.__new__(cleanup.Windows)
        api.k = Mock()
        api.service_handles, api.audio_recycle_handles = {}, set()
        api.rights = {1: dict(can_wait=False, can_terminate=False)}
        api.identities = {1: (10, 10, 'app')}
        ps = Mock()
        ps.Process.return_value.create_time.return_value = 10
        with patch.dict(sys.modules, psutil=ps):
            self.assertFalse(api.is_exited(1))
            self.assertFalse(api.terminate_many([1])[1][1])
        api.k.WaitForSingleObject.assert_not_called()
        api.k.TerminateProcess.assert_not_called()


class RecoveryTests(TestCase):
    def test_resume_and_restore_match_original_operation(self):
        self.enterContext(patch.object(switch.gpu_modes, 'operation_lock', nullcontext))
        self.enterContext(patch.object(power.gpu_runtime, '_firmware_gate', return_value={'allowed': True}))
        domain = self.enterContext(patch.object(power, 'gpu_domain'))
        domain.read_session.return_value = {'pending': True, 'op_id': 'A'}
        domain.verify_restore_target.return_value = {'op_id': 'A'}
        domain.validate_gpio_only.return_value = {}
        domain.restore.return_value = {}
        gpio = self.enterContext(patch.object(power, 'gpio_signed'))
        store = self.enterContext(patch.object(power.gpu_runtime, '_op_store'))
        store.return_value.read.return_value = dict(action='cut',status='completed',op_id='A',pending_restore=True)
        gpio.backend_problem.return_value = ''
        gpp = gpio.Gpp9LinkControl.return_value.__enter__.return_value
        gpp.read_state.side_effect = [
            dict(link_disable=False), dict(link_disable=True, link_status=dict(link_down=True)),
            dict(link_disable=False, link_status=dict(link_up=True))]
        gpp.disable_link.return_value = {'poll_down':{'reached':True}}
        gpio.snapshot.return_value = {'available': True}
        gpio.InpOutGpio.return_value.__enter__.return_value.cut.return_value = {
            'before': {40: 1, 9: 1}, 'after': {40: 0, 9: 0}}
        report = dict(can_cut_gpio_only=True, gpio_only_blocking_reasons=[],
                      gpio={}, identity={}, security={}, pci_functions=[])
        self.enterContext(patch.object(power, '_diagnose', return_value=report))
        self.enterContext(patch.object(power, '_save_record', return_value='in-memory'))
        self.enterContext(patch.object(power, '_latest_cut', return_value=None))
        self.enterContext(patch.object(power, 'classify_gpio', return_value={'state': 'high'}))
        self.enterContext(patch.object(power, 'display_paths', Mock(snapshot=lambda: {'active_paths_known': True})))
        self.enterContext(patch.object(power, '_display_state', return_value=(True, True, True, False)))
        self.assertEqual(power.cut_gpio_only()['record']['op_id'], 'A')
        backend, scm = Mock(), Mock()
        backend.snapshot.return_value = snapshot()
        scm.restore_op.return_value = {'success': True}
        self.assertTrue(switch.restore(backend, service_backend=scm)['success'])
        scm.restore_op.assert_called_once_with('A')

    def test_pending_stop_reconciles_only_own_service(self):
        saved = dict(a={'op_id': 'A', 'status': 'pending'}, b={'op_id': 'B', 'status': 'stopped'})
        api = Mock()
        api.get.side_effect = [{'state': 1}, {'state': 4}]
        with patch.object(services, 'load', return_value=saved), patch.object(services.S, '_save'):
            self.assertTrue(services.restore_op('A', api=api)['success'])
            self.assertFalse(services.restore_op(None, api=api)['success'])
        api.start.assert_called_once_with('a')
        self.assertEqual(list(saved), ['b'])

    def test_log_rotation_and_fields(self):
        c = object.__new__(web._AppController)
        with patch.object(web, 'ROOT', MagicMock()) as root:
            path = root.__truediv__.return_value.__truediv__.return_value
            path.stat.return_value.st_size = 1048576
            c._gpu_failure('A', 'recheck', 'error', remaining_processes=[
                dict(pid=9, host_name='Host', cmdline='PRIVATE')])
            path.replace.assert_called_once()
            stream = path.open.return_value.__enter__.return_value
            stream.write.assert_called_once()
            line = stream.write.call_args.args[0]
            self.assertNotIn('PRIVATE', line)
            self.assertEqual(json.loads(line.split('gpu: ', 1)[1])['hosts'], [[9, 'Host']])


class UiTests(TestCase):
    def setUp(self):
        c = self.ctrl = object.__new__(web._AppController)
        c._lock, c._display_lock, c._ui_proc_lock = threading.RLock(), threading.RLock(), threading.Lock()
        c._gpu_job_done, c._changed = threading.Event(), threading.Event()
        c._gpu_plans = {}
        c._ui_id, c._resume_seq = 7, 0
        c._gpu_open_pending = c._gpu_switching = c.closing = c._ui_minimized = False
        c._display_pending = c._resume_timer = c.poller = None
        c._ipc, c.tray, c._ui_proc = Mock(), Mock(available=True), Mock()
        c._ui_proc.poll.return_value = None
        c._ui_connected = c.main_shown = True
        c._log_error, c.open_ui, c._push_event = Mock(), Mock(), Mock()
        self.plan = Mock(items=[dict(id='self_ui:11', kind='self_ui')], warnings=[], skipped=[])
        c.backends = dict(gpu_switch=Mock(prepare_off=Mock(return_value=self.plan)), gpu_runtime=Mock())
        self.enterContext(patch.object(web.threading, 'Timer'))

    def test_accepted_before_close_detach_keeps_job(self):
        c = self.ctrl
        prep = c.gpu_prepare_off()
        order = []

        def send(*a, **kw):
            order.append('close')
            c._ui_proc.poll.return_value = 0
            c.detach_ui(7)
            self.plan.close.assert_not_called()
            return True

        def execute(**kwargs):
            kwargs['release_ui']()
            order.append('execute')
            return dict(success=True)

        c._ipc.push_event.side_effect = send
        self.plan.execute.side_effect = execute
        out = c.gpu_execute_off(prep['token'], choices(), ui_id=7,
                                accept=lambda r: order.append('accepted') or True)
        self.assertTrue(out['ok'])
        self.assertEqual(order, ['accepted', 'close', 'execute'])
        c.open_ui.assert_called_once()
        self.assertFalse(c._gpu_switching)
        self.assertTrue(c._gpu_job_done.is_set())
        self.assertFalse(c.gpu_execute_off(prep['token'], choices())['ok'])
        self.plan.execute.assert_called_once()

    def test_expired_and_changed_ui(self):
        c = self.ctrl
        token = c.gpu_prepare_off()['token']
        self.assertFalse(c.gpu_execute_off(token, choices(), ui_id=8)['ok'])
        c._gpu_plans[token]['deadline'] = time.monotonic() - 1
        self.assertFalse(c.gpu_execute_off(token, choices(), ui_id=7)['ok'])
        self.plan.execute.assert_not_called()
        self.plan.close.assert_called_once()

    def test_no_tray_and_failed_accept_do_not_close(self):
        c = self.ctrl
        c.tray.available = False
        self.assertFalse(c.gpu_prepare_off()['ok'])
        c.tray.available = True
        prep = c.gpu_prepare_off()
        res = c.gpu_execute_off(prep['token'], choices(), ui_id=7, accept=lambda _: False)
        self.assertFalse(res['ok'])
        self.plan.execute.assert_not_called()
        c._ipc.push_event.assert_not_called()

    def test_failure_notifies_surviving_ui_once(self):
        c = self.ctrl
        prep = c.gpu_prepare_off()
        self.plan.execute.return_value = dict(success=False, failed_stage='ui_release', summary='failed')
        c.gpu_execute_off(prep['token'], choices(), ui_id=7, accept=lambda _: True)
        c._push_event.assert_called_once()
        self.assertEqual(c._push_event.call_args.args[0]['type'], 'gpu_job_result')
        c._log_error.assert_called_once()
        c.open_ui.assert_not_called()

    def test_display_preview_and_active_job_block(self):
        c = self.ctrl
        c._display_pending = {}
        self.assertFalse(c.gpu_prepare_off()['ok'])
        c._display_pending = None
        with c._gpu_operation():
            self.assertFalse(c.gpu_prepare_off()['ok'])
            self.assertTrue(c._gpu_switching)
        self.assertFalse(c._gpu_switching)

    def test_resume_retry_keeps_same_generation(self):
        c = self.ctrl
        c.prefs = {'auto_reassert_gpio': True}
        c._write_guard = lambda _: nullcontext()
        c.backends['gpu_power'] = Mock(reassert_after_resume=Mock(return_value={'action': 'retryable'}))
        c._run_resume_reassert(0)
        self.assertEqual(c._resume_seq, 0)
        c._resume_timer.start.assert_called_once()

    def test_rpc_flushes_one_reply_before_worker(self):
        import io
        c = self.ctrl
        prep = c.gpu_prepare_off()
        c._write_guard = lambda _: nullcontext()
        ipc = web._CoreIpcServer(c, web.Api(c))
        with patch.object(web, '_ThreadedLoopbackServer') as server, patch.object(web.threading, 'Thread'):
            server.return_value.server_address = ('localhost', 0)
            ipc.start()
            cls = server.call_args.args[1]
        handler = object.__new__(cls)
        handler.rfile = io.BytesIO(json.dumps(dict(
            op='call', token=ipc.token, ui_id=7, method='gpu_execute_off',
            args=[prep['token'], choices()])).encode())
        handler.wfile = Mock()
        flushed = []

        def execute(**kw):
            flushed.append(handler.wfile.flush.call_count)
            return dict(success=False, failed_stage='ui_release')

        self.plan.execute.side_effect = execute
        handler.handle()
        handler.wfile.write.assert_called_once()
        response = json.loads(handler.wfile.write.call_args.args[0])
        self.assertTrue(response['result']['accepted'])
        self.assertEqual(flushed, [1])

    def test_uncertain_recovery_keeps_ui_in_tray(self):
        c = self.ctrl
        prep = c.gpu_prepare_off()
        c._ui_proc.poll.return_value = 0
        self.plan.execute.return_value = dict(success=False, recovery_needed=True, failed_stage='power')
        c.gpu_execute_off(prep['token'], choices(), ui_id=7, accept=lambda _: True)
        c.open_ui.assert_not_called()
        c.tray.notify_gpu_recovery.assert_called_once()
        self.assertTrue(c._last_gpu_result['recovery_needed'])

    def test_shutdown_timeout_does_not_tear_down_job(self):
        c = self.ctrl
        c._gpu_job_done = Mock(wait=Mock(return_value=False))
        self.assertFalse(c.request_exit()['ok'])
        self.assertFalse(c.closing)
        c._gpu_job_done.wait.assert_called_once_with(45)


class GuardrailTests(TestCase):
    def test_wait_power_idle_skips_when_under_threshold_and_bounds_polling(self):
        fast = switch._wait_power_idle('gpu_1', baseline={'nvml': {'power_draw_w': 22.0}})
        self.assertEqual(fast, {'settled': True, 'waited_s': 0.0, 'samples': 0,
                                'initial_w': 22.0, 'final_w': 22.0})

        clock_state = {'now': 0.0}
        readings = iter([{'power_draw_w': 55.0}, {'power_draw_w': 28.5}])
        res = switch._wait_power_idle(
            'gpu_1', baseline={'nvml': {'power_draw_w': 90.0}}, threshold_w=35.0,
            max_wait_s=3.0, interval_s=0.3, read_power=lambda _: next(readings),
            sleep=lambda dt: clock_state.update(now=clock_state['now'] + dt),
            clock=lambda: clock_state['now'])
        self.assertTrue(res['settled'])
        self.assertEqual(res['samples'], 2)
        self.assertEqual(res['final_w'], 28.5)
        self.assertAlmostEqual(res['waited_s'], 0.6)

        clock_state2 = {'now': 0.0}
        res_to = switch._wait_power_idle(
            'gpu_1', baseline={'nvml': {'power_draw_w': 80.0}}, threshold_w=35.0,
            max_wait_s=1.0, interval_s=0.4, read_power=lambda _: {'power_draw_w': 60.0},
            sleep=lambda dt: clock_state2.update(now=clock_state2['now'] + dt),
            clock=lambda: clock_state2['now'])
        self.assertFalse(res_to['settled'])
        self.assertEqual(res_to['samples'], 3)
        self.assertLessEqual(res_to['waited_s'], 1.0)

    def test_recent_restore_elapsed_s_reads_newest_restore_record(self):
        from datetime import datetime, timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            p = Path(folder) / '20261227T010000_000000Z_abc_restore.json'
            p.write_text(json.dumps({
                'time_utc': '2026-12-26T17:00:00+00:00',
                'windows_restore': {'finished_utc': '2026-12-26T17:00:10+00:00'},
            }), encoding='utf-8')
            elapsed = switch._recent_restore_elapsed_s(
                folder=folder, now_utc=datetime(2026, 12, 26, 17, 0, 28, tzinfo=timezone.utc))
            self.assertEqual(elapsed, 18.0)

    def test_cut_guardrails_warn_without_blocking_and_restore_surfaces_record_warnings(self):
        base_snap = {
            **snapshot(),
            'cut_supported': True,
            'cut_preflight': {'ok': True},
            'action': 'cut',
            'profile': {'profile_id': 'p1', 'approved_services': []},
        }
        backend = Mock()
        backend.snapshot.return_value = base_snap
        backend.set_enabled.return_value = {'after_snapshot': {
            **base_snap, 'nvidia_state': 'disabled', 'can_enable': True}}
        with patch.object(switch.gpu_modes, 'operation_lock', nullcontext), \
                patch.object(cleanup, 'Windows', return_value=MagicMock()), \
                patch.object(switch, 'gpu_power') as real_power, \
                patch.object(switch, 'gpu_services') as svcs, \
                patch.object(switch, '_recent_restore_elapsed_s', return_value=15.0), \
                patch.object(switch.gpu_performance, 'capture_baseline',
                             return_value={'available': True, 'nvml': {'power_draw_w': 60.0}}), \
                patch.object(switch, '_wait_power_idle',
                             return_value={'settled': False, 'waited_s': 3.0, 'final_w': 42.5}):
            real_power.__name__ = 'gpu_power'
            real_power.cut.return_value = {'summary': 'ok'}
            svcs.discover_for_gpu_off.return_value = {'items': [], 'warnings': []}
            plan = switch.OffPlan(backend, power_backend=real_power, services_backend=svcs)
            self.assertTrue(any('15 秒' in w for w in plan.warnings))
            res = plan.execute(True, choices())
            self.assertTrue(res['success'])
            self.assertIn('42.5 W', res['summary'])

        # Restore surfaces record['warnings'] without touching nvpcf or EC
        rest_backend, scm, rest_power = Mock(), Mock(), Mock()
        rest_backend.snapshot.side_effect = [snapshot(state='disabled'), snapshot(state='enabled')]
        rest_power.restore.return_value = {
            'summary': 'done', 'log_path': '', 'warnings': ['CEDR警告'],
            'record': {'warnings': ['CEDR警告'], 'domain': {}},
        }
        scm.restore_op.return_value = {'success': True}
        with patch.object(switch.gpu_modes, 'operation_lock', nullcontext):
            rest = switch.restore(rest_backend, power_backend=rest_power, service_backend=scm)
        self.assertTrue(rest['success'])
        self.assertIn('CEDR警告', rest['warnings'])
        self.assertIn('CEDR警告', rest['summary'])
        scm.start.assert_not_called()

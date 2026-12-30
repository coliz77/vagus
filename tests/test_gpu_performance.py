"""Offline tests for cut/restore PCIe link and power-profile verification."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import json

import gpu_performance


def _telemetry(width=8, max_width=8, link_up=True, training=False, speed=4, max_speed=4, ptof=1):
    return {
        'available': True,
        'backend': 'inpoutx64',
        'gpp9': {
            'link_status': {
                'speed_code': speed, 'width_code': width,
                'link_training': training, 'dllla': link_up,
                'link_up': link_up and not training, 'link_down': not link_up and not training,
            },
            'link_capabilities': {'max_speed_code': max_speed, 'max_width': max_width},
            'link_control': {'link_disable': False, 'retrain': False},
            'slot_control': {'dll_state_changed_enable': True},
        },
        'tpnv': {'ptof': ptof, 'effective_ms': {'TM02': 10, 'TM03': 100, 'TM04': 10}},
    }


def _profile(mode=2, fan_mode=0):
    names = {0: '平衡', 2: '性能', 5: '静音'}
    return {'available': True, 'mode': mode, 'name': names.get(mode, str(mode)),
            'fan_mode': fan_mode, 'fan_name': '自动' if fan_mode == 0 else '手动'}


def _pnp(width=8, gen=4):
    return {'available': True, 'source': 'Windows PnP',
            'current_gen': gen, 'current_width': width, 'max_gen': 5, 'max_width': 16}


def _nvml(limit=140.0, width=8, **overrides):
    result = {'available': True, 'source': 'NVIDIA NVML',
              'enforced_limit_w': limit, 'default_limit_w': 95.0,
              'min_limit_w': 5.0, 'max_limit_w': 175.0,
              'power_draw_w': 20.0, 'link_width': width, 'link_gen': 2}
    result.update(overrides)
    return result


def _sample(telemetry=None, profile=None, pnp=None, nvml=None, ac=True):
    telemetry = _telemetry() if telemetry is None else telemetry
    return {
        'time_utc': '2026-12-26T15:00:00+00:00',
        'ac_online': ac,
        'profile': _profile() if profile is None else profile,
        'gpp9': gpu_performance._gpp9_summary(telemetry),
        'pnp': _pnp() if pnp is None else pnp,
        'nvml': _nvml() if nvml is None else nvml,
    }


def _baseline(width=8, mode=2, fan_mode=0):
    return {
        'available': True,
        'time_utc': '2026-12-26T14:00:00+00:00',
        'ac_online': True,
        'profile': _profile(mode, fan_mode),
        'gpp9': gpu_performance._gpp9_summary(_telemetry(width=width)),
        'pnp': _pnp(width=width),
        'nvml': _nvml(width=width),
        'observed_width': width,
        'expected_width': 8,
        'width_sources': {'gpp9': width, 'windows_pnp': width, 'nvml': width},
    }


class AssessTests(TestCase):
    def test_healthy_restore_passes(self):
        after = _sample()
        after['observed_width'] = 8
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 8, 'nvml': 8}
        check = gpu_performance.assess(_baseline(), after)
        self.assertTrue(check['ok'])
        self.assertFalse(check['degraded'])
        self.assertEqual(check['warnings'], [])
        self.assertTrue(check['link']['ok'])
        self.assertTrue(check['profile']['ok'])
        self.assertTrue(check['power']['ok'])
        self.assertIsNone(check['headline'])

    def test_x1_link_degradation_is_explicit(self):
        after = _sample(telemetry=_telemetry(width=1), pnp=_pnp(width=1), nvml=_nvml(width=1))
        after['observed_width'] = 1
        after['width_sources'] = {'gpp9': 1, 'windows_pnp': 1, 'nvml': 1}
        check = gpu_performance.assess(_baseline(width=8), after)
        self.assertFalse(check['ok'])
        self.assertTrue(check['degraded'])
        self.assertFalse(check['link']['ok'])
        self.assertEqual(check['link']['expected_width'], 8)
        self.assertEqual(check['link']['observed_width'], 1)
        self.assertEqual(check['link']['before_width'], 8)
        self.assertIn('x1', check['headline'])
        self.assertIn('x8', check['headline'])
        self.assertIn('重启', check['headline'])
        self.assertTrue(any('降级' in item and 'x8' in item and 'x1' in item and '重启' in item
                            for item in check['warnings']))
        self.assertTrue(check['power']['ok'])

    def test_degradation_is_detected_without_cut_baseline(self):
        after = _sample(telemetry=_telemetry(width=1), pnp=_pnp(width=1), nvml=_nvml(width=1))
        after['observed_width'] = 1
        after['width_sources'] = {'gpp9': 1, 'windows_pnp': 1, 'nvml': 1}
        check = gpu_performance.assess(None, after)
        self.assertFalse(check['ok'])
        self.assertTrue(check['degraded'])
        self.assertIn('x1', check['headline'])
        self.assertIn('x8', check['headline'])

    def test_link_training_and_link_down_fail_verification(self):
        for telemetry, word in ((_telemetry(training=True), '训练'),
                                (_telemetry(link_up=False), '未就绪')):
            with self.subTest(word=word):
                after = _sample(telemetry=telemetry)
                after['observed_width'] = 8
                after['width_sources'] = {'gpp9': 8}
                check = gpu_performance.assess(_baseline(), after)
                self.assertFalse(check['ok'])
                self.assertFalse(check['link']['ok'])
                self.assertIn(word, check['headline'])

    def test_gpp9_width_overrides_stale_pnp_and_nvml(self):
        after = _sample(telemetry=_telemetry(width=8), pnp=_pnp(width=1), nvml=_nvml(width=1))
        after['observed_width'] = 1
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 1, 'nvml': 1}
        check = gpu_performance.assess(_baseline(), after)
        self.assertTrue(check['ok'], check['warnings'])
        self.assertFalse(check['degraded'])
        self.assertTrue(check['link']['ok'])
        self.assertEqual(check['link']['observed_width'], 8)
        self.assertEqual(check['link']['sources'], {'gpp9': 8, 'windows_pnp': 1, 'nvml': 1})
        self.assertEqual(check['warnings'], [])
        self.assertIsNone(check['headline'])

    def test_gpp9_degradation_is_not_masked_by_cached_driver_widths(self):
        after = _sample(telemetry=_telemetry(width=1), pnp=_pnp(width=8), nvml=_nvml(width=8))
        check = gpu_performance.assess(_baseline(width=8), after)
        self.assertFalse(check['ok'])
        self.assertTrue(check['degraded'])
        self.assertEqual(check['link']['observed_width'], 1)
        self.assertIn('x1', check['headline'])

    def test_unavailable_gpp9_is_unverified_not_degraded_from_cached_widths(self):
        after = _sample(telemetry={'available': False, 'error': 'asleep'},
                        pnp=_pnp(width=1), nvml=_nvml(width=1))
        after['observed_width'] = 1
        after['width_sources'] = {'windows_pnp': 1, 'nvml': 1}
        check = gpu_performance.assess(_baseline(width=8), after)
        self.assertFalse(check['ok'])
        self.assertFalse(check['degraded'])
        self.assertIsNone(check['link']['ok'])
        self.assertIsNone(check['headline'])
        self.assertTrue(any('GPP9' in item for item in check['warnings']))

    def test_power_limit_below_performance_base(self):
        after = _sample(nvml=_nvml(limit=95.0))
        after['observed_width'] = 8
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 8, 'nvml': 8}
        check = gpu_performance.assess(_baseline(), after)
        self.assertFalse(check['ok'])
        self.assertFalse(check['power']['ok'])
        self.assertEqual(check['power']['expected_min_w'], 125.0)
        self.assertTrue(any('功率上限偏低' in item and '135 W' in item for item in check['warnings']))
        self.assertIn('95 W', check['headline'])

    def test_battery_skips_performance_power_floor(self):
        after = _sample(nvml=_nvml(limit=92.0), ac=False)
        after['observed_width'] = 8
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 8, 'nvml': 8}
        check = gpu_performance.assess(_baseline(), after)
        self.assertTrue(check['ok'])
        self.assertIsNone(check['power']['ok'])
        self.assertEqual(check['power']['expected_min_w'], None)
        self.assertIn('电池供电', check['power']['note'])

    def test_profile_change_is_reported_and_skips_performance_floor(self):
        after = _sample(profile=_profile(mode=5), nvml=_nvml(limit=90.0))
        after['observed_width'] = 8
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 8, 'nvml': 8}
        check = gpu_performance.assess(_baseline(mode=2), after)
        self.assertFalse(check['ok'])
        self.assertFalse(check['profile']['ok'])
        self.assertIsNone(check['power']['ok'])
        self.assertTrue(any('性能档位' in item for item in check['warnings']))
        self.assertIn('性能', check['headline'])

    def test_nvml_failure_is_reported_as_unverified(self):
        after = _sample(nvml={'available': False, 'error': 'driver unavailable'})
        after['observed_width'] = 8
        after['width_sources'] = {'gpp9': 8, 'windows_pnp': 8}
        check = gpu_performance.assess(_baseline(), after)
        self.assertFalse(check['ok'])
        self.assertIsNone(check['power']['ok'])
        self.assertTrue(any('NVIDIA 功率上限' in item and 'driver unavailable' in item
                            for item in check['warnings']))


class PowerRecheckTests(TestCase):
    def verify_limits(self, readings, *, ac=False, mode=6, before=65, supplies=None,
                      profiles=None, width=8, delays=()):
        base = dict(_baseline(mode=mode), ac_online=ac,
                    nvml=before if isinstance(before, dict) else _nvml(before))
        nvml = [item if isinstance(item, (dict, Exception)) else _nvml(item) for item in readings]
        with patch.object(gpu_performance, 'read_profile',
                          side_effect=profiles or [_profile(mode)] * len(readings)), \
                patch.object(gpu_performance, 'ac_online',
                             side_effect=supplies or [ac] * len(readings)), \
                patch.object(gpu_performance, 'read_pnp_link', return_value=_pnp()) as pnp, \
                patch.object(gpu_performance, '_link_telemetry', return_value=_telemetry(width=width)) as link, \
                patch.object(gpu_performance, 'read_nvml_power', side_effect=nvml) as reader, \
                patch.object(gpu_performance.time, 'sleep') as sleep:
            check = gpu_performance.verify({'performance_baseline': base}, instance='GPU')
        self.assertEqual([item.args[0] for item in sleep.call_args_list], list(delays))
        pnp.assert_called_once_with('GPU')
        link.assert_called_once()
        self.assertEqual([item.args for item in reader.call_args_list], [('GPU',)] * len(readings))
        samples = check['power']['samples']
        self.assertEqual(len(samples), len(readings))
        self.assertTrue(all(sample['time_utc'] for sample in samples))
        self.assertEqual(check['after']['time_utc'], samples[-1]['time_utc'])
        if isinstance(nvml[-1], Exception):
            self.assertEqual(check['after']['nvml']['error'], str(nvml[-1]))
        else:
            self.assertEqual(check['after']['nvml'], nvml[-1])
        self.assertIs(check['baseline'], base)
        json.dumps(check, allow_nan=False)
        return check

    def test_dc_drop_recovers_after_two_consecutive_good_samples(self):
        check = self.verify_limits([50, 65, 65], delays=(1, 2))
        power = check['power']
        self.assertTrue(check['ok'], check['warnings'])
        self.assertEqual(power['status'], 'recovered')
        self.assertEqual(power['threshold_w'], 58.5)
        self.assertEqual(power['baseline']['limit_w'], 65)
        self.assertEqual([row['limit_w'] for row in power['samples']], [50, 65, 65])
        self.assertEqual([row['status'] for row in power['samples']], ['low', 'ok', 'ok'])
        self.assertEqual(power['limit_w'], 65)
        self.assertEqual(check['warnings'], [])
        self.assertIsNone(check['headline'])

    def test_dc_persistent_drop_is_reported_after_bounded_wait(self):
        check = self.verify_limits([50] * 5, delays=(1, 2, 4, 4))
        self.assertFalse(check['ok'])
        self.assertIs(check['power']['ok'], False)
        self.assertEqual(check['power']['status'], 'persistent_low')
        self.assertIn('持续偏低', check['headline'])
        self.assertIn('65 W', check['headline'])
        self.assertIn('50 W', check['headline'])

    def test_ac_dynamic_limit_above_floor_is_still_rechecked(self):
        check = self.verify_limits([135, 160, 135, 144, 160], ac=True, mode=2, before=160,
                                   delays=(1, 2, 4, 4))
        self.assertEqual(check['power']['status'], 'recovered')
        self.assertEqual(check['power']['threshold_w'], 144)
        self.assertEqual(check['power']['expected_min_w'], 125)
        self.assertTrue(check['power']['ok'])

    def test_ac_floor_can_trigger_even_when_drop_is_under_ten_percent(self):
        check = self.verify_limits([120, 126, 130], ac=True, mode=2, before=130, delays=(1, 2))
        self.assertEqual(check['power']['threshold_w'], 125)
        self.assertEqual(check['power']['status'], 'recovered')

    def test_last_good_reading_alone_cannot_confirm_recovery(self):
        check = self.verify_limits([50, 65, 50, 50, 65], delays=(1, 2, 4, 4))
        self.assertEqual(check['power']['status'], 'unstable')
        self.assertIsNone(check['power']['ok'])
        self.assertFalse(check['ok'])
        self.assertIn('未连续两次达标', check['headline'])

    def test_interrupted_rechecks_do_not_claim_recovery(self):
        for reason, last, options in [
                ('供电', 65, {'supplies': [False, False, True]}),
                ('供电', 65, {'supplies': [False, False, None]}),
                ('档位', 65, {'profiles': [_profile(6), _profile(6), _profile(5)]}),
                ('档位', 65, {'profiles': [_profile(6), _profile(6), {'available': False}]}),
                ('读数类型', _nvml(None, current_limit_w=65), {}),
                ('device lost', OSError('device lost'), {}),
                ('driver unavailable', {'available': False, 'error': 'driver unavailable'}, {}),
                ('有效功率上限', _nvml(None), {})]:
            with self.subTest(reason=reason, options=options):
                check = self.verify_limits([50, 65, last], delays=(1, 2), **options)
                self.assertFalse(check['ok'])
                self.assertIsNone(check['power']['ok'])
                self.assertEqual(check['power']['status'], 'interrupted')
                self.assertIn(reason, check['power']['note'])
                if options.get('profiles') and options['profiles'][-1].get('available'):
                    self.assertIn('性能档位', check['headline'])

    def test_no_relative_comparison_when_initial_sample_is_incompatible(self):
        for reading, options in [
                (50, {'supplies': [True]}),
                (50, {'profiles': [_profile(5)]}),
                (50, {'profiles': [{'available': False}]}),
                (_nvml(None, current_limit_w=50), {}),
                (50, {'before': _nvml(None, current_limit_w=65)})]:
            with self.subTest(reading=reading, options=options):
                check = self.verify_limits([reading], **options)
                self.assertEqual(check['power']['status'], 'unverified')
                self.assertIsNone(check['power']['ok'])
                self.assertIsNone(check['power']['threshold_w'])

    def test_current_limit_only_is_compared_with_current_limit_only(self):
        def current(value):
            return _nvml(None, current_limit_w=value)
        check = self.verify_limits([current(50), current(65), current(65)],
                                   before=current(65), delays=(1, 2))
        self.assertEqual(check['power']['status'], 'recovered')
        self.assertEqual(check['power']['limit_source'], 'current')

    def test_power_recheck_preserves_link_fault_and_headline(self):
        for values, result in [([50, 65, 65], 'recovered'), ([50] * 5, 'persistent_low')]:
            with self.subTest(result=result):
                check = self.verify_limits(values, width=1, delays=(1, 2, 4, 4)[:len(values) - 1])
                self.assertEqual(check['power']['status'], result)
                self.assertFalse(check['ok'])
                self.assertTrue(check['degraded'])
                self.assertIn('x1', check['headline'])


class ReaderInjectionTests(TestCase):
    def test_verify_reads_post_restore_and_keeps_baseline(self):
        record = {
            'root_instance': r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\ROOT',
            'performance_baseline': _baseline(width=8),
        }
        instance = r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\GPU'
        telemetry = _telemetry(width=1)
        order = []
        with patch.object(gpu_performance, '_link_telemetry',
                          side_effect=lambda **kw: order.append('gpp9') or telemetry) as link, \
                patch.object(gpu_performance, 'read_profile', return_value=_profile()), \
                patch.object(gpu_performance, 'ac_online', return_value=True), \
                patch.object(gpu_performance, 'read_pnp_link',
                             side_effect=lambda *a: order.append('pnp') or _pnp(width=1)), \
                patch.object(gpu_performance, 'read_nvml_power',
                             side_effect=lambda *a: order.append('nvml') or _nvml(width=1)) as nvml:
            check = gpu_performance.verify(record, instance=instance)
        link.assert_called_once_with(identity=None, root_instance=record['root_instance'])
        nvml.assert_called_once_with(instance)
        self.assertEqual(order, ['pnp', 'nvml', 'gpp9'])
        self.assertIs(check['baseline'], record['performance_baseline'])
        self.assertFalse(check['ok'])
        self.assertTrue(check['degraded'])
        self.assertEqual(check['after']['observed_width'], 1)
        self.assertEqual(check['after']['gpp9']['width'], 1)
        self.assertIn('x1', check['headline'])

    def test_verify_uses_gpp9_width_when_driver_cache_is_stale(self):
        record = {'root_instance': r'PCI\VEN_1022&DEV_150B\ROOT',
                  'performance_baseline': _baseline(width=8)}
        with patch.object(gpu_performance, '_link_telemetry', return_value=_telemetry(width=8)), \
                patch.object(gpu_performance, 'read_profile', return_value=_profile()), \
                patch.object(gpu_performance, 'ac_online', return_value=True), \
                patch.object(gpu_performance, 'read_pnp_link', return_value=_pnp(width=1)), \
                patch.object(gpu_performance, 'read_nvml_power', return_value=_nvml(width=1)):
            check = gpu_performance.verify(record, instance='PCI\\GPU')
        self.assertTrue(check['ok'], check['warnings'])
        self.assertFalse(check['degraded'])
        self.assertEqual(check['after']['observed_width'], 8)
        self.assertEqual(check['after']['width_sources'],
                         {'gpp9': 8, 'windows_pnp': 1, 'nvml': 1})

    def test_verify_passes_explicit_telemetry_without_reopening_mapper(self):
        record = {'root_instance': r'PCI\VEN_1022&DEV_150B\ROOT',
                  'performance_baseline': _baseline(width=8)}
        with patch.object(gpu_performance, '_link_telemetry') as link, \
                patch.object(gpu_performance, 'read_profile', return_value=_profile()), \
                patch.object(gpu_performance, 'ac_online', return_value=True), \
                patch.object(gpu_performance, 'read_pnp_link', return_value=_pnp(width=8)), \
                patch.object(gpu_performance, 'read_nvml_power', return_value=_nvml(width=8)):
            check = gpu_performance.verify(record, instance='PCI\\GPU', telemetry=_telemetry(width=8))
        link.assert_not_called()
        self.assertTrue(check['ok'], check['warnings'])

    def test_capture_baseline_combines_profile_links_and_power(self):
        instance = r'PCI\VEN_10DE&DEV_2C58\GPU'
        with patch.object(gpu_performance, 'read_profile', return_value=_profile()), \
                patch.object(gpu_performance, 'ac_online', return_value=True), \
                patch.object(gpu_performance, 'read_pnp_link', return_value=_pnp(width=8)) as pnp, \
                patch.object(gpu_performance, 'read_nvml_power', return_value=_nvml(limit=134.76)) as nvml:
            base = gpu_performance.capture_baseline(telemetry=_telemetry(width=8), instance=instance)
        pnp.assert_called_once_with(instance)
        nvml.assert_called_once_with(instance)
        self.assertTrue(base['available'])
        self.assertEqual(base['profile']['mode'], 2)
        self.assertEqual(base['expected_width'], 8)
        self.assertEqual(base['observed_width'], 8)
        self.assertEqual(base['nvml']['enforced_limit_w'], 134.76)
        self.assertEqual(base['gpp9']['max_width'], 8)
        self.assertEqual(base['gpp9']['max_speed_code'], 4)

    def test_capture_baseline_wakes_gpu_before_gpp9(self):
        instance = r'PCI\VEN_10DE&DEV_2C58\GPU'
        identity = {'target_root_identity': 'CONFIRMED', 'target_root': []}
        order = []
        with patch.object(gpu_performance, 'read_profile', return_value=_profile()), \
                patch.object(gpu_performance, 'ac_online', return_value=True), \
                patch.object(gpu_performance, 'read_pnp_link',
                             side_effect=lambda *a: order.append('pnp') or _pnp(width=1)), \
                patch.object(gpu_performance, 'read_nvml_power',
                             side_effect=lambda *a: order.append('nvml') or _nvml(width=1)), \
                patch.object(gpu_performance, '_link_telemetry',
                             side_effect=lambda **kw: order.append('gpp9') or _telemetry(width=8)) as link:
            base = gpu_performance.capture_baseline(instance=instance, identity=identity)
        link.assert_called_once_with(identity=identity)
        self.assertEqual(order, ['pnp', 'nvml', 'gpp9'])
        self.assertEqual(base['observed_width'], 8)
        self.assertEqual(base['width_sources'], {'gpp9': 8, 'windows_pnp': 1, 'nvml': 1})

    def test_load_baseline_skips_resume_cut_for_same_op(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            older = path / '20261226T100000_aaaa_cut.json'
            newer = path / '20261226T101000_bbbb_cut.json'
            older.write_text(json.dumps({
                'operation': 'cut', 'op_id': 'A',
                'performance_baseline': _baseline(width=8),
            }), encoding='utf-8')
            newer.write_text(json.dumps({
                'operation': 'gpio-only-cut', 'op_id': 'A',
            }), encoding='utf-8')
            loaded = gpu_performance.load_baseline(newer, op_id='A', folder=path)
            self.assertEqual(loaded['observed_width'], 8)
            self.assertEqual(loaded['source_record'], str(older))
            self.assertIsNone(gpu_performance.load_baseline(newer, op_id='B', folder=path))


class LiveFormatTests(TestCase):
    def test_gpp9_summary_from_telemetry_is_json_safe(self):
        summary = gpu_performance._gpp9_summary(_telemetry(width=1, max_width=8, speed=2, max_speed=4))
        self.assertTrue(summary['available'])
        self.assertEqual(summary['width'], 1)
        self.assertEqual(summary['max_width'], 8)
        self.assertEqual(summary['speed_gen'], '2.0')
        self.assertEqual(summary['max_speed_gen'], '4.0')
        self.assertEqual(summary['ptof'], 1)
        json.dumps(summary, ensure_ascii=False)

import ctypes as C
from ctypes import wintypes as W
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import desktop_guard as guard


def fake_user(shell=11, tray=12, owners=None, hung=()):
    user = Mock(spec=['GetShellWindow', 'FindWindowW', 'GetWindowThreadProcessId',
                      'SendMessageTimeoutW'])
    user.GetShellWindow.return_value = shell
    user.FindWindowW.return_value = tray
    if owners is None:
        owners = {11: 100, 12: 100}

    def identify(hwnd, out):
        if hwnd not in owners:
            return 0
        C.cast(out, C.POINTER(W.DWORD))[0] = owners[hwnd]
        return 1

    user.GetWindowThreadProcessId.side_effect = identify
    user.SendMessageTimeoutW.side_effect = lambda hwnd, *params: int(hwnd not in hung)
    return user


def snapshot(**kwargs):
    with patch.object(guard, '_user32', return_value=fake_user(**kwargs)):
        return guard.shell_snapshot()


class ShellSnapshotTests(TestCase):
    def test_same_owner_and_both_responsive(self):
        user = fake_user()
        with patch.object(guard, '_user32', return_value=user):
            result = guard.shell_snapshot()
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertTrue(result['alive'])
        self.assertEqual((result['pid'], result['shell_pid'], result['tray_pid']), (100, 100, 100))
        user.FindWindowW.assert_called_once_with('Shell_TrayWnd', None)
        self.assertEqual(user.SendMessageTimeoutW.call_count, 2)
        for call in user.SendMessageTimeoutW.call_args_list:
            self.assertEqual(call.args[1:4], (0, 0, 0))
            self.assertLessEqual(call.args[5], 150)
            self.assertGreater(call.args[5], 0)

    def test_partial_or_mismatched_windows_are_not_a_healthy_shell(self):
        for kwargs in ({'shell': None}, {'tray': None}, {'owners': {11: 100, 12: 200}},
                       {'owners': {}}, {'owners': {11: 0, 12: 0}}):
            with self.subTest(kwargs=kwargs):
                result = snapshot(**kwargs)
                self.assertFalse(result['alive'])
                self.assertEqual(result['pid'], 0)
                self.assertFalse(guard._missing(result))

    def test_timeout_preserves_owner_evidence(self):
        result = snapshot(hung={12})
        self.assertFalse(result['alive'])
        self.assertEqual(result['pid'], 100)
        self.assertTrue(result['shell_responding'])
        self.assertFalse(result['tray_responding'])

    def test_failed_probe_does_not_imply_exit(self):
        with patch.object(guard, '_user32', side_effect=OSError('unavailable')):
            result = guard.shell_snapshot()
        self.assertFalse(result['alive'])
        self.assertFalse(guard._missing(result))
        self.assertIn('unavailable', result['error'])


class DesktopGuardTests(TestCase):
    def setUp(self):
        self.ok = snapshot()
        self.gone = snapshot(shell=None, tray=None)
        self.launch = self.enterContext(patch.object(guard, '_launch_explorer', return_value=True))
        self.probe = self.enterContext(patch.object(guard, 'shell_snapshot'))
        self.sleep = Mock()

    def test_healthy_path_is_immediate_and_propagates_switch_failure(self):
        self.probe.return_value = self.ok
        with self.assertRaisesRegex(RuntimeError, 'switch failed'):
            with guard.guard_desktop(self.sleep) as state:
                raise RuntimeError('switch failed')
        self.assertTrue(state['same_pid'])
        self.assertEqual(state['before'], state['after'])
        self.sleep.assert_not_called()
        self.launch.assert_not_called()

    def test_never_launch_without_initial_shell(self):
        self.probe.return_value = self.gone
        with guard.guard_desktop(self.sleep) as state:
            pass
        self.assertFalse(state['had_shell'])
        self.assertFalse(state['alive'])
        self.launch.assert_not_called()

    def test_partial_timeout_and_query_error_never_trigger_launch(self):
        for after in ({**self.gone, 'shell_present': True}, {**self.gone, 'tray_present': True},
                      {**self.gone, 'error': 'failed'}, {**self.ok, 'alive': False}):
            self.probe.side_effect = [self.ok] + [after] * 5
            with guard.guard_desktop(self.sleep) as state:
                pass
            self.assertFalse(state['alive'])
            self.launch.assert_not_called()

    def test_recovery_by_windows_during_grace_period(self):
        self.probe.side_effect = [self.ok, self.gone, self.ok]
        with guard.guard_desktop(self.sleep) as state:
            pass
        self.assertTrue(state['alive'])
        self.launch.assert_not_called()

    def test_confirmed_loss_attempts_one_recovery_and_checks_new_owner(self):
        restored = {**self.ok, 'pid': 200, 'shell_pid': 200, 'tray_pid': 200}
        self.probe.side_effect = [self.ok] + [self.gone] * 6 + [restored]
        with guard.guard_desktop(self.sleep) as state:
            pass
        self.launch.assert_called_once_with()
        self.assertTrue(state['relaunched'])
        self.assertTrue(state['alive'])
        self.assertFalse(state['same_pid'])
        self.assertEqual(state['after'], restored)

    def test_launch_success_alone_does_not_mean_shell_recovered(self):
        self.probe.side_effect = [self.ok] + [self.gone] * 30
        with guard.guard_desktop(self.sleep) as state:
            pass
        self.launch.assert_called_once_with()
        self.assertTrue(state['relaunched'])
        self.assertFalse(state['alive'])

    def test_launch_error_preserves_original_failure(self):
        self.launch.side_effect = OSError('launch failed')
        self.probe.side_effect = [self.ok] + [self.gone] * 5
        with self.assertRaisesRegex(RuntimeError, 'switch failed'):
            with guard.guard_desktop(self.sleep) as state:
                raise RuntimeError('switch failed')
        self.assertIn('launch failed', state['relaunch_error'])
        self.assertFalse(state['alive'])

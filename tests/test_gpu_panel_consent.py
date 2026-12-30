"""Offline tests for both Tk panels' shared GPU shutdown consent dialog."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import gpu_panel


def plan_for(items, selected):
    return SimpleNamespace(
        items=items,
        normal_choices=lambda: dict(close_ids=list(selected), force_ids=[], restart_ids=[]))


class GpuPanelConsentTests(TestCase):
    @patch.object(gpu_panel.messagebox, 'askyesno', return_value=False)
    def test_arbitrary_app_defaults_to_no(self, ask):
        app = dict(id='app:42', name='任意编辑器.exe', pid=42, kind='app', can_force=True)
        window = object()
        choices = gpu_panel.confirm_gpu_choices(plan_for([app], ['app:42']), window)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs['default'], 'no')
        self.assertIs(ask.call_args.kwargs['parent'], window)
        prompt = ask.call_args.args[1]
        for text in ('任意编辑器.exe', 'PID 42', '未保存的数据丢失'):
            self.assertIn(text, prompt)
        self.assertEqual(choices, dict(close_ids=['app:42'], force_ids=[], restart_ids=[]))

    @patch.object(gpu_panel.messagebox, 'askyesno', return_value=True)
    def test_skips_service_denied_and_unselected_items(self, ask):
        items = [
            dict(id='svc:test', kind='service', can_force=True),
            dict(id='app:10', kind='app', can_force=False),
            dict(id='app:20', kind='app'),
            dict(id='app:30', kind='app', can_force=True),
        ]
        plan = plan_for(items, ['svc:test', 'app:10', 'app:20'])
        self.assertEqual(gpu_panel.confirm_gpu_choices(plan, object())['force_ids'], [])
        ask.assert_not_called()

    @patch.object(gpu_panel.messagebox, 'askyesno', side_effect=[False, True])
    def test_only_explicitly_approved_pid_is_authorized(self, ask):
        apps = [dict(id=f'app:{pid}', name='tool.exe', pid=pid, kind='app', can_force=True)
                for pid in (10, 20)]
        plan = plan_for(apps, ['app:10', 'app:20'])
        choices = gpu_panel.confirm_gpu_choices(plan, object())
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(choices['close_ids'], ['app:10', 'app:20'])
        self.assertEqual(choices['force_ids'], ['app:20'])

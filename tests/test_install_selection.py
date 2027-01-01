"""Offline checks for the Vagus single-instance entry point."""
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app_instance


class InstallSelection(unittest.TestCase):
    def launch(self, owner=None, arguments=(), first=False):
        main, user, activate = Mock(), Mock(), Mock(return_value=True)
        self.enterContext(patch.dict(sys.modules, {
            'desktop_presence': SimpleNamespace(activate_existing=activate),
        }))
        lock = self.enterContext(patch.object(app_instance, 'single_instance',
                                              return_value=nullcontext(first)))
        self.enterContext(patch.object(app_instance, '_tray_executable', return_value=owner))
        self.enterContext(patch.object(app_instance.C, 'WinDLL', return_value=user))
        self.enterContext(patch.object(sys, 'executable', 'D:/Vagus/Vagus.exe'))
        self.enterContext(patch.object(sys, 'argv', ['Vagus.exe', *arguments]))
        app_instance.run(main)
        self.assertEqual(lock.call_args.kwargs['wait_seconds'] > 0, '--restart' in arguments)
        return main.called, user.MessageBoxW.called, activate.called

    def test_other_install_warns_without_activating_it(self):
        self.assertEqual(self.launch(Path('D:/Other/Vagus.exe')), (False, True, False))

    def test_same_install_activates_existing_core(self):
        self.assertEqual(self.launch(Path('D:/Vagus/Vagus.exe')), (False, False, True))

    def test_unavailable_owner_keeps_activation_fallback(self):
        self.assertEqual(self.launch(), (False, False, True))

    def test_duplicate_logon_stays_silent(self):
        self.assertEqual(self.launch(Path('D:/Other/Vagus.exe'), ['--autostart']),
                         (False, False, False))

    def test_restart_waits_and_runs_once(self):
        self.assertEqual(self.launch(arguments=['--restart'], first=True), (True, False, False))

    def test_logon_runs_once(self):
        self.assertEqual(self.launch(arguments=['--autostart'], first=True), (True, False, False))

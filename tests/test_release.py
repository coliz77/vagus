"""Offline packaging checks with disposable fixtures only."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import build_release


class DistributionTests(TestCase):
    def test_release_includes_mit_license(self):
        self.assertIn('LICENSE', build_release.FILES)
        self.assertIn('MIT License', (build_release.ROOT / 'LICENSE').read_text(encoding='utf-8'))

    def test_only_production_cpu_modules_are_shipped_for_pawnio(self):
        assets = {Path(name).name for name in build_release.FILES
                  if name.startswith('dependencies/PawnIO/')}
        self.assertEqual({name for name in assets if name.endswith('.bin')},
                         {'AMDFamily17.bin', 'RyzenSMU.bin'})
        self.assertFalse(any('gpio' in name.lower() for name in assets))
        self.assertFalse(any(name.startswith('pawnio_') for name in build_release.FILES))


class ReleaseTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / 'Vagus.exe').write_bytes(b'MZlauncher' + build_release._BUNDLED_LAUNCHER_MARKER)
        (self.root / 'gpio_signed.py').write_bytes(b'# source')
        self.enterContext(patch.object(build_release, 'FILES', ('Vagus.exe', 'gpio_signed.py')))

    def test_release_ignores_unlisted_drivers_and_local_state(self):
        for name in ('inpoutx64.sys', 'InpOut32.dll', 'InstallInpOut.exe',
                     'ui_preferences.json', 'desktop_state.json', 'other.py'):
            (self.root / name).write_bytes(b'private')
        with ZipFile(build_release.build(self.root)) as archive:
            self.assertEqual(archive.namelist(), ['Vagus.exe', 'gpio_signed.py'])
            self.assertIsNone(archive.testzip())

    def test_driver_cannot_be_added_even_by_mistake(self):
        for name in ('extra.sys', 'InpOut32.dll', 'install-inpout.exe'):
            (self.root / name).write_bytes(b'driver')
            with self.subTest(name=name), patch.object(build_release, 'FILES', (name,)), \
                    self.assertRaises(ValueError):
                build_release.build(self.root)

    def test_renamed_driver_cannot_overwrite_last_good_release(self):
        archive = build_release.build(self.root)
        original = archive.read_bytes()
        driver = b'MZfake-driver'
        (self.root / 'Vagus.exe').write_bytes(driver)
        with patch.object(build_release, 'INPOUT_SHA256', {sha256(driver).hexdigest().upper()}), \
                self.assertRaisesRegex(ValueError, 'InpOut'):
            build_release.build(self.root)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(list(archive.parent.iterdir()), [archive])

    def test_installer_must_match_pinned_pawnio_hash(self):
        name = 'dependencies/PawnIO/PawnIO_setup_2.2.0.exe'
        (self.root / name).parent.mkdir(parents=True)
        (self.root / name).write_bytes(b'MZchanged')
        with patch.object(build_release, 'FILES', (name,)), self.assertRaisesRegex(ValueError, 'SHA-256'):
            build_release.build(self.root)


class StandaloneReleaseTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / 'Vagus.exe').write_bytes(b'MZlauncher' + build_release._BUNDLED_LAUNCHER_MARKER)
        (self.root / 'gpio_signed.py').write_bytes(b'# source')
        self.py_home = self.root / 'py_fixture'
        (self.py_home / 'DLLs').mkdir(parents=True)
        (self.py_home / 'Lib' / 'test').mkdir(parents=True)
        (self.py_home / 'tcl' / 'tcl8.6' / 'demos').mkdir(parents=True)
        (self.py_home / 'python.exe').write_bytes(b'MZpyexe')
        (self.py_home / 'python312.dll').write_bytes(b'MZpydll')
        (self.py_home / 'DLLs' / '_ctypes.pyd').write_bytes(b'MZpyd')
        (self.py_home / 'DLLs' / '_testcapi.pyd').write_bytes(b'MZtest')
        (self.py_home / 'Lib' / 'json.py').write_text('# stdlib\n', encoding='utf-8')
        (self.py_home / 'Lib' / 'test' / 'bad.py').write_text('# skip\n', encoding='utf-8')
        (self.py_home / 'tcl' / 'tcl8.6' / 'init.tcl').write_text('# tcl\n', encoding='utf-8')
        (self.py_home / 'tcl' / 'tcl8.6' / 'demos' / 'demo.tcl').write_text('# skip\n', encoding='utf-8')
        self.sp = self.root / 'sp_fixture'
        (self.sp / 'psutil').mkdir(parents=True)
        (self.sp / 'psutil' / '__init__.py').write_text('# psutil\n', encoding='utf-8')
        (self.sp / 'clr.py').write_text('# clr\n', encoding='utf-8')
        (self.sp / 'psutil-7.0.dist-info').mkdir()
        (self.sp / 'psutil-7.0.dist-info' / 'METADATA').write_text('Name: psutil\n', encoding='utf-8')
        self.enterContext(patch.object(build_release, 'FILES', ('Vagus.exe', 'gpio_signed.py')))

    def test_standalone_bundles_filtered_python_and_staged_launcher(self):
        staged = self.root / 'staged_vagus.exe'
        staged_bytes = b'MZstaged' + build_release._BUNDLED_LAUNCHER_MARKER
        staged.write_bytes(staged_bytes)
        out = build_release.build_standalone(
            self.root, launcher_exe=staged, python_home=self.py_home, site_packages=self.sp)
        with ZipFile(out) as archive:
            names = set(archive.namelist())
            self.assertEqual(archive.read('Vagus.exe'), staged_bytes)
            self.assertIn('python/python312.dll', names)
            self.assertIn('python/python.exe', names)
            self.assertIn('python/DLLs/_ctypes.pyd', names)
            self.assertIn('python/Lib/json.py', names)
            self.assertIn('python/tcl/tcl8.6/init.tcl', names)
            self.assertIn('python/Lib/site-packages/psutil/__init__.py', names)
            self.assertIn('python/Lib/site-packages/clr.py', names)
            self.assertIn('python/Lib/site-packages/psutil-7.0.dist-info/METADATA', names)
            self.assertNotIn('python/DLLs/_testcapi.pyd', names)
            self.assertNotIn('python/Lib/test/bad.py', names)
            self.assertNotIn('python/tcl/tcl8.6/demos/demo.tcl', names)
            self.assertIsNone(archive.testzip())

    def test_standalone_rejects_drivers_and_unexpected_exe_inside_python(self):
        (self.py_home / 'DLLs' / 'evil.sys').write_bytes(b'sys')
        with self.assertRaises(ValueError):
            build_release.build_standalone(self.root, python_home=self.py_home, site_packages=self.sp)
        (self.py_home / 'DLLs' / 'evil.sys').unlink()

        (self.sp / 'psutil' / 'helper.exe').write_bytes(b'MZunexpected')
        with self.assertRaisesRegex(ValueError, '可执行文件'):
            build_release.build_standalone(self.root, python_home=self.py_home, site_packages=self.sp)
        (self.sp / 'psutil' / 'helper.exe').unlink()

        bad_dll = b'MZfake-inpout'
        (self.py_home / 'DLLs' / 'renamed.dll').write_bytes(bad_dll)
        with patch.object(build_release, 'INPOUT_SHA256', {sha256(bad_dll).hexdigest().upper()}), \
                self.assertRaisesRegex(ValueError, 'InpOut'):
            build_release.build_standalone(self.root, python_home=self.py_home, site_packages=self.sp)

    def test_standalone_rejects_stale_launcher_without_bundled_python_support(self):
        (self.root / 'Vagus.exe').write_bytes(b'MZstale-launcher')
        with self.assertRaisesRegex(ValueError, 'PYTHONHOME|内置便携'):
            build_release.build_standalone(self.root, python_home=self.py_home, site_packages=self.sp)

    def test_write_checksums_generates_sorted_sha256sums(self):
        z1 = build_release.build(self.root)
        z2 = build_release.build_standalone(self.root, python_home=self.py_home, site_packages=self.sp)
        sums = build_release.write_checksums(self.root, [z2, z1])
        self.assertEqual(sums.name, 'SHA256SUMS.txt')
        lines = sums.read_text(encoding='utf-8').splitlines()
        self.assertEqual(
            lines,
            [
                f'{sha256(z2.read_bytes()).hexdigest()}  {z2.name}',
                f'{sha256(z1.read_bytes()).hexdigest()}  {z1.name}',
            ],
        )

"""Unit and coverage tests for CN/EN localization (tray, HUD, prefs, and web/i18n.js)."""
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import yaml

import build_release
import desktop_presence as dp
import webview_app as web

ROOT = Path(__file__).resolve().parents[1]
CJK_RE = re.compile(r'[\u4e00-\u9fff]')


class _HtmlChineseExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.texts = set()
        self.attrs = set()

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ('title', 'aria-label', 'placeholder') and v and CJK_RE.search(v):
                self.attrs.add(v.strip())

    def handle_data(self, data):
        text = ' '.join(data.split())
        if text and CJK_RE.search(text):
            self.texts.add(text)


class I18nBackendTests(TestCase):
    def test_tray_menu_ids_identical_and_english_has_no_cjk(self):
        zh_keys = [c[0] for c in dp.COMMANDS if c]
        en_keys = [c[0] for c in dp.COMMANDS_EN if c]
        self.assertEqual(zh_keys, en_keys)
        self.assertEqual(
            [c[0] for c in dp.MENU_GROUPS['device_modes']],
            [c[0] for c in dp.MENU_GROUPS_EN['device_modes']],
        )

        class FakeUser:
            def __init__(self):
                self.items = []

            def CreatePopupMenu(self):
                return 999

            def AppendMenuW(self, handle, flags, cmd_id, label):
                self.items.append((handle, flags, cmd_id, label))
                return 1

            def DestroyMenu(self, handle):
                return 1

        u_zh, u_en = FakeUser(), FakeUser()
        dp.append_tray_menu(u_zh, 1, {}, {}, lang='zh')
        dp.append_tray_menu(u_en, 1, {}, {}, lang='en')

        self.assertEqual(len(u_zh.items), len(u_en.items))
        self.assertEqual([x[2] for x in u_zh.items], [x[2] for x in u_en.items])
        for _, _, _, label in u_en.items:
            if label is not None:
                self.assertIsNone(CJK_RE.search(label), f'Unexpected CJK in EN tray label: {label!r}')

    def test_webview_language_resolution_and_save_prefs_propagation(self):
        ctrl = object.__new__(web._AppController)
        ctrl._lock = __import__('threading').RLock()
        ctrl._exit_requested = False
        ctrl.tray = Mock(available=True)
        ctrl.hud = Mock()
        ctrl.main_win = None
        ctrl._sync_sampling = Mock()
        ctrl._resolved_dark = Mock(return_value=True)

        with TemporaryDirectory() as tmp:
            prefs_path = Path(tmp) / 'ui_preferences.json'
            with patch.object(web, 'PREFS_PATH', prefs_path), \
                    patch.object(web, '_system_language', return_value='en'):
                ctrl.prefs = {'appearance': 'dark', 'language': 'auto', 'close_to_tray': True}
                self.assertEqual(ctrl._resolved_lang(), 'en')

                res = ctrl.save_prefs({'language': 'zh'})
                self.assertTrue(res['ok'])
                self.assertEqual(res['lang'], 'zh')
                ctrl.tray.set_language.assert_called_with('zh')
                ctrl.hud.set_language.assert_called_with('zh')
                saved = json.loads(prefs_path.read_text(encoding='utf-8'))
                self.assertEqual(saved['language'], 'zh')

                # Invalid language value is ignored
                res2 = ctrl.save_prefs({'language': 'fr'})
                self.assertTrue(res2['ok'])
                self.assertEqual(ctrl.prefs['language'], 'zh')

                res3 = ctrl.save_prefs({'language': 'auto'})
                self.assertEqual(res3['lang'], 'en')
                ctrl.tray.set_language.assert_called_with('en')
                ctrl.hud.set_language.assert_called_with('en')

    def test_monitor_float_metrics_and_language_switch(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        root.withdraw()
        try:
            hud = dp.MonitorFloat(
                root, lambda: None, lambda: None,
                prefs={'style': 'card', 'alpha': 0.88, 'font_size': 9},
                lang='en',
            )
            self.assertEqual(hud.window.title(), 'Vagus Monitor HUD')
            m_en = hud._metrics({
                'ac_online': False, 'charging': False, 'whole_system_discharge_mw': 12500,
                'remaining_capacity_mwh': 45000, 'max_capacity_mwh': 90000,
                'monitor': {'cpu': {'state': 'active', 'temperature_c': 55, 'power_w': 12},
                            'gpu': {'state': 'disabled'}, 'ram': {'percent': 48}},
            })
            self.assertEqual(m_en['gpu_str'], 'Off')
            self.assertEqual(m_en['pwr_label'], 'Bat')

            hud.set_language('zh')
            self.assertEqual(hud.window.title(), 'Vagus 监控浮窗')
            m_zh = hud._metrics({
                'ac_online': False, 'charging': False, 'whole_system_discharge_mw': 12500,
                'remaining_capacity_mwh': 45000, 'max_capacity_mwh': 90000,
                'monitor': {'cpu': {'state': 'active', 'temperature_c': 55, 'power_w': 12},
                            'gpu': {'state': 'disabled'}, 'ram': {'percent': 48}},
            })
            self.assertEqual(m_zh['gpu_str'], '已关')
            self.assertEqual(m_zh['pwr_label'], '电池')
            hud.close()
        finally:
            try:
                root.destroy()
            except Exception:
                pass


class I18nFrontendAndDocsTests(TestCase):
    def test_live_english_and_chinese_in_edge(self):
        # Use an isolated local page. Only the test fixture supplies the API.
        edge = shutil.which('msedge') or next((
            candidate for env in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA')
            if (base := os.getenv(env))
            and (candidate := Path(base) / 'Microsoft/Edge/Application/msedge.exe').is_file()
        ), None)
        if not edge:
            self.skipTest('Microsoft Edge unavailable')
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            work = Path(tmp)
            page = work / 'index.html'
            for name in ('i18n.js', 'app.js', 'styles.css'):
                shutil.copyfile(ROOT / 'web' / name, work / name)
            shutil.copyfile(ROOT / 'tests/i18n_browser.js', work / 'fixture.js')
            source = (ROOT / 'web/index.html').read_text(encoding='utf-8')
            page.write_text(source.replace('</body>', '<script src="fixture.js"></script></body>'),
                            encoding='utf-8')
            result = subprocess.run([
                str(edge), '--headless=new', '--disable-gpu', '--no-first-run',
                '--no-default-browser-check', '--disable-background-networking', '--disable-extensions',
                f'--user-data-dir={work / "profile"}', '--dump-dom', page.as_uri(),
            ], capture_output=True, timeout=30, check=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            body = result.stdout.decode('utf-8').partition('<body>')[2].partition('</body>')[0]
            self.assertEqual(unescape(body).strip()[:1500], '[]')

    def test_all_index_html_chinese_labels_covered_by_i18n_js(self):
        html = (ROOT / 'web' / 'index.html').read_text(encoding='utf-8')
        i18n_src = (ROOT / 'web' / 'i18n.js').read_text(encoding='utf-8')

        parser = _HtmlChineseExtractor()
        parser.feed(html)
        all_zh = parser.texts | parser.attrs
        self.assertGreater(len(all_zh), 150)

        # Extract all single-quoted keys from EXACT block in web/i18n.js
        m = re.search(r'const\s+EXACT\s*=\s*\{([\s\S]*?)\n\s*\};', i18n_src)
        self.assertIsNotNone(m)
        keys = set(re.findall(r"^\s*'([^']+)'\s*:", m.group(1), re.MULTILINE))
        missing = sorted(s for s in all_zh if s not in keys)
        self.assertEqual(missing, [], f'Untranslated index.html strings in web/i18n.js: {missing}')

        self.assertIn('<script src="i18n.js"></script>', html)
        self.assertIn('id="lang-seg"', html)

    def test_release_includes_bilingual_files_and_valid_issue_templates(self):
        for rel in ('LICENSE', 'README.md', 'README.zh-CN.md', 'web/i18n.js'):
            self.assertIn(rel, build_release.FILES)
            self.assertTrue((ROOT / rel).is_file(), rel)

        for yname in ('config.yml', 'model-support-probe.yml', 'bug-report.yml'):
            data = yaml.safe_load((ROOT / '.github' / 'ISSUE_TEMPLATE' / yname).read_text(encoding='utf-8'))
            self.assertIsInstance(data, dict)
            if yname != 'config.yml':
                self.assertIn('body', data)
                self.assertIn('name', data)

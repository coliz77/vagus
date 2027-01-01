"""Route A WebView2 desktop host for Vagus Control Center.

Reuses all existing hardware/GPU/CPU/cooling-pad/cleanup/monitoring/tray
backends unchanged, with a native lightweight Tkinter MonitorFloat HUD.
Exposes a thin JSON-safe ``Api`` object to ``pywebview``.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import json
import ntpath
import os
from pathlib import Path
import queue
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / 'web'
PREFS_PATH = ROOT / 'ui_preferences.json'
HUD_STATE_PATH = ROOT / 'desktop_state.json'
ICON_PATH = ROOT / 'assets' / 'app.ico'
WEBVIEW_CACHE_DIR = ROOT / 'webview_cache'
RAZER_RUN_BACKUP = ROOT / 'service_backups' / 'razer_autorun.json'
RAZER_RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RAZER_RUN_TOKENS = ('razer', 'synapse', 'chroma', 'cortex', 'rzaction')

MODE_LABELS = {0: '平衡', 2: '性能', 3: '电池省电', 4: '自定义', 5: '静音', 6: '电池平衡', 7: 'HyperBoost'}
GPU_PLAN_TTL = 60.0
_LOG_LOCK = threading.Lock()
DISPLAY_CONFIRM_SECONDS = 15.0
WRITE_METHODS = frozenset({
    'save_prefs', 'set_autostart', 'toggle_hud', 'set_hud_pref', 'set_device_mode',
    'set_charge_limit', 'set_temp_charge', 'gpu_execute_off', 'gpu_restore',
    'gpu_cut_gpio_only', 'gpu_restore_services', 'restore_gpu_preferences',
    'apply_display_rate', 'keep_display_rate', 'revert_display_rate', 'set_brightness',
    'set_power_mode', 'set_blade_fans', 'set_blade_quiet', 'set_fan_owner',
    'set_blade_levels', 'set_kb_brightness', 'set_kb_effect', 'set_linked_brightness',
    'set_linked_lighting', 'stop_razer_suite', 'restore_razer_suite', 'blade_restore',
    'set_pad_fan', 'set_pad_curve', 'set_pad_brightness', 'set_pad_lighting', 'pad_restore',
    'apply_cpu_field', 'apply_cpu_preset', 'restore_cpu', 'apply_curve', 'reset_curve',
    'release_memory', 'stop_processes',
})


def _short_err(exc):
    text = str(exc or '未知错误').strip()
    return (text.splitlines()[0] if text else '未知错误')[:240]


def _json_safe(obj):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def _set_app_id(app_id='Vagus.ControlCenter'):
    """Assign explicit AppUserModelID so the taskbar groups under Vagus and uses app.ico."""
    if os.name != 'nt':
        return
    try:
        shell = C.WinDLL('shell32')
        shell.SetCurrentProcessExplicitAppUserModelID.argtypes = [W.LPCWSTR]
        shell.SetCurrentProcessExplicitAppUserModelID.restype = C.c_long
        shell.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


_ICON_HANDLES = None


def _apply_window_icon(window):
    """Explicitly send WM_SETICON (ICON_BIG + ICON_SMALL) so taskbar never falls back to Python."""
    global _ICON_HANDLES
    if os.name != 'nt' or window is None or not ICON_PATH.is_file():
        return
    hwnd = _window_hwnd(window)
    if not hwnd:
        return
    try:
        user = C.WinDLL('user32')
        user.GetSystemMetrics.argtypes = [C.c_int]
        user.GetSystemMetrics.restype = C.c_int
        user.LoadImageW.argtypes = [W.HINSTANCE, W.LPCWSTR, W.UINT, C.c_int, C.c_int, W.UINT]
        user.LoadImageW.restype = W.HICON
        user.SendMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        user.SendMessageW.restype = C.c_ssize_t
        if _ICON_HANDLES is None:
            big_sz = max(32, int(user.GetSystemMetrics(11) or 32))
            sm_sz = max(16, int(user.GetSystemMetrics(49) or 16))
            h_big = user.LoadImageW(None, str(ICON_PATH), 1, big_sz, big_sz, 0x0010)
            h_sm = user.LoadImageW(None, str(ICON_PATH), 1, sm_sz, sm_sz, 0x0010)
            _ICON_HANDLES = (h_big, h_sm)
        h_big, h_sm = _ICON_HANDLES
        if h_big:
            user.SendMessageW(hwnd, 0x0080, 1, h_big)  # WM_SETICON, ICON_BIG
        if h_sm:
            user.SendMessageW(hwnd, 0x0080, 0, h_sm)  # WM_SETICON, ICON_SMALL
    except Exception:
        pass


def _apply_dwm(window, dark=True, rounded=True):
    """Apply Win11 rounded corners and matching DWM titlebar to a pywebview window."""
    if os.name != 'nt' or window is None:
        return
    try:
        native = getattr(window, 'native', None)
        handle = int(native.Handle.ToInt64()) if native is not None else 0
        if not handle:
            return
        dwm = C.WinDLL('dwmapi')
        dwm.DwmSetWindowAttribute.argtypes = [W.HWND, W.DWORD, C.c_void_p, W.DWORD]
        dwm.DwmSetWindowAttribute.restype = C.c_long
        dv = C.c_int(1 if dark else 0)
        dwm.DwmSetWindowAttribute(handle, 20, C.byref(dv), C.sizeof(dv))
        if rounded:
            cv = C.c_int(2)  # DWMWCP_ROUND
            dwm.DwmSetWindowAttribute(handle, 33, C.byref(cv), C.sizeof(cv))
    except Exception:
        pass


def _window_hwnd(window):
    if os.name != 'nt' or window is None:
        return 0
    try:
        native = getattr(window, 'native', None)
        return int(native.Handle.ToInt64()) if native is not None else 0
    except Exception:
        return 0


def _validate_hud_pos(pos):
    if (isinstance(pos, (list, tuple)) and len(pos) == 2
            and all(isinstance(v, int) and abs(v) <= 100000 for v in pos)):
        return [int(pos[0]), int(pos[1])]
    return None


HUD_ALLOWED_PREF_KEYS = frozenset({
    'style', 'alpha', 'font_size', 'click_through', 'auto_passthrough',
    'show_cpu', 'show_gpu', 'show_ram', 'show_power',
})


def _sanitize_hud_pref(key, value):
    if key == 'style':
        return value if value in ('bar', 'card') else None
    if key == 'alpha':
        try:
            return max(0.4, min(1.0, round(float(value), 2)))
        except (TypeError, ValueError):
            return None
    if key == 'font_size':
        try:
            iv = int(value)
            return iv if iv in (8, 9, 10, 11, 12) else None
        except (TypeError, ValueError):
            return None
    if key in ('click_through', 'auto_passthrough', 'show_cpu', 'show_gpu', 'show_ram', 'show_power'):
        return bool(value)
    return None


class _NativeHudHost:
    """Dedicated lightweight Tk thread hosting desktop_presence.MonitorFloat."""

    def __init__(self, state_path=HUD_STATE_PATH, *, on_show_main=None, on_exit=None,
                 on_state_change=None, get_self_hwnds=None, lang='zh'):
        from desktop_presence import MonitorFloat
        self.state_path = Path(state_path)
        self._lang = 'en' if str(lang or '').strip().lower().startswith('en') else 'zh'
        self._on_show_main = on_show_main
        self._on_exit = on_exit
        self._on_state_change = on_state_change
        self._get_self_hwnds = get_self_hwnds or (lambda: set())

        saved = _load_json(self.state_path, {}).get('floating') or {}
        if not isinstance(saved, dict):
            saved = {}
        raw_prefs = saved.get('prefs') if isinstance(saved.get('prefs'), dict) else {}
        prefs = dict(MonitorFloat.DEFAULT_PREFS)
        for k, v in raw_prefs.items():
            if k in HUD_ALLOWED_PREF_KEYS:
                sv = _sanitize_hud_pref(k, v)
                if sv is not None:
                    prefs[k] = sv

        self._state_lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._visible = bool(saved.get('visible', False))
        self._position = _validate_hud_pos(saved.get('position'))
        self._prefs = prefs

        self._latest_lock = threading.Lock()
        self._latest_rec = None
        self._has_new_rec = False

        self._cmd_q = queue.Queue()
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._closing = False
        self._started = False
        self._thread = None
        self._float_hwnd = 0
        self._last_fs_check = 0.0

    @property
    def visible(self):
        with self._state_lock:
            return self._visible

    @property
    def hwnd(self):
        return self._float_hwnd

    def state_snapshot(self):
        with self._state_lock:
            return {
                'visible': self._visible,
                'position': list(self._position) if self._position else None,
                'prefs': dict(self._prefs),
            }

    def start(self):
        if self._started or self._closing:
            return
        self._started = True
        self._thread = threading.Thread(target=self._run, name='VagusHud', daemon=True)
        self._thread.start()
        self._ready.wait(2.0)

    def ensure_started(self):
        if self._closing:
            return False
        if not self._started:
            self.start()
        if self._closed.is_set():
            return False
        return bool(self._ready.is_set() and self._thread is not None and self._thread.is_alive())

    def _save_state(self, snapshot):
        with self._save_lock:
            data = _load_json(self.state_path, {})
            data['floating'] = {
                'visible': bool(snapshot['visible']),
                'position': snapshot['position'],
                'prefs': snapshot['prefs'],
            }
            _save_json(self.state_path, data)

    def _notify_state(self, snapshot):
        if self._on_state_change is not None and not self._closing:
            try:
                self._on_state_change(snapshot)
            except Exception:
                pass

    def toggle(self, show=None):
        with self._state_lock:
            want = (not self._visible) if show is None else bool(show)
            self._visible = want
            snap = {'visible': self._visible,
                    'position': list(self._position) if self._position else None,
                    'prefs': dict(self._prefs)}
        self._save_state(snap)
        if self._started:
            self._cmd_q.put(('set_visible', want))
        self._notify_state(snap)
        return snap

    def set_pref(self, key, value, persist=True):
        if key not in HUD_ALLOWED_PREF_KEYS:
            return self.state_snapshot()
        clean = _sanitize_hud_pref(key, value)
        if clean is None:
            return self.state_snapshot()
        with self._state_lock:
            self._prefs[key] = clean
            snap = {'visible': self._visible,
                    'position': list(self._position) if self._position else None,
                    'prefs': dict(self._prefs)}
        if persist:
            self._save_state(snap)
        if self._started:
            self._cmd_q.put(('set_pref', key, clean, bool(persist)))
        if persist:
            self._notify_state(snap)
        return snap

    def toggle_click_through(self):
        cur = bool(self.state_snapshot()['prefs'].get('click_through'))
        return self.set_pref('click_through', not cur, persist=True)

    def toggle_auto_passthrough(self):
        cur = bool(self.state_snapshot()['prefs'].get('auto_passthrough', True))
        return self.set_pref('auto_passthrough', not cur, persist=True)

    def set_language(self, lang):
        norm = 'en' if str(lang or '').strip().lower().startswith('en') else 'zh'
        with self._state_lock:
            self._lang = norm
        if self._started:
            self._cmd_q.put(('set_lang', norm))

    def render(self, record):
        if not self._started or self._closing or record is None:
            return
        with self._latest_lock:
            self._latest_rec = record
            self._has_new_rec = True

    def close(self):
        if self._closing:
            return
        self._closing = True
        if self._started:
            self._cmd_q.put(('close',))
            self._closed.wait(2.0)
        else:
            self._closed.set()

    def _run(self):
        import tkinter as tk
        import apple_theme
        from desktop_presence import (
            FULLSCREEN_CHECK_INTERVAL,
            MonitorFloat,
            _is_foreground_fullscreen,
            _root_hwnd,
        )

        root = None
        hud = None
        try:
            apple_theme.enable_dpi_awareness()
            root = tk.Tk()
            root.withdraw()

            init = self.state_snapshot()

            def on_float_changed():
                if hud is None or self._closing:
                    return
                pos = _validate_hud_pos(hud.position)
                snap = {
                    'visible': bool(hud.visible),
                    'position': pos,
                    'prefs': hud.export_prefs(),
                }
                with self._state_lock:
                    self._visible = snap['visible']
                    self._position = list(pos) if pos else None
                    self._prefs = dict(snap['prefs'])
                self._save_state(snap)
                self._notify_state(snap)

            hud = MonitorFloat(
                root,
                lambda: self._on_show_main and threading.Thread(target=self._on_show_main, daemon=True).start(),
                on_float_changed,
                init['position'],
                exit_app=(lambda: self._on_exit and threading.Thread(target=self._on_exit, daemon=True).start()) if self._on_exit else None,
                prefs=init['prefs'],
                lang=self._lang,
            )
            with self._latest_lock:
                if self._latest_rec is not None:
                    hud.render(self._latest_rec)
                    self._has_new_rec = False

            if init['visible']:
                hud.show()
                self._float_hwnd = _root_hwnd(hud.window) or 0
            self._ready.set()

            def update_passthrough(force=False):
                if os.name != 'nt' or hud is None or not hud.visible:
                    return
                if not hud.prefs.get('auto_passthrough', True):
                    hud.set_auto_click_through(False)
                    return
                now = time.monotonic()
                if not force and now - self._last_fs_check < FULLSCREEN_CHECK_INTERVAL:
                    return
                self._last_fs_check = now
                fh = _root_hwnd(hud.window) or 0
                self._float_hwnd = fh
                self_hwnds = {h for h in (self._get_self_hwnds() or ()) if h}
                if fh:
                    self_hwnds.add(fh)
                hud.set_auto_click_through(_is_foreground_fullscreen(fh, self_hwnds))

            def pump():
                if self._closing:
                    try:
                        if hud is not None:
                            hud.close()
                    finally:
                        try:
                            root.destroy()
                        except Exception:
                            pass
                    return
                for _ in range(64):
                    try:
                        cmd = self._cmd_q.get_nowait()
                    except queue.Empty:
                        break
                    kind = cmd[0]
                    if kind == 'close':
                        self._closing = True
                        try:
                            if hud is not None:
                                hud.close()
                        finally:
                            try:
                                root.destroy()
                            except Exception:
                                pass
                        return
                    elif kind == 'set_visible':
                        want = bool(cmd[1])
                        if want and not hud.visible:
                            with self._latest_lock:
                                if self._latest_rec is not None:
                                    hud.render(self._latest_rec)
                                    self._has_new_rec = False
                            hud.show()
                            self._float_hwnd = _root_hwnd(hud.window) or 0
                            update_passthrough(force=True)
                        elif not want and hud.visible:
                            hud.hide()
                    elif kind == 'set_pref':
                        _, k, v, persist = cmd
                        # Apply without re-invoking on_float_changed (already updated & notified by caller)
                        prev_cb = hud.changed
                        hud.changed = None
                        try:
                            hud.set_pref(k, v, persist=False)
                        finally:
                            hud.changed = prev_cb
                        if k == 'auto_passthrough':
                            if v:
                                update_passthrough(force=True)
                            else:
                                hud.set_auto_click_through(False)
                    elif kind == 'set_lang':
                        hud.set_language(cmd[1])

                rec = None
                with self._latest_lock:
                    if self._has_new_rec:
                        rec = self._latest_rec
                        self._has_new_rec = False
                if rec is not None and hud.visible:
                    hud.render(rec)
                update_passthrough(force=False)
                root.after(50, pump)

            root.after(50, pump)
            root.mainloop()
        except Exception:
            self._ready.set()
        finally:
            self._float_hwnd = 0
            hud = None
            root = None
            import gc
            gc.collect()
            self._ready.set()
            self._closed.set()


def _system_dark():
    try:
        import apple_theme
        return bool(apple_theme.system_prefers_dark())
    except Exception:
        return True


def _system_language():
    if os.name != 'nt':
        return 'zh'
    try:
        lang_id = int(C.WinDLL('kernel32', use_last_error=True).GetUserDefaultUILanguage())
        return 'zh' if (lang_id & 0x3FF) == 0x04 else 'en'
    except Exception:
        return 'zh'


def _load_json(path, default):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else dict(default)
    except (OSError, ValueError):
        return dict(default)


def _save_json(path, data):
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        tmp.replace(path)
    except OSError:
        pass


def _is_razer_run_entry(name, value):
    text = (str(name or '') + ' ' + str(value or '')).lower()
    return any(tok in text for tok in RAZER_RUN_TOKENS)


def _enum_os_error(exc):
    return isinstance(exc, FileNotFoundError) or getattr(exc, 'winerror', None) == 259


def _load_razer_run_backup(backup_path, reg):
    path = Path(backup_path)
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {'version': 1, 'entries': {}}
    except OSError as exc:
        raise ValueError(f'自启备份无法读取：{_short_err(exc)}') from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError('自启备份格式损坏。') from exc
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('entries'), dict):
        raise ValueError('自启备份格式不正确。')
    valid_types = (reg.REG_SZ, reg.REG_EXPAND_SZ)
    for name, meta in data['entries'].items():
        if (not isinstance(name, str) or not name or not isinstance(meta, dict)
                or set(meta) != {'value', 'type'} or not isinstance(meta.get('value'), str)
                or type(meta.get('type')) is not int or meta.get('type') not in valid_types):
            raise ValueError('自启备份内容不正确。')
    return data


def _read_razer_run_entries(*, winreg_mod=None, key=None, strict=False):
    if os.name != 'nt' and winreg_mod is None:
        return []
    reg = winreg_mod or __import__('winreg')
    entries, seen = [], set()
    try:
        handle_cm = key if key is not None else reg.OpenKey(
            reg.HKEY_CURRENT_USER, RAZER_RUN_KEY, 0, reg.KEY_QUERY_VALUE)
        with handle_cm as handle:
            idx = 0
            while True:
                try:
                    name, val, vtype = reg.EnumValue(handle, idx)
                except OSError as exc:
                    if _enum_os_error(exc):
                        break
                    raise
                idx += 1
                if vtype in (reg.REG_SZ, reg.REG_EXPAND_SZ) and _is_razer_run_entry(name, val):
                    folded = str(name).casefold()
                    if folded in seen:
                        continue
                    seen.add(folded)
                    entries.append({'name': str(name), 'value': str(val), 'type': int(vtype)})
    except OSError:
        if strict:
            raise
        return []
    return entries


def _backup_and_remove_razer_run(*, winreg_mod=None, backup_path=RAZER_RUN_BACKUP):
    if os.name != 'nt' and winreg_mod is None:
        return {'removed': [], 'conflicts': [], 'errors': []}
    import service_manager as sm
    reg = winreg_mod or __import__('winreg')
    with sm.LOCK:
        try:
            backup = _load_razer_run_backup(backup_path, reg)
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RAZER_RUN_KEY, 0,
                             reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE) as handle:
                entries = _read_razer_run_entries(winreg_mod=reg, key=handle, strict=True)
                if not entries:
                    return {'removed': [], 'conflicts': [], 'errors': [], 'backed_up': 0}
                saved = backup['entries']
                folded = {name.casefold(): name for name in saved}
                conflicts, eligible, additions = [], [], {}
                for item in entries:
                    existing = folded.get(item['name'].casefold())
                    if existing is None:
                        additions[item['name']] = {'value': item['value'], 'type': item['type']}
                        eligible.append(item)
                    elif saved[existing] == {'value': item['value'], 'type': item['type']}:
                        eligible.append(item)
                    else:
                        conflicts.append(item['name'])
                if additions:
                    saved.update(additions)
                    try:
                        sm._save(Path(backup_path), {'version': 1, 'entries': saved})
                    except OSError as exc:
                        return {'removed': [], 'conflicts': conflicts,
                                'errors': [f'自启备份写入失败：{_short_err(exc)}'],
                                'backed_up': 0}
                removed, errors = [], []
                for item in eligible:
                    name = item['name']
                    try:
                        try:
                            current, kind = reg.QueryValueEx(handle, name)
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            errors.append(f'{name}: {exc}')
                            continue
                        if str(current) != item['value'] or int(kind) != item['type']:
                            conflicts.append(name)
                            continue
                        try:
                            reg.DeleteValue(handle, name)
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            errors.append(f'{name}: {exc}')
                            continue
                        try:
                            reg.QueryValueEx(handle, name)
                        except FileNotFoundError:
                            removed.append(name)
                        except OSError as exc:
                            errors.append(f'{name}: 删除后无法核对：{exc}')
                        else:
                            errors.append(f'{name}: 删除后仍存在')
                    except OSError as exc:
                        errors.append(f'{name}: {exc}')
                return {'removed': removed, 'conflicts': conflicts, 'errors': errors,
                        'backed_up': len(additions)}
        except (ValueError, OSError) as exc:
            return {'removed': [], 'conflicts': [], 'errors': [_short_err(exc)], 'backed_up': 0}


def _restore_razer_run(*, winreg_mod=None, backup_path=RAZER_RUN_BACKUP):
    import service_manager as sm
    if os.name != 'nt' and winreg_mod is None:
        return {'restored': [], 'conflicts': [], 'errors': []}
    reg = winreg_mod or __import__('winreg')
    bp = Path(backup_path)
    with sm.LOCK:
        try:
            data = _load_razer_run_backup(bp, reg)
        except ValueError as exc:
            return {'restored': [], 'conflicts': [], 'errors': [_short_err(exc)]}
        saved = data['entries']
        if not saved:
            return {'restored': [], 'conflicts': [], 'errors': [], 'remaining': 0}
        restored, conflicts, errors = [], [], []
        opener = getattr(reg, 'CreateKeyEx', None)
        try:
            if opener is not None:
                key_cm = opener(reg.HKEY_CURRENT_USER, RAZER_RUN_KEY, 0,
                                reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE)
            else:
                key_cm = reg.OpenKey(reg.HKEY_CURRENT_USER, RAZER_RUN_KEY, 0,
                                     reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE)
            with key_cm as handle:
                for name, meta in list(saved.items()):
                    try:
                        try:
                            value, kind = reg.QueryValueEx(handle, name)
                        except FileNotFoundError:
                            reg.SetValueEx(handle, name, 0, meta['type'], meta['value'])
                            value, kind = reg.QueryValueEx(handle, name)
                            if str(value) != meta['value'] or int(kind) != meta['type']:
                                raise OSError('写回后读回不一致')
                            restored.append(name)
                            saved.pop(name, None)
                        except OSError as exc:
                            errors.append(f'{name}: {exc}')
                        else:
                            if str(value) == meta['value'] and int(kind) == meta['type']:
                                restored.append(name)
                                saved.pop(name, None)
                            else:
                                conflicts.append(name)
                    except OSError as exc:
                        errors.append(f'{name}: {exc}')
        except OSError as exc:
            errors.append(_short_err(exc))
        save_error = None
        try:
            sm._save(bp, {'version': 1, 'entries': saved})
        except OSError as exc:
            save_error = '已修改，恢复记录未更新：' + _short_err(exc)
            errors.append(save_error)
        return {'restored': restored, 'conflicts': conflicts, 'errors': errors,
                'remaining': len(saved)}


def _bring_window_to_front(hwnd):
    if os.name != 'nt' or not hwnd:
        return
    try:
        user = C.WinDLL('user32')
        user.ShowWindow.argtypes = [W.HWND, C.c_int]
        user.ShowWindow.restype = W.BOOL
        user.SetForegroundWindow.argtypes = [W.HWND]
        user.SetForegroundWindow.restype = W.BOOL
        user.GetForegroundWindow.argtypes = []
        user.GetForegroundWindow.restype = W.HWND
        user.SetWindowPos.argtypes = [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]
        user.SetWindowPos.restype = W.BOOL
        user.ShowWindow(hwnd, 9)  # SW_RESTORE
        if not user.SetForegroundWindow(hwnd) and user.GetForegroundWindow() != hwnd:
            # Brief TOPMOST bounce handles Windows foreground lock cleanly without staying pinned.
            flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
            user.SetWindowPos(hwnd, W.HWND(-1), 0, 0, 0, 0, flags)
            user.SetWindowPos(hwnd, W.HWND(-2), 0, 0, 0, 0, flags)
            user.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _ensure_webview2_software_gpu():
    """Keep the Vagus control-panel UI off the discrete GPU."""
    cur = os.environ.get('WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS', '')
    if '--disable-gpu' not in cur.split():
        os.environ['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = (cur + ' --disable-gpu').strip()


def _hook_webview2_software_gpu():
    """Force --disable-gpu into CoreWebView2CreationProperties without editing pywebview."""
    try:
        from webview.platforms import edgechromium
    except Exception:
        return False
    base = edgechromium.CoreWebView2CreationProperties
    if getattr(base, '_vagus_disable_gpu', False):
        return True

    class _VagusCreationProperties(base):
        _vagus_disable_gpu = True

        def __setattr__(self, name, value):
            if name == 'AdditionalBrowserArguments':
                text = str(value or '')
                if '--disable-gpu' not in text.split():
                    text = (text + ' --disable-gpu').strip()
                value = text
            super().__setattr__(name, value)

    edgechromium.CoreWebView2CreationProperties = _VagusCreationProperties
    return True


class _AppController:
    """Owns all live backend resources, tray loop, telemetry push, and locking."""

    def __init__(self, *, controller=None, backends=None, enable_tray=True, enable_poller=True, enable_hud=True):
        self.eco = controller
        self.backends = backends or {}
        self.prefs = _load_json(PREFS_PATH, {'close_to_tray': True, 'appearance': 'dark', 'language': 'auto', 'auto_reassert_gpio': False, 'lighting_linked': False, 'poll_interval_s': 1.0})
        if self.prefs.get('appearance') not in ('dark', 'light', 'system'):
            self.prefs['appearance'] = 'dark'
        if self.prefs.get('language') not in ('auto', 'zh', 'en'):
            self.prefs['language'] = 'auto'

        self.main_win = None
        self.main_ready = False
        self.main_shown = True
        self.closing = False

        self.hud = _NativeHudHost(
            HUD_STATE_PATH,
            on_show_main=self.show_main,
            on_exit=self.exit_app,
            on_state_change=self._on_hud_state_change,
            get_self_hwnds=self._self_hwnds,
            lang=self._resolved_lang(),
        ) if enable_hud else None
        self.hud_visible = self.hud.visible if self.hud is not None else bool((_load_json(HUD_STATE_PATH, {}).get('floating') or {}).get('visible', False))

        self._lock = threading.RLock()
        self._inflight_cond = threading.Condition(self._lock)
        self._inflight = 0
        self._accept_writes = True
        self._exit_requested = False
        self._exit_reason = None
        self._shutdown_done = False
        self._exit_code = 0
        self._gpu_plans = {}
        self._gpu_switching = False
        self._gpu_job_done = threading.Event()
        self._gpu_job_done.set()
        self._gpu_open_pending = False
        self._last_gpu_result = self._ui_gpu_result = None
        self._display_lock = threading.RLock()
        self._display_pending = None
        self._last_procs = []
        self._runtime_cache = None
        self._pad_ctrl = None
        self._charge_ctrl = None
        self._autostart_ctrl = None
        self._autostart_state = {'enabled': False, 'error': ''}
        self._autostart_gen = 0
        self._auto_charge_attempted = None
        self._charge_retry_at = None
        self._charge_seen_seq = {}
        self._resume_timer = None
        self._resume_seq = 0
        self._open_main_event = threading.Event()
        self._exit_event = threading.Event()
        self._ui_minimized = False
        self._ui_proc = None
        self._ui_proc_lock = threading.Lock()
        self._ui_seq = 0
        self._ui_id = 0
        self._ui_connected = False
        self._ui_ready_timer = None
        self._ipc = None
        self._changed = threading.Event()
        self._last_scan_id = None

        self.tray = None
        self.tray_events = queue.Queue()
        self.poller = None
        self._push_stop = threading.Event()
        self._push_thread = None

        if enable_poller:
            self._init_poller()
        if enable_tray and os.name == 'nt':
            self._init_tray()

    # Lazy backend getters (allow injection via self.backends for clean testing)
    def _mod(self, name):
        if name in self.backends:
            return self.backends[name]
        return __import__(name)

    def _pad(self):
        if 'cooling_pad' in self.backends:
            return self.backends['cooling_pad']
        if self._pad_ctrl is None:
            import cooling_pad
            self._pad_ctrl = cooling_pad.Controller()
        return self._pad_ctrl

    def _charge(self):
        if 'temporary_charge' in self.backends:
            return self.backends['temporary_charge']
        if self._charge_ctrl is None:
            import temporary_charge
            self._charge_ctrl = temporary_charge.Controller()
        return self._charge_ctrl

    def _autostart(self):
        if 'autostart' in self.backends:
            return self.backends['autostart']
        if self._autostart_ctrl is None:
            import autostart
            self._autostart_ctrl = autostart.Controller()
        return self._autostart_ctrl

    def _poll_interval(self):
        try:
            v = float(self.prefs.get('poll_interval_s', 1.0))
            if v in (0.5, 1.0, 2.0):
                return v
        except (TypeError, ValueError):
            pass
        return 1.0

    def _init_poller(self):
        from battery_poll import BatteryPoller
        from system_monitor import Controller as Monitor
        eco_ctl = self._mod('eco_control')
        read_bat = self.eco.port.battery if (self.eco and hasattr(self.eco, 'port')) else eco_ctl.battery
        self.poller = BatteryPoller(read_bat, interval_s=self._poll_interval(), sensors=Monitor(),
                                   start_paused=True)
        self.poller.set_consumer(self._consume_pad_monitor)
        if hasattr(self.poller, 'set_notify'):
            self.poller.set_notify(self._changed.set)

    def _consume_pad_monitor(self, record):
        if self.closing or self._pad_ctrl is None:
            return
        if getattr(self._pad_ctrl, 'auto_active', False):
            self._pad_ctrl.consume_monitor(record.get('monitor') or {})

    def _self_hwnds(self):
        out = set()
        mh = _window_hwnd(self.main_win)
        if mh:
            out.add(mh)
        th = getattr(self.tray, 'hwnd', None) if self.tray is not None else None
        if th:
            out.add(th)
        return out

    def _on_hud_state_change(self, snap):
        self.hud_visible = bool(snap.get('visible'))
        self._sync_sampling()
        self._changed.set()
        self._sync_tray_state()
        self._push_event({
            'type': 'hud_state',
            'visible': self.hud_visible,
            'prefs': snap.get('prefs') or {},
        })

    def _init_tray(self):
        from desktop_presence import TrayIcon
        self.tray = TrayIcon(self.tray_events, title='Vagus', lang=self._resolved_lang())
        threading.Thread(target=self._tray_loop, name='VagusTrayPump', daemon=True).start()
        threading.Thread(target=self._refresh_autostart_bg, name='VagusAutoBg', daemon=True).start()

    def _refresh_autostart_bg(self):
        with self._lock:
            gen = self._autostart_gen
        try:
            res = self._autostart().snapshot()
            state = ({'enabled': bool(res.get('enabled')), 'error': str(res.get('error') or '')}
                     if isinstance(res, dict) else {'enabled': False, 'error': ''})
        except Exception as exc:
            state = {'enabled': False, 'error': _short_err(exc)}
        with self._lock:
            if gen != self._autostart_gen or self.closing:
                return
            self._autostart_state = state
        self._sync_tray_state()
        self._push_event({
            'type': 'autostart',
            'enabled': bool(self._autostart_state.get('enabled')),
            'error': self._autostart_state.get('error') or '',
        })

    def _resolved_lang(self):
        pref = str((getattr(self, 'prefs', None) or {}).get('language') or 'auto').strip().lower()
        if pref in ('zh', 'en'):
            return pref
        return _system_language()

    def _resolved_dark(self):
        mode = self.prefs.get('appearance', 'dark')
        if mode == 'light':
            return False
        if mode == 'dark':
            return True
        return _system_dark()

    def start_loops(self, auto_start_hidden=False):
        if auto_start_hidden:
            self.hide_main()
        if self.hud is not None and self.hud_visible:
            self.hud.start()
        self._sync_tray_state()
        if self._push_thread is None:
            self._push_thread = threading.Thread(target=self._telemetry_loop, name='VagusPush', daemon=True)
            self._push_thread.start()
        self._sync_sampling()

    def _charge_token_safe(self):
        try:
            ctl = self._charge()
            tok = ctl.token() if hasattr(ctl, 'token') else None
            return tok or {}
        except Exception:
            return {}

    def _compute_sampling(self):
        ui_active = self.main_shown and not self._ui_minimized
        visible = ui_active or self.hud_visible
        pad_auto = bool(self._pad_ctrl is not None and getattr(self._pad_ctrl, 'auto_active', False))
        tok = self._charge_token_safe()
        charge_active = tok.get('status') in ('pending', 'active', 'restoring')
        if visible:
            return 'ui', self._poll_interval(), True, False, False
        if pad_auto:
            return 'pad', 2.0, charge_active, False, False
        if charge_active:
            return 'charge', 15.0, True, True, False
        return 'idle', self._poll_interval(), False, True, True

    def _sync_sampling(self):
        if self.poller is None or self.closing:
            return
        profile, interval, need_battery, blocked, paused = self._compute_sampling()
        changed = False
        if hasattr(self.poller, 'configure'):
            changed = self.poller.configure(profile=profile, interval_s=interval,
                                            need_battery=need_battery,
                                            monitor_blocked=blocked, paused=paused)
        else:
            self.poller.set_interval(interval)
            self.poller.set_monitor_blocked(blocked)
            if paused:
                self.poller.pause()
            else:
                self.poller.resume()
        if changed:
            self._changed.set()

    def _next_deadline(self):
        deadlines = []
        tok = self._charge_token_safe()
        status = tok.get('status')
        tid = tok.get('id')
        attempted = tid is not None and tid == self._auto_charge_attempted
        if status in ('pending', 'active', 'restoring'):
            if status in ('pending', 'restoring'):
                if not attempted:
                    deadlines.append(0.0)
            elif not attempted:
                try:
                    deadlines.append(max(0.0, float(tok.get('expires_at')) - time.time()))
                except (TypeError, ValueError):
                    pass
        if self._charge_retry_at is not None:
            deadlines.append(max(0.0, self._charge_retry_at - time.monotonic()))
        return min(deadlines) if deadlines else None

    def _telemetry_loop(self):
        last_seq = -1
        while not self._push_stop.is_set() and not self.closing:
            try:
                self._changed.wait(self._next_deadline())
            except Exception:
                self._changed.wait(1.0)
            self._changed.clear()
            if self._push_stop.is_set() or self.closing:
                break
            seq, rec = (self.poller.read_latest() if self.poller is not None and hasattr(self.poller, 'read_latest')
                        else (-1, getattr(self.poller, 'latest', None) if self.poller is not None else None))
            if seq != last_seq and rec is not None:
                last_seq = seq
                self._dispatch_frame(rec)
            self._handle_charge_due(rec)

    def _dispatch_frame(self, rec):
        ui_active = self.main_shown and not self._ui_minimized
        if ui_active:
            safe = _json_safe(rec)
            if self._ipc is not None and self._ipc.has_event_client:
                self._ipc.push_event({'type': 'telemetry', 'data': safe})
            elif self.main_ready and self.main_win is not None:
                try:
                    payload = json.dumps(safe, ensure_ascii=False)
                    self.main_win.evaluate_js(f'window.onTelemetry && window.onTelemetry({payload});')
                except Exception:
                    pass
        if self.hud_visible and self.hud is not None:
            self.hud.render(rec)

    def _handle_charge_due(self, rec):
        try:
            import temporary_charge
            tok = self._charge_token_safe()
            if tok.get('status') not in ('pending', 'active', 'restoring'):
                self._charge_retry_at = None
                return
            tid = tok.get('id')
            if tid not in self._charge_seen_seq:
                self._charge_seen_seq[tid] = self.poller.sample_seq if self.poller is not None and hasattr(self.poller, 'sample_seq') else 0
                if len(self._charge_seen_seq) > 8:
                    for key in list(self._charge_seen_seq)[:-8]:
                        self._charge_seen_seq.pop(key, None)
            fresh = (self.poller is not None and hasattr(self.poller, 'sample_seq')
                     and self.poller.sample_seq > self._charge_seen_seq[tid])
            retry_due = self._charge_retry_at is not None and time.monotonic() >= self._charge_retry_at
            attempted = tid == self._auto_charge_attempted
            if attempted and not retry_due:
                return
            if not temporary_charge.due(tok, rec or {}, fresh=fresh):
                if retry_due:
                    self._charge_retry_at = None
                    self._auto_charge_attempted = None
                return
            if not attempted or retry_due:
                self._auto_charge_attempted = tid
                self._charge_retry_at = None
                threading.Thread(target=self._auto_finish_charge, args=(tid,), daemon=True).start()
        except Exception:
            pass

    def _auto_finish_charge(self, token_id):
        try:
            with self._write_guard('临时充满恢复'):
                res = self._charge().set_temp_charge('finish', token_id)
            if res.get('stale'):
                self._auto_charge_attempted = None
                return
            if res.get('conflict'):
                self._charge_retry_at = None
                self._push_event({'type': 'toast', 'text': res.get('summary') or '检测到外部修改，已保留当前充电上限。', 'kind': 'warn'})
            else:
                self._charge_retry_at = None
                self._push_event({'type': 'toast', 'text': res.get('summary') or '临时充满已完成并恢复原充电上限。'})
        except Exception as exc:
            self._charge_retry_at = time.monotonic() + 30.0
            if not self.closing:
                self._push_event({'type': 'toast', 'text': '临时充满自动恢复未完成，稍后重试：' + _short_err(exc), 'kind': 'err'})
        finally:
            self._sync_sampling()
            self._changed.set()
            self._push_event({'type': 'charge_state', 'data': self.get_charge_state(False)})

    def _push_event(self, evt):
        if self.closing:
            return
        safe_evt = _json_safe(evt)
        if self._ipc is not None and self._ipc.has_event_client:
            self._ipc.push_event({'type': 'tray', 'data': safe_evt})
        elif self.main_ready and self.main_win is not None:
            try:
                self.main_win.evaluate_js(f'window.onTrayEvent && window.onTrayEvent({json.dumps(safe_evt, ensure_ascii=False)});')
            except Exception:
                pass

    def _sync_tray_state(self):
        if self.tray is None:
            return
        hud_prefs = self.hud.state_snapshot()['prefs'] if self.hud is not None else {}
        self.tray.set_state(
            checked={
                'autostart': bool(self._autostart_state.get('enabled')),
                'float': self.hud_visible,
                'float_click_through': bool(hud_prefs.get('click_through', False)),
                'float_auto_passthrough': hud_prefs.get('auto_passthrough', True) is not False,
            }
        )

    def _tray_loop(self):
        while True:
            key = self.tray_events.get()
            if key is None or self.closing:
                break
            try:
                self._handle_tray_event(key)
            except Exception as exc:
                self._push_event({'type': 'toast', 'text': _short_err(exc), 'kind': 'err'})

    def _handle_tray_event(self, key):
        if key == 'open':
            self.show_main()
        elif key == 'float':
            self.toggle_hud()
        elif key == 'float_click_through':
            if self.hud is not None:
                self.hud.toggle_click_through()
        elif key == 'float_auto_passthrough':
            if self.hud is not None:
                self.hud.toggle_auto_passthrough()
        elif key == 'exit':
            self.request_exit(False)
        elif key == 'restart':
            self.request_exit(True)
        elif key == 'boost_memory':
            with self._write_guard('内存整理'):
                res = self.release_memory('standard')
            self._push_event({'type': 'toast', 'text': res.get('summary') or '内存释放完成。'})
            self._push_event({'type': 'refresh_overview'})
        elif key in ('battery', 'daily', 'performance'):
            with self._write_guard('调度方案'):
                res = self._mod('quick_power').apply_preset(key, scope=None)
            self._push_event({'type': 'toast', 'text': res.get('summary') or '调度方案已应用。'})
            self._push_event({'type': 'refresh_overview'})
        elif key == 'gpu_off':
            self.show_main()
            self._push_event({'type': 'toast', 'text': '请在“独显控制”卡片确认关闭独显。', 'kind': 'warn'})
        elif key == 'gpu_on':
            with self._write_guard('恢复独显'):
                res = self.gpu_restore()
            first = (res.get('summary') or res.get('error') or '独显恢复状态未确认。').splitlines()[0]
            details = ' · '.join(dict.fromkeys([first, *(res.get('warnings') or [])]))
            self._push_event({'type': 'toast', 'text': details,
                              'kind': ('warn' if res.get('warnings') else 'ok') if res.get('ok') else 'err'})
            self._push_event({'type': 'refresh_overview'})
        elif key == 'display_change':
            self._defer_gpu_monitor(10.0)
        elif key == 'power_suspend':
            self._on_power_suspend()
        elif key == 'display_power_off':
            self._set_gpu_display_off(True)
        elif key == 'display_power_on':
            self._set_gpu_display_off(False)
        elif key == 'gpu_quiet':
            if self._defer_gpu_monitor(30):
                self._push_event({'type': 'toast', 'text': '独显监控已暂停，30 秒后自动恢复。'})
        elif key.startswith('device_'):
            mapping = {'device_balanced': 0, 'device_performance': 2, 'device_hyperboost': 7,
                       'device_quiet': 5, 'device_battery_balanced': 6, 'device_battery_saver': 3, 'device_custom': 4}
            if key in mapping:
                with self._write_guard('性能模式'):
                    res = self.set_device_mode(mapping[key], False)
                self._push_event({'type': 'toast', 'text': res.get('summary') or '模式已切换。',
                                  'kind': 'ok' if res.get('ok') else 'err'})
                self._push_event({'type': 'refresh_overview'})
        elif key == 'autostart':
            with self._write_guard('登录自启'):
                res = self.set_autostart(not bool(self._autostart_state.get('enabled')))
            self._push_event({'type': 'autostart', 'enabled': bool(res.get('enabled')),
                              'error': res.get('error') or ''})
        elif key == 'power_resume':
            self._on_power_resume()

    def _cancel_resume_timer(self):
        with self._lock:
            self._resume_seq += 1
            timer = self._resume_timer
            self._resume_timer = None
        if timer is not None:
            timer.cancel()

    def _clear_gpu_backoff(self):
        try:
            sensors = getattr(self.poller, 'sensors', None) if self.poller is not None else None
            gpu = getattr(sensors, 'gpu', None)
            if gpu is not None and hasattr(gpu, 'reset_backoff'):
                gpu.reset_backoff()
        except Exception:
            pass

    def _on_power_suspend(self):
        if hasattr(self, '_lock') and hasattr(self, '_resume_timer'):
            self._cancel_resume_timer()
        sensors = getattr(self.poller, 'sensors', None) if self.poller is not None else None
        if sensors is not None and hasattr(sensors, 'set_power_suspended'):
            sensors.set_power_suspended(True)
        else:
            self._defer_gpu_monitor(30.0)

    def _set_gpu_display_off(self, value):
        sensors = getattr(self.poller, 'sensors', None) if self.poller is not None else None
        if sensors is not None and hasattr(sensors, 'set_display_off'):
            sensors.set_display_off(bool(value))
        elif not value:
            self._defer_gpu_monitor(8.0)

    def _on_power_resume(self):
        sensors = getattr(self.poller, 'sensors', None) if self.poller is not None else None
        if sensors is not None:
            if hasattr(sensors, 'set_power_suspended'):
                sensors.set_power_suspended(False)
            if hasattr(sensors, 'set_display_off'):
                sensors.set_display_off(False)
        self._defer_gpu_monitor(8.0)
        self._changed.set()
        if not self.prefs.get('auto_reassert_gpio', False):
            return
        self._clear_gpu_backoff()
        with self._lock:
            self._resume_seq += 1
            seq = self._resume_seq
            old = self._resume_timer
            timer = threading.Timer(2.5, self._run_resume_reassert, args=(seq, False))
            timer.daemon = True
            self._resume_timer = timer
        if old is not None:
            old.cancel()
        timer.start()

    def _run_resume_reassert(self, seq=None, retry=False):
        if seq is not None and seq != self._resume_seq:
            return
        if self.closing or not self.prefs.get('auto_reassert_gpio', False):
            return
        try:
            with self._write_guard('唤醒恢复'):
                with self._gpu_operation(cancel_resume=False):
                    res = self._mod('gpu_power').reassert_after_resume()
        except Exception as exc:
            if not self.closing:
                self._gpu_failure(uuid.uuid4().hex, 'power', exc, 'resume')
                self._push_event({'type': 'toast', 'text': '自动拉低 GPIO 未完成：' + _short_err(exc), 'kind': 'err'})
            return
        action = (res or {}).get('action')
        if action == 'cut':
            self._push_event({'type': 'toast', 'text': '唤醒后已自动拉低独显 GPIO（GPIO40/9）。'})
            self._push_event({'type': 'refresh_overview'})
        elif action == 'retryable' and not retry:
            timer = threading.Timer(3.0, self._run_resume_reassert, args=(seq, True))
            timer.daemon = True
            with self._lock:
                if seq is not None and seq != self._resume_seq:
                    return
                self._resume_timer = timer
            timer.start()
        elif action in ('error', 'retryable'):
            if not self.closing:
                self._gpu_failure(uuid.uuid4().hex, 'power', res.get('error') or '状态未知', 'resume')
                self._push_event({'type': 'toast', 'text': '自动拉低 GPIO 未完成：' + str((res or {}).get('error') or '状态未知'), 'kind': 'err'})

    def _log_error(self, where, exc):
        try:
            folder = ROOT / 'panel_runs'
            folder.mkdir(exist_ok=True)
            path = folder / 'vagus_core.log'
            if isinstance(exc, dict):
                rows = exc.get('remaining_processes') or []
                entry = dict(op=exc.get('op_id'), action=exc.get('action'),
                             stage=exc.get('failed_stage') or 'unknown', remaining=len(rows),
                             hosts=[[r.get('pid'), r.get('host_name') or r.get('name')] for r in rows[:8]],
                             rollback=exc.get('rollback_status') or 'unknown',
                             recovery_needed=bool(exc.get('recovery_needed')),
                             error=str(exc.get('error') or '')[:180])
                message = json.dumps(entry, ensure_ascii=False, separators=(',', ':'))
            else:
                message = _short_err(exc)
            line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {where}: {message}\n'
            with _LOG_LOCK:
                if path.exists() and path.stat().st_size + len(line.encode('utf-8')) > 1048576:
                    path.replace(path.with_name('vagus_core.log.1'))
                with path.open('a', encoding='utf-8', newline='\n') as stream:
                    stream.write(line)
        except (OSError, ValueError, TypeError):
            pass

    # ---- Window actions ----
    def _check_ui_ready(self, ui_id):
        with self._lock:
            if self.closing or ui_id != self._ui_id or self._ui_connected:
                return
            proc = self._ui_proc
        self._log_error('open_ui', '界面进程未就绪（' + ('进程已退出' if proc is None or proc.poll() is not None else '连接超时') + '）')
        self.main_shown = False
        self._ui_minimized = False
        self._sync_sampling()

    def open_ui(self):
        if self.closing or self._ipc is None:
            return
        with self._ui_proc_lock:
            if self.closing:
                return
            if self._gpu_switching:
                self._gpu_open_pending = True
                return
            self._ui_minimized = False
            if self._ui_proc is not None and self._ui_proc.poll() is None:
                if self._ui_connected and self._ipc.has_event_client:
                    self._ipc.push_event({'type': 'show'})
                    with self._lock:
                        self.main_shown = True
                        self._ui_minimized = False
                    self._sync_sampling()
                    return
                try:
                    self._ui_proc.terminate()
                except OSError:
                    pass
            self._ui_seq += 1
            ui_id = self._ui_seq
            self._ui_id = ui_id
            self._ui_connected = False
            self.main_shown = False
            self._sync_sampling()
            if Path(sys.executable).name.lower() == 'vagus.exe':
                cmd = [sys.executable, '--ui-client']
            else:
                cmd = [sys.executable, str(ROOT / 'eco_boot_panel.py'), '--ui-client']
            env = dict(os.environ)
            env['VAGUS_UI_PORT'] = str(self._ipc.port)
            env['VAGUS_UI_TOKEN'] = str(self._ipc.token)
            env['VAGUS_UI_ID'] = str(ui_id)
            try:
                self._ui_proc = subprocess.Popen(
                    cmd, cwd=str(ROOT), env=env, close_fds=True,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            except OSError as exc:
                self._ui_proc = None
                self.main_shown = False
                self._sync_sampling()
                self._log_error('open_ui', exc)
                return
            self._ui_gpu_result, self._last_gpu_result = self._last_gpu_result, None
            if self._ui_ready_timer is not None:
                self._ui_ready_timer.cancel()
            timer = threading.Timer(12.0, self._check_ui_ready, args=(ui_id,))
            timer.daemon = True
            self._ui_ready_timer = timer
            timer.start()

    def ui_connected(self, ui_id):
        with self._lock:
            if self.closing or ui_id != self._ui_id:
                return
            self._ui_connected = True
            self.main_shown = True
            self._ui_minimized = False
        timer = self._ui_ready_timer
        self._ui_ready_timer = None
        if timer is not None:
            timer.cancel()
        self._sync_sampling()
        self._changed.set()

    def detach_ui(self, ui_id=None):
        with self._lock:
            if ui_id is not None and ui_id != self._ui_id:
                return {'ok': True}
            self._ui_connected = False
            self.main_shown = False
            self._ui_minimized = False
            plans = list(self._gpu_plans.values())
            self._gpu_plans.clear()
        for rec in plans:
            timer = rec.get('timer') if isinstance(rec, dict) else None
            if timer is not None:
                timer.cancel()
            try:
                (rec['plan'] if isinstance(rec, dict) else rec).close()
            except Exception:
                pass
        self._sync_sampling()
        self._changed.set()
        with self._display_lock:
            pending = self._display_pending
            if pending is not None and (ui_id is None or pending.get('ui_id') == ui_id):
                self._display_revert_locked('detached')
        return {'ok': True}

    def on_ui_detached(self, width=None, height=None, ui_id=None):
        with self._lock:
            if ui_id is not None and ui_id != self._ui_id:
                return {'ok': True}
            if isinstance(width, int) and isinstance(height, int) and width >= 400 and height >= 360:
                self.prefs['webview_width'] = width
                self.prefs['webview_height'] = height
                try:
                    self._write_prefs_file()
                except OSError as exc:
                    self._log_error('ui_detached.prefs', exc)
        self.detach_ui(ui_id)
        return {'ok': True}

    def set_ui_minimized(self, minimized, ui_id=None):
        with self._lock:
            if ui_id is not None and ui_id != self._ui_id:
                return {'ok': True}
            val = bool(minimized)
            changed = val != self._ui_minimized
            self._ui_minimized = val
        if changed:
            self._sync_sampling()
            self._changed.set()
        return {'ok': True}

    def show_main(self):
        if self.closing:
            return
        if self._ipc is not None:
            self.open_ui()
            return
        if self.main_win is None:
            self.main_shown = True
            self._open_main_event.set()
            return
        try:
            self.main_win.show()
            self.main_win.restore()
            _bring_window_to_front(_window_hwnd(self.main_win))
            self.main_shown = True
            self._sync_sampling()
        except Exception:
            pass

    def hide_main(self):
        if self.main_win is not None and self.tray is not None and self.tray.available:
            try:
                self.main_win.hide()
                self.main_shown = False
                self._sync_sampling()
                return True
            except Exception:
                pass
        return False

    def toggle_hud(self, show=None):
        if self.hud is not None:
            before = self.hud_visible
            snap = self.hud.toggle(show)
            if snap.get('visible') and not before and hasattr(self.hud, 'ensure_started'):
                try:
                    started = self.hud.ensure_started()
                except Exception:
                    started = False
                if not started:
                    snap = self.hud.toggle(False)
                    self._push_event({'type': 'toast', 'text': '浮窗启动失败，已保持关闭。', 'kind': 'err'})
            self.hud_visible = bool(snap.get('visible'))
            self._sync_sampling()
            self._changed.set()
            self._sync_tray_state()
            return {'visible': self.hud_visible, 'prefs': snap['prefs']}
        want = (not self.hud_visible) if show is None else bool(show)
        self.hud_visible = want
        data = _load_json(HUD_STATE_PATH, {})
        floating = data.get('floating') if isinstance(data.get('floating'), dict) else {}
        floating['visible'] = want
        data['floating'] = floating
        _save_json(HUD_STATE_PATH, data)
        self._sync_sampling()
        self._changed.set()
        self._sync_tray_state()
        self._push_event({'type': 'hud', 'visible': want})
        return {'visible': want}

    def set_hud_pref(self, key, value, persist=True):
        if self.hud is not None:
            snap = self.hud.set_pref(str(key), value, persist=bool(persist))
            return {'ok': True, 'visible': bool(snap['visible']), 'prefs': snap['prefs']}
        clean = _sanitize_hud_pref(str(key), value)
        if clean is None:
            return {'ok': False, 'error': '无效的浮窗设置项。'}
        with self._lock:
            data = _load_json(HUD_STATE_PATH, {})
            floating = data.get('floating') if isinstance(data.get('floating'), dict) else {}
            prefs = floating.get('prefs') if isinstance(floating.get('prefs'), dict) else {}
            prefs[str(key)] = clean
            floating['prefs'] = prefs
            data['floating'] = floating
            if persist:
                _save_json(HUD_STATE_PATH, data)
            return {'ok': True, 'visible': self.hud_visible, 'prefs': prefs}

    def _write_prefs_file(self):
        tmp = PREFS_PATH.with_name(PREFS_PATH.name + '.tmp')
        data = json.dumps(_json_safe(self.prefs), ensure_ascii=False, indent=2) + '\n'
        with tmp.open('w', encoding='utf-8') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, PREFS_PATH)

    def save_prefs(self, patch):
        with self._lock:
            if self._exit_requested:
                return {'ok': False, 'error': '程序正在退出，偏好未保存。',
                        'prefs': _json_safe(self.prefs), 'dark': self._resolved_dark(),
                        'lang': self._resolved_lang(), 'sys_lang': _system_language()}
            old = dict(self.prefs)
            if self.tray is None or not getattr(self.tray, 'available', False):
                self.prefs['close_to_tray'] = False
            if isinstance(patch, dict):
                for k in ('appearance', 'close_to_tray', 'auto_reassert_gpio', 'lighting_linked'):
                    if k in patch:
                        self.prefs[k] = patch[k]
                if 'language' in patch and str(patch['language']).strip().lower() in ('auto', 'zh', 'en'):
                    self.prefs['language'] = str(patch['language']).strip().lower()
                if self.tray is None or not getattr(self.tray, 'available', False):
                    self.prefs['close_to_tray'] = False
                if 'poll_interval_s' in patch:
                    try:
                        iv = float(patch['poll_interval_s'])
                        if iv in (0.5, 1.0, 2.0):
                            self.prefs['poll_interval_s'] = iv
                    except (TypeError, ValueError):
                        pass
            if self.main_win is not None:
                try:
                    if self.main_win.width >= 400 and self.main_win.height >= 360:
                        self.prefs['webview_width'] = int(self.main_win.width)
                        self.prefs['webview_height'] = int(self.main_win.height)
                except Exception:
                    pass
            try:
                self._write_prefs_file()
            except OSError as exc:
                self.prefs = old
                return {'ok': False, 'error': '保存偏好失败：' + _short_err(exc),
                        'prefs': _json_safe(self.prefs), 'dark': self._resolved_dark(),
                        'lang': self._resolved_lang(), 'sys_lang': _system_language()}
        self._sync_sampling()
        dark = self._resolved_dark()
        lang = self._resolved_lang()
        if getattr(self, 'tray', None) is not None and hasattr(self.tray, 'set_language'):
            self.tray.set_language(lang)
        if getattr(self, 'hud', None) is not None and hasattr(self.hud, 'set_language'):
            self.hud.set_language(lang)
        _apply_dwm(self.main_win, dark=dark, rounded=True)
        return {'ok': True, 'prefs': _json_safe(self.prefs), 'dark': dark,
                'lang': lang, 'sys_lang': _system_language()}

    @contextmanager
    def _write_guard(self, name='操作'):
        with self._inflight_cond:
            if self.closing or not self._accept_writes:
                raise RuntimeError('程序正在退出，未执行' + name + '。')
            self._inflight += 1
        try:
            yield
        finally:
            with self._inflight_cond:
                self._inflight -= 1
                if self._inflight <= 0:
                    self._inflight_cond.notify_all()

    def request_exit(self, restart=False):
        if not self._gpu_job_done.wait(45):
            self._log_error('exit', '独显任务未完成，取消本次退出，保留恢复入口。')
            return {'ok': False, 'error': '独显仍在切换，请稍后再退出。'}
        with self._inflight_cond:
            if self._gpu_switching:
                return {'ok': False, 'error': '独显正在切换，请稍后再退出。'}
            if self._exit_requested:
                return {'ok': True, 'already': True}
            self._exit_requested = True
            self.closing = True
            self._accept_writes = False
            self._exit_reason = 'restart' if restart else 'exit'
            self._push_stop.set()
            self._changed.set()
            self._exit_event.set()
            self._inflight_cond.notify_all()
        try:
            self.tray_events.put_nowait(None)
        except Exception:
            pass
        for attr in ('_resume_timer', '_ui_ready_timer'):
            timer = getattr(self, attr, None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
        return {'ok': True}

    def exit_app(self):
        return self.request_exit(False)

    def restart_app(self):
        return self.request_exit(True)

    def shutdown(self):
        with self._lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        with self._inflight_cond:
            self._accept_writes = False
            self.closing = True
            if not self._exit_event.is_set():
                self._push_stop.set()
                self._changed.set()
                self._exit_event.set()
            deadline = time.monotonic() + 15.0
            while self._inflight > 0 and time.monotonic() < deadline:
                self._inflight_cond.wait(timeout=max(0.05, deadline - time.monotonic()))
        with self._lock:
            plans = list(self._gpu_plans.values())
            self._gpu_plans.clear()
        for rec in plans:
            timer = rec.get('timer') if isinstance(rec, dict) else None
            if timer is not None:
                timer.cancel()
            try:
                (rec['plan'] if isinstance(rec, dict) else rec).close()
            except Exception as exc:
                self._log_error('shutdown.plan', exc)
        try:
            self._write_prefs_file()
        except Exception as exc:
            self._exit_code = 1
            self._log_error('shutdown.prefs', exc)
        try:
            chg = self._charge_ctrl if self._charge_ctrl is not None else self.backends.get('temporary_charge')
            if chg is not None:
                tok = chg.token() or {}
                if tok.get('status') in ('pending', 'active', 'restoring'):
                    chg.finish(tok.get('id'))
        except Exception as exc:
            self._log_error('shutdown.charge', exc)
        try:
            with self._display_lock:
                if self._display_pending is not None:
                    self._display_revert_locked('exit')
        except Exception as exc:
            self._log_error('shutdown.display', exc)
        try:
            bc = self.backends.get('blade_control') or sys.modules.get('blade_control')
            if bc is not None and hasattr(bc, 'close'):
                bc.close()
        except Exception as exc:
            self._log_error('shutdown.blade', exc)
        if self.poller is not None:
            try:
                self.poller.set_consumer(None)
            except Exception as exc:
                self._log_error('shutdown.poller', exc)
        if self._pad_ctrl is not None:
            try:
                self._pad_ctrl.stop_auto()
            except Exception as exc:
                self._log_error('shutdown.pad', exc)
            try:
                self._pad_ctrl.close()
            except Exception as exc:
                self._log_error('shutdown.pad', exc)
        if self.poller is not None:
            try:
                self.poller.close()
            except Exception as exc:
                self._log_error('shutdown.poller', exc)
        if self.tray is not None:
            try:
                self.tray.close()
            except Exception as exc:
                self._log_error('shutdown.tray', exc)
        if self.hud is not None:
            try:
                self.hud.close()
            except Exception as exc:
                self._log_error('shutdown.hud', exc)
        if self._ipc is not None:
            try:
                self._ipc.push_event({'type': 'close'})
            except Exception:
                pass
        with self._ui_proc_lock:
            proc = self._ui_proc
            self._ui_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass
        if self._ipc is not None:
            try:
                self._ipc.close()
            except Exception as exc:
                self._log_error('shutdown.ipc', exc)
        if self.main_win is not None:
            try:
                self.main_win.destroy()
            except Exception:
                pass
        if self._exit_reason == 'restart':
            try:
                if Path(sys.executable).name.lower() == 'vagus.exe':
                    cmd = [sys.executable, '--restart']
                else:
                    cmd = [sys.executable, str(ROOT / 'eco_boot_panel.py'), '--restart']
                subprocess.Popen(cmd, cwd=str(ROOT), close_fds=True)
            except OSError as exc:
                self._exit_code = 1
                self._log_error('shutdown.restart', exc)

    # ---- Hardware / Domain Methods ----
    def get_initial_state(self):
        qp = self._mod('quick_power')
        if self.hud is not None:
            hud_snap = self.hud.state_snapshot()
        else:
            raw = _load_json(HUD_STATE_PATH, {}).get('floating') or {}
            hud_snap = {'visible': bool(raw.get('visible', False)), 'prefs': raw.get('prefs') or {'style': 'bar', 'alpha': 0.88}}
        return _json_safe({
            'prefs': self.prefs,
            'sys_dark': _system_dark(),
            'sys_lang': _system_language(),
            'lang': self._resolved_lang(),
            'autostart': bool(self._autostart_state.get('enabled')),
            'autostart_error': self._autostart_state.get('error') or '',
            'hud_visible': bool(hud_snap['visible']),
            'hud_prefs': hud_snap['prefs'],
            'power_scope': qp.current_scope(),
            'ui_id': self._ui_id,
            'gpu_job_result': self._ui_gpu_result,
            'tray_available': bool(self.tray is not None and getattr(self.tray, 'available', False)),
            'display_pending': self._display_projection(),
        })

    def set_autostart(self, enabled):
        requested = bool(enabled)
        with self._lock:
            self._autostart_gen += 1
        try:
            res = self._autostart().set_enabled(requested)
            result = res if isinstance(res, dict) else {}
            enabled_now = bool(result.get('enabled', requested))
            warning = str(result.get('warning') or '')
            with self._lock:
                self._autostart_gen += 1
                if result.get('available') is False:
                    self._autostart_state['error'] = str(result.get('error') or '任务计划程序不可用。')
                    return {'ok': False, 'enabled': bool(self._autostart_state.get('enabled')),
                            'error': self._autostart_state['error']}
                if enabled_now != requested:
                    msg = warning or ('登录自启未' + ('开启' if requested else '关闭') + '。')
                    self._autostart_state = {'enabled': enabled_now, 'error': msg}
                    return {'ok': False, 'enabled': enabled_now, 'error': msg}
                self._autostart_state = {'enabled': enabled_now, 'error': ''}
            self._sync_tray_state()
            return {'ok': True, 'enabled': enabled_now, 'warning': warning, 'error': ''}
        except Exception as exc:
            err = _short_err(exc)
            with self._lock:
                self._autostart_gen += 1
                self._autostart_state['error'] = err
            return {'ok': False, 'error': err, 'enabled': bool(self._autostart_state.get('enabled'))}

    def get_blade_overview(self):
        try:
            snap = self._mod('blade_control').snapshot_features(('performance', 'charge_limit'))
            perf = snap.get('features', {}).get('performance') or {}
            chg = snap.get('features', {}).get('charge_limit') or {}
            return _json_safe({
                'available': bool(snap.get('available')),
                'mode': perf.get('mode'),
                'hyperboost_available': bool(perf.get('hyperboost_available')),
                'charge_percent': chg.get('percent'),
            })
        except Exception as exc:
            return {'available': False, 'error': _short_err(exc)}

    def set_device_mode(self, mode, link=False):
        try:
            bc = self._mod('blade_control')
            try:
                res = bc.set_performance(int(mode), auto_fan_on_hyperboost=False,
                                         link_cooling_pad=False, pad_controller=None)
            except TypeError:
                res = bc.set_performance(int(mode))
            summary = f'性能模式：{MODE_LABELS.get(int(mode), mode)}'
            return _json_safe({'ok': True, 'mode': int(mode), 'summary': summary})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_charge_limit(self, percent):
        try:
            pct = int(percent)
            self._charge().set_limit(pct)
            self._sync_sampling()
            self._changed.set()
            return {'ok': True, 'percent': pct, 'summary': f'充电上限已设为 {pct}%'}
        except Exception as exc:
            state = self.get_charge_state(False)
            return {'ok': False, 'error': _short_err(exc), 'charge': state}

    def get_charge_state(self, force=False):
        try:
            ctl = self._charge()
            st = ctl.state(force=bool(force))
            out = {'ok': not bool(st.get('error')), **st}
            if st.get('error'):
                out['error'] = st.get('error')
            return _json_safe(out)
        except Exception as exc:
            tok = None
            try:
                tok = self._charge().token()
            except Exception:
                pass
            return _json_safe({'ok': False, 'token': tok, 'percent': None,
                               'conflict': bool(tok and tok.get('status') == 'conflict'),
                               'error': _short_err(exc),
                               'revision': getattr(self._charge_ctrl, 'revision', 0)})

    def set_temp_charge(self, action, expected_id=None):
        action = str(action)
        try:
            res = self._charge().set_temp_charge(action, expected_id)
            out = {'ok': True, 'conflict': bool(res.get('conflict')),
                   'summary': res.get('summary') or '', 'changed': bool(res.get('changed')),
                   'token': res.get('token'), 'percent': res.get('percent'),
                   'revision': res.get('revision', getattr(self._charge_ctrl, 'revision', 0))}
            self._sync_sampling()
            self._changed.set()
            if action != 'refresh':
                self._push_event({'type': 'charge_state', 'data': self.get_charge_state(False)})
            return _json_safe(out)
        except Exception as exc:
            state = self.get_charge_state(False)
            self._sync_sampling()
            self._changed.set()
            if action != 'refresh':
                self._push_event({'type': 'charge_state', 'data': {**state, 'error': _short_err(exc)}})
            return _json_safe({'ok': False, 'error': _short_err(exc), 'summary': _short_err(exc),
                               'conflict': bool(state.get('conflict')),
                               'token': state.get('token'), 'percent': state.get('percent'),
                               'revision': state.get('revision')})

    def get_runtime_status(self):
        try:
            fn = self.eco.status if self.eco is not None else self._mod('gpu_power').runtime_status
            rec = fn()
            self._runtime_cache = rec
            return _json_safe(rec)
        except Exception as exc:
            return {'secure_boot_active': None, 'gpu_modes': {'runtime_allowed': False, 'title': '待确认', 'message': _short_err(exc)}}

    def get_gpu_status(self, include_activity=True):
        try:
            gr = self._mod('gpu_runtime')
            rec = dict(gr.snapshot(include_activity=bool(include_activity)) or {})
            cut_supported = rec.get('cut_supported') is True
            active_op = rec.get('active_op') if isinstance(rec.get('active_op'), dict) else {}
            st = rec.get('target_state') or rec.get('nvidia_state', 'unknown')
            gpio_state = {}
            if cut_supported and st in ('disabled', 'missing'):
                gp = self._mod('gpu_power')
                try:
                    gpio_state = gp.read_gpio_state()
                except Exception as exc:
                    gpio_state = {'available': False, 'error': _short_err(exc)}
            if rec.get('cut_restore_blocked'):
                phase = 'recovery_blocked'
            elif st == 'enabled':
                phase = 'on'
            elif st == 'error':
                phase = 'error'
            elif st == 'disabled':
                if active_op.get('action') == 'disable' or (not cut_supported and active_op.get('action') != 'cut'):
                    phase = 'off_disabled'
                elif gpio_state.get('gpio_low') is True:
                    phase = 'off_low'
                elif gpio_state.get('gpio_high') is True:
                    phase = 'off_high'
                else:
                    phase = 'off_unknown'
            elif st == 'missing':
                if gpio_state.get('gpio_low') is True:
                    phase = 'off_low'
                elif gpio_state.get('gpio_high') is True:
                    phase = 'off_high'
                elif gpio_state.get('has_session') is True:
                    phase = 'off_unknown'
                else:
                    phase = 'missing'
            else:
                phase = 'unknown'

            action = rec.get('action') or 'blocked'
            action_reason = str(rec.get('action_reason') or '')
            gate = rec.get('eco_gate') or {}
            if not cut_supported:
                runtime_allowed = action in ('release', 'disable') or bool(rec.get('can_restore'))
                gate_reason = action_reason if not runtime_allowed else ''
            else:
                gp = self._mod('gpu_power')
                if self.eco is not None and hasattr(self.eco, 'status'):
                    rt = self._runtime_cache or self.get_runtime_status()
                else:
                    try:
                        rt = gp.runtime_status(gate_provider=lambda: gate)
                    except Exception as exc:
                        rt = {'gpu_modes': {'runtime_allowed': gate.get('allowed') is True,
                                            'message': gate.get('reason') or _short_err(exc)}}
                gm = (rt or {}).get('gpu_modes') or {}
                runtime_allowed = bool(gm.get('runtime_allowed'))
                gate_reason = gm.get('message') or ''
            return _json_safe({
                'record': rec,
                'gpio_state': gpio_state,
                'phase': phase,
                'action': action,
                'action_reason': action_reason,
                'cut_supported': cut_supported,
                'can_restore': bool(rec.get('can_restore')),
                'restore_action': rec.get('restore_action'),
                'profile_id': rec.get('profile_id'),
                'dgpu_name': rec.get('target_name') or '独立显卡',
                'runtime_allowed': runtime_allowed,
                'gate_reason': gate_reason,
            })
        except Exception as exc:
            return {'record': {}, 'gpio_state': {}, 'phase': 'unknown', 'action': 'blocked',
                    'action_reason': _short_err(exc), 'cut_supported': False, 'can_restore': False,
                    'restore_action': None, 'profile_id': None, 'dgpu_name': '独立显卡',
                    'runtime_allowed': False, 'gate_reason': _short_err(exc)}

    def _defer_gpu_monitor(self, seconds=4.0):
        sensors = getattr(self.poller, 'sensors', None)
        if sensors is not None and hasattr(sensors, 'defer_gpu'):
            sensors.defer_gpu(seconds)
            return True
        return False

    def _settle_gpu_result(self, result):
        # Extend the existing deadline only on a service start (including
        # rollback) or a display timeout. No delay for the UI or the next job.
        if result.get('services_started') or result.get('failed_stage') == 'display':
            self._defer_gpu_monitor(10.0)

    def _pause_gpu_sensor(self, value, *, settle=False):
        try:
            sensors = getattr(self.poller, 'sensors', None) if self.poller is not None else None
            if sensors is not None and hasattr(sensors, 'set_gpu_switching'):
                sensors.set_gpu_switching(bool(value), settle=settle)
            elif not value:
                gpu = getattr(sensors, 'gpu', None)
                if gpu is not None and hasattr(gpu, 'reset_backoff'):
                    gpu.reset_backoff()
        except Exception:
            pass

    def _expire_gpu_plan(self, token):
        with self._lock:
            rec = self._gpu_plans.pop(token, None)
        if rec is None:
            return
        try:
            (rec['plan'] if isinstance(rec, dict) else rec).close()
        except Exception:
            pass
        self._push_event({'type': 'gpu_plan_expired', 'token': token})

    @contextmanager
    def _gpu_operation(self, *, cancel_resume=True, settle=False):
        with self._ui_proc_lock, self._display_lock, self._lock:
            if self.closing:
                raise RuntimeError('程序正在退出。')
            if self._display_pending is not None:
                raise RuntimeError('请先确认或撤销正在预览的刷新率。')
            if self._gpu_switching:
                raise RuntimeError('独显操作正在进行，请稍后重试。')
            self._gpu_switching = True
            self._gpu_job_done.clear()
        try:
            if cancel_resume:
                self._cancel_resume_timer()
            self._pause_gpu_sensor(True)
            yield
        finally:
            self._pause_gpu_sensor(False, settle=settle)
            with self._display_lock, self._lock:
                self._gpu_switching = False
                reopen = self._gpu_open_pending
                self._gpu_open_pending = False
                self._gpu_job_done.set()
            self._changed.set()
            if reopen and not self.closing:
                self.open_ui()

    def _gpu_tree(self):
        import psutil
        own = {os.getpid()}
        ui = set()
        proc = self._ui_proc
        if proc is not None and proc.poll() is None:
            ui.add(proc.pid)
            try:
                ui.update(p.pid for p in psutil.Process(proc.pid).children(recursive=True))
            except psutil.NoSuchProcess:
                pass
        own.update(p.pid for p in psutil.Process().children(recursive=True))
        return ui, own | ui

    def _gpu_failure(self, op_id, stage, error, action='cut', **fields):
        out = dict(ok=False, op_id=op_id, action=action, failed_stage=stage,
                   error=str(error), **fields)
        self._log_error('gpu', out)
        return _json_safe(out)

    def gpu_prepare_off(self, ui_id=None):
        op_id = uuid.uuid4().hex
        plan = None
        try:
            with self._gpu_operation():
                if ui_id is None:
                    ui_id = self._ui_id
                if ui_id != self._ui_id:
                    raise RuntimeError('窗口已更换，请重新检查。')
                plan = self._mod('gpu_switch').prepare_off(
                    self._mod('gpu_runtime'), self_tree=self._gpu_tree, op_id=op_id)
                items = plan.items
                release = any(t['kind'] == 'self_ui' for t in items)
                if release and (not getattr(self.tray, 'available', False) or self._ipc is None):
                    raise RuntimeError('Vagus 界面正在使用独显，托盘不可用，无法暂时关闭界面。')
                token = uuid.uuid4().hex
                timer = threading.Timer(GPU_PLAN_TTL, self._expire_gpu_plan, args=(token,))
                timer.daemon = True
                result = _json_safe(dict(ok=True, token=token, op_id=op_id,
                                         action=getattr(plan, 'action', 'cut'),
                                         action_reason=getattr(plan, 'action_reason', ''),
                                         items=items,
                                         warnings=plan.warnings + plan.skipped, ttl_s=int(GPU_PLAN_TTL)))
                with self._lock:
                    if self.closing or ui_id != self._ui_id or (self._ipc and not self._ui_connected):
                        raise RuntimeError('界面已关闭，请重新检查。')
                    if self._gpu_plans:
                        raise RuntimeError('请先关闭上一份确认名单。')
                    timer.start()
                    self._gpu_plans[token] = dict(plan=plan, ui_id=ui_id, timer=timer,
                                                  deadline=time.monotonic() + GPU_PLAN_TTL,
                                                  op_id=op_id, release_ui=release)
                plan = None
                return result
        except Exception as exc:
            return self._gpu_failure(op_id, 'preview', exc)
        finally:
            if plan is not None:
                plan.close()

    def _take_gpu_job(self, token, choices, ui_id):
        with self._lock:
            job = self._gpu_plans.get(token)
            if not job or job['ui_id'] != ui_id or ui_id != self._ui_id:
                raise RuntimeError('窗口或计划已失效，请重新检查。')
            self._gpu_plans.pop(token)
            job['timer'].cancel()
            job['ui_proc'] = self._ui_proc
            job['was_visible'] = self.main_shown and not self._ui_minimized
        try:
            if self.closing or time.monotonic() >= job['deadline']:
                raise RuntimeError('关闭计划已失效，请重新检查。')
            self._mod('gpu_cleanup').validate_choices(job['plan'].items, choices)
            if job['release_ui']:
                if not getattr(self.tray, 'available', False):
                    raise RuntimeError('托盘不可用，无法暂时关闭界面。')
                if not self._ipc.has_event_client and job['ui_proc'] and job['ui_proc'].poll() is None:
                    raise RuntimeError('界面通信已断开，请重新打开 Vagus。')
            return job
        except Exception:
            job['plan'].close()
            raise

    def _release_gpu_ui(self, job):
        proc = job['ui_proc']
        if proc is None:
            raise RuntimeError('无法确认原界面进程。')
        if proc.poll() is None:
            sent = self._ipc.push_event({'type': 'close'}, ui_id=job['ui_id'])
            if not sent and proc.poll() is None:
                raise RuntimeError('无法通知界面退出，未关闭其他应用。')
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            raise RuntimeError('界面未在 3 秒内退出，未关闭其他应用。') from None

    def gpu_execute_off(self, token, choices, *, ui_id=None, accept=None):
        if ui_id is None and accept is None:
            ui_id = self._ui_id
        with self._lock:
            op_id = (self._gpu_plans.get(token) or {}).get('op_id') or uuid.uuid4().hex
        try:
            with self._gpu_operation(settle=True):
                job = self._take_gpu_job(token, choices, ui_id)
                try:
                    return self._run_gpu_job(job, choices, accept)
                finally:
                    job['plan'].close()
        except Exception as exc:
            return self._gpu_failure(op_id, 'preflight', exc)

    def _run_gpu_job(self, job, choices, accept):
        op_id = job['op_id']
        release = job['release_ui']
        plan_action = getattr(job['plan'], 'action', 'cut')
        if plan_action not in ('release', 'disable', 'cut'):
            plan_action = 'cut'
        if release and (accept is None or not accept({'ok': True, 'accepted': True, 'op_id': op_id})):
            return self._gpu_failure(op_id, 'ui_release', '界面未收到接管确认，已取消操作。', action=plan_action)
        try:
            res = job['plan'].execute(acknowledged=True, choices=choices,
                                      release_ui=(lambda: self._release_gpu_ui(job)) if release else None)
            self._settle_gpu_result(res)
            ok = res['success'] is True
            out_action = res.get('action') or plan_action
            summary = res.get('summary') or ('操作已完成。' if ok else '独显操作未完成。')
            out = dict(ok=ok, op_id=op_id, action=out_action, summary=summary,
                       error=None if ok else summary, failed_stage=res.get('failed_stage'),
                       remaining_processes=res.get('remaining_processes') or [],
                       rollback_status=res.get('rollback_status'),
                       recovery_needed=bool(res.get('recovery_needed')),
                       driver_off_verified=bool(res.get('driver_off_verified')),
                       items=res.get('items') or [], stages=res.get('stages') or [],
                       log_path=res.get('log_path'))
            if res.get('retry_plan'):
                out['retry_plan'] = res['retry_plan']
            if not ok:
                self._log_error('gpu', out)
        except Exception as exc:
            out = self._gpu_failure(op_id, 'unknown', exc, action=plan_action, recovery_needed=True)
        if not release:
            out['status'] = self.get_gpu_status(False)
        else:
            proc = job['ui_proc']
            if proc is not None and proc.poll() is None:
                self._push_event({'type': 'gpu_job_result', 'result': out})
            else:
                self._last_gpu_result = out
                if out.get('recovery_needed'):
                    self._gpu_open_pending = False
                    if getattr(self.tray, 'available', False):
                        self.tray.notify_gpu_recovery()
                elif job['was_visible'] and not (out.get('ok') and out.get('action') == 'release'):
                    self._gpu_open_pending = True
        return _json_safe(out)

    def gpu_cancel_off(self, token):
        with self._lock:
            rec = self._gpu_plans.pop(token, None)
        if rec is not None:
            timer = rec.get('timer') if isinstance(rec, dict) else None
            if timer is not None:
                timer.cancel()
            try:
                (rec['plan'] if isinstance(rec, dict) else rec).close()
            except Exception:
                pass
        return {'ok': True}

    def gpu_restore(self):
        op_id = uuid.uuid4().hex
        try:
            with self._gpu_operation(settle=True):
                res = self._mod('gpu_switch').restore(self._mod('gpu_runtime'))
                self._settle_gpu_result(res)
                op_id = res.get('op_id') or op_id
                status = self.get_gpu_status(False)
                if not res.get('success'):
                    stage = 'restore_' + res['failed_stage'] if res.get('failed_stage') else 'restore'
                    return self._gpu_failure(op_id, stage, res.get('summary') or '恢复未完成。',
                                             'restore', status=status, recovery_needed=True)
                self._last_gpu_result = None
                return _json_safe(dict(ok=True, summary=res['summary'], status=status,
                                       warnings=res.get('warnings') or []))
        except Exception as exc:
            return self._gpu_failure(op_id, 'restore', exc, 'restore', recovery_needed=True)

    def gpu_cut_gpio_only(self):
        try:
            with self._gpu_operation():
                rec = self._mod('gpu_runtime').snapshot(include_activity=False)
                if rec.get('cut_supported') is not True:
                    raise RuntimeError(rec.get('cut_driver_reason') or '当前机型不支持专属 GPIO 关电。')
                res = self._mod('gpu_power').cut_gpio_only()
            return _json_safe({'ok': True, 'summary': (res or {}).get('summary', 'GPIO 关电完成。'), 'status': self.get_gpu_status()})
        except Exception as exc:
            err = RuntimeError(str(exc))
            err.gpio_attempted = bool(getattr(exc, 'gpio_attempted', False))
            return self._gpu_failure(uuid.uuid4().hex, 'power', err, 'gpio_only',
                                     status=self.get_gpu_status(False), recovery_needed=err.gpio_attempted)

    def gpu_restore_services(self):
        try:
            with self._gpu_operation(settle=True):
                res = self._mod('gpu_switch').restore_services(self._mod('gpu_runtime'))
            if not res.get('success'):
                return self._gpu_failure(uuid.uuid4().hex, 'restore', res.get('summary') or '服务未恢复。',
                                         'services', recovery_needed=True)
            return _json_safe(dict(ok=True, summary=res.get('summary'), status=self.get_gpu_status(False)))
        except Exception as exc:
            return self._gpu_failure(uuid.uuid4().hex, 'restore', exc, 'services', recovery_needed=True)

    def gpu_preferences_backup(self):
        try:
            mod = self._mod('gpu_preferences')
            entries = mod.backup_entries()
            return _json_safe({'ok': True, 'entries': entries, 'count': len(entries)})
        except Exception as exc:
            return {'ok': False, 'entries': [], 'count': 0, 'error': _short_err(exc)}

    def restore_gpu_preferences(self, keys=None):
        if keys is not None and (not isinstance(keys, (list, tuple)) or not keys):
            return {'ok': False, 'error': '请先选择需要恢复的图形偏好。', 'restored': 0,
                    'conflicts': 0, 'remaining': None}
        try:
            res = self._mod('gpu_preferences').restore(keys=list(keys) if keys is not None else None)
            return _json_safe({'ok': not bool(res.get('conflicts')) and not res.get('error'),
                               'summary': res.get('summary', ''), 'restored': res.get('restored', 0),
                               'conflicts': res.get('conflicts', 0), 'remaining': res.get('remaining', 0),
                               'results': res.get('results', []),
                               'error': None if not res.get('conflicts') else '部分图形偏好已被外部修改，已保留当前值。'})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def get_displays(self):
        try:
            snap = _json_safe(self._mod('display_refresh').snapshot())
            snap['pending'] = self._display_projection()
            return snap
        except Exception as exc:
            return {'displays': [], 'primary': None, 'note': _short_err(exc), 'pending': self._display_projection()}

    def _display_projection(self):
        with self._display_lock:
            pending = self._display_pending
            if not pending:
                return None
            return {'token': pending['token'], 'device': pending['device'],
                    'target_hz': pending['target_hz'],
                    'remaining_ms': max(0, int((pending['deadline'] - time.monotonic()) * 1000)),
                    'last_error': pending.get('last_error') or ''}

    def _display_revert_locked(self, reason, *, token=None):
        pending = self._display_pending
        if pending is None or (token is not None and pending['token'] != token):
            return {'ok': False, 'expired': True, 'error': '刷新率确认已结束或请求已失效。'}
        try:
            out = self._mod('display_refresh').revert(pending['transaction'])
        except Exception as exc:
            if getattr(exc, 'transaction_closed', False):
                timer = pending.get('timer')
                if timer is not None:
                    timer.cancel()
                self._display_pending = None
                return {'ok': False, 'expired': True, 'error': _short_err(exc)}
            pending['last_error'] = _short_err(exc)
            return {'ok': False, 'error': '恢复原刷新率失败，请重试：' + _short_err(exc),
                    'token': pending['token'], 'remaining_ms': max(0, int((pending['deadline'] - time.monotonic()) * 1000)),
                    'last_error': pending['last_error']}
        timer = pending.get('timer')
        if timer is not None:
            timer.cancel()
        self._display_pending = None
        return {'ok': True, 'token': pending['token'], 'current_hz': out.get('current_hz'),
                'reverted': True, 'reason': reason}

    def _display_timeout(self, token):
        if self.closing:
            return
        with self._display_lock:
            pending = self._display_pending
            if pending is None or pending['token'] != token:
                return
            out = self._display_revert_locked('timeout', token=token)
        self._push_event({'type': 'display_result', 'ok': bool(out.get('ok')),
                          'token': token, 'expired': True, 'reverted': bool(out.get('ok')),
                          'current_hz': out.get('current_hz'),
                          'error': out.get('error') or ''})
        if out.get('ok'):
            self._push_event({'type': 'toast', 'text': '刷新率确认超时，已恢复原刷新率。', 'kind': 'warn'})

    def apply_display_rate(self, device, hz, ui_id=None):
        ui_id = self._ui_id if ui_id is None else ui_id
        with self._display_lock:
            try:
                if self.closing:
                    return {'ok': False, 'error': '程序正在退出。'}
                if self._gpu_switching:
                    return {'ok': False, 'error': '独显切换期间不能调整刷新率。'}
                if self._display_pending is not None:
                    return {'ok': False, 'error': '请先确认或撤销当前刷新率预览。'}
                mod = self._mod('display_refresh')
                try:
                    snap = mod.snapshot()
                except Exception:
                    snap = None
                target = int(hz)
                if isinstance(snap, dict):
                    for row in snap.get('displays') or []:
                        if row.get('device') == str(device) and row.get('current_hz') == target:
                            return {'ok': True, 'skipped': True, 'current_hz': target, 'token': None,
                                    'summary': f'当前已是 {target} Hz。'}
                res = mod.apply(str(device), target)
                token = uuid.uuid4().hex
                timer = threading.Timer(DISPLAY_CONFIRM_SECONDS, self._display_timeout, args=(token,))
                timer.daemon = True
                try:
                    timer.start()
                except Exception as exc:
                    try:
                        mod.revert(res['previous'])
                    except Exception:
                        pass
                    return {'ok': False, 'error': '无法启动确认计时器，已恢复原刷新率：' + _short_err(exc)}
                self._display_pending = {'token': token, 'transaction': res['previous'],
                                         'device': str(device), 'target_hz': target,
                                         'deadline': time.monotonic() + DISPLAY_CONFIRM_SECONDS,
                                         'timer': timer, 'ui_id': ui_id, 'last_error': ''}
                if ui_id != self._ui_id or not self.main_shown:
                    self._display_revert_locked('detached', token=token)
                    return {'ok': False, 'error': '窗口已关闭，已恢复原刷新率。'}
                return {'ok': True, 'token': token, 'target_hz': target,
                        'remaining_ms': int(DISPLAY_CONFIRM_SECONDS * 1000)}
            except Exception as exc:
                return {'ok': False, 'error': _short_err(exc)}

    def keep_display_rate(self, token):
        with self._display_lock:
            pending = self._display_pending
            if pending is None or pending['token'] != token:
                return {'ok': False, 'expired': True, 'error': '刷新率确认已结束或请求已失效。'}
            if time.monotonic() > pending['deadline']:
                out = self._display_revert_locked('expired', token=token)
                return {'ok': False, 'expired': True,
                        'error': '确认已超时，已恢复原刷新率。' if out.get('ok') else out.get('error')}
            try:
                out = self._mod('display_refresh').keep(pending['transaction'])
            except Exception as exc:
                if getattr(exc, 'transaction_closed', False):
                    timer = pending.get('timer')
                    if timer is not None:
                        timer.cancel()
                    self._display_pending = None
                    return {'ok': False, 'expired': True, 'error': _short_err(exc)}
                pending['last_error'] = _short_err(exc)
                return {'ok': False, 'error': _short_err(exc),
                        'remaining_ms': max(0, int((pending['deadline'] - time.monotonic()) * 1000))}
            timer = pending.get('timer')
            if timer is not None:
                timer.cancel()
            self._display_pending = None
            return {'ok': True, 'current_hz': out.get('current_hz')}

    def revert_display_rate(self, token):
        with self._display_lock:
            pending = self._display_pending
            if pending is None or pending['token'] != token:
                return {'ok': False, 'expired': True, 'error': '刷新率确认已结束或请求已失效。'}
            return self._display_revert_locked('user', token=token)

    def get_brightness(self, force=False):
        try:
            mod = self._mod('display_brightness')
            st = mod.snapshot(force=bool(force)) if hasattr(mod, 'snapshot') else mod.snapshot()
            return _json_safe(st)
        except Exception as exc:
            return {'available': False, 'percent': None, 'instance': None, 'levels': [], 'reason': _short_err(exc)}

    def set_brightness(self, percent, instance=None):
        try:
            st = self._mod('display_brightness').set_brightness(int(percent), instance=instance)
            return _json_safe({'ok': True, 'state': st})
        except Exception as exc:
            rb = getattr(exc, 'readback', None)
            return _json_safe({'ok': False, 'error': _short_err(exc), 'state': rb})

    def get_power_mode(self):
        try:
            snap = self._mod('quick_power').snapshot()
            return _json_safe(snap)
        except Exception as exc:
            return {'error': _short_err(exc)}

    def get_overlay_guid(self):
        try:
            return _json_safe({'ok': True, 'overlay_guid': self._mod('cpu_power').get_overlay_guid()})
        except Exception as exc:
            return {'ok': False, 'overlay_guid': None, 'error': _short_err(exc)}

    def set_power_mode(self, guid):
        self._cancel_resume_timer()
        try:
            res = self._mod('quick_power').set_power_mode(guid)
            return _json_safe({'ok': True, 'overlay_guid': guid, 'summary': (res or {}).get('summary', '调度模式已切换。')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def get_cooling_snapshot(self):
        blade, pad = {}, {}
        try:
            blade = self._mod('blade_control').snapshot()
        except Exception as exc:
            blade = {'available': False, 'error': _short_err(exc)}
        try:
            pad = self._pad().snapshot()
        except Exception as exc:
            pad = {'available': False, 'error': _short_err(exc)}
        return _json_safe({'blade': blade, 'pad': pad})

    def get_pad_snapshot(self):
        try:
            return _json_safe(self._pad().snapshot())
        except Exception as exc:
            return {'available': False, 'error': _short_err(exc)}

    def set_blade_fans(self, mode, cpu_rpm=None, gpu_rpm=None):
        bc = self._mod('blade_control')
        try:
            if int(mode) == 0:
                bc.set_fans(0)
            else:
                bc.set_fans(1, int(cpu_rpm), int(gpu_rpm))
            return _json_safe({'ok': True, 'blade': bc.snapshot_features(('fans',)),
                               'summary': '风扇设置已写入并读回。'})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'blade': bc.snapshot_features(('fans',))})

    def set_blade_quiet(self):
        bc = self._mod('blade_control')
        try:
            bc.set_quiet()
            return _json_safe({'ok': True, 'blade': bc.snapshot(), 'summary': '已切换静音自动温控。'})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_fan_owner(self, acquire):
        bc = self._mod('blade_control')
        try:
            res = bc.set_fan_control_owner(bool(acquire))
            return _json_safe({'ok': True, 'blade': bc.snapshot(), 'summary': (res or {}).get('summary', '接管状态已更新。')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_blade_levels(self, cpu, gpu):
        bc = self._mod('blade_control')
        try:
            bc.set_levels(int(cpu), int(gpu))
            return _json_safe({'ok': True, 'blade': bc.snapshot_features(('levels', 'performance')), 'summary': 'CPU/GPU 档位已应用。'})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_kb_brightness(self, percent):
        try:
            self._mod('blade_control').set_keyboard_brightness(int(percent))
            return {'ok': True, 'percent': int(percent)}
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_kb_effect(self, mode, color=None, color2=None, direction=None):
        try:
            self._mod('blade_control').set_keyboard_effect(str(mode), color=color, color2=color2, direction=direction)
            return {'ok': True}
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_logo_lighting(self, mode):
        bc = self._mod('blade_control')
        try:
            bc.set_logo_lighting(str(mode))
            label = bc.LOGO_MODE_LABELS.get(str(mode), str(mode))
            return _json_safe({
                'ok': True,
                'blade': bc.snapshot_features(('logo_lighting',)),
                'summary': f'后盖 Logo 灯光已设为{label}。',
            })
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_logo_brightness(self, percent):
        bc = self._mod('blade_control')
        try:
            pct = int(percent)
            bc.set_logo_brightness(pct)
            return _json_safe({
                'ok': True,
                'percent': pct,
                'blade': bc.snapshot_features(('logo_brightness',)),
                'summary': f'后盖 Logo 亮度已设为 {pct}%。',
            })
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_linked_brightness(self, percent):
        """Stage 1 lighting linkage: write keyboard and pad brightness concurrently."""
        pct = max(0, min(100, int(percent)))
        bc = self._mod('blade_control')
        pad = self._pad()
        errors = {}
        pad_snap = None
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_kb = pool.submit(bc.set_keyboard_brightness, pct)
            f_pad = pool.submit(pad.set_brightness, pct)
            try:
                f_kb.result()
            except Exception as exc:
                errors['keyboard'] = _short_err(exc)
            try:
                f_pad.result()
            except Exception as exc:
                errors['pad'] = _short_err(exc)
        try:
            pad_snap = pad.snapshot(features=('lighting',))
        except Exception:
            pass
        if not errors:
            summary = f'键盘与底座亮度已同步为 {pct}%'
        else:
            summary = '部分未同步：' + '；'.join(f'{k}: {v}' for k, v in errors.items())
        return _json_safe({'ok': not errors, 'percent': pct, 'errors': errors, 'pad': pad_snap, 'summary': summary})

    def set_linked_lighting(self, mode, brightness=None, color=None, color2=None, direction=None):
        """Stage 1 lighting linkage: dispatch firmware effect packets concurrently (0% idle CPU)."""
        mode = str(mode)
        eff_map = {'off': 0, 'static': 1, 'breathing': 2, 'spectrum': 3, 'wave': 4}
        if mode not in eff_map:
            return {'ok': False, 'error': '不支持的联动灯效。'}
        eff_id = eff_map[mode]
        rgb = tuple(int(c) for c in (color or (68, 214, 44)))
        rgb2 = tuple(int(c) for c in color2) if color2 else None
        dir_val = int(direction) if direction in (1, 2) else 2
        bc = self._mod('blade_control')
        pad = self._pad()
        if brightness is None:
            try:
                b_raw = pad.snapshot(features=('lighting',)).get('features', {}).get('lighting', {}).get('brightness')
                bright = int(b_raw) if isinstance(b_raw, (int, float)) else 100
            except Exception:
                bright = 100
        else:
            bright = max(0, min(100, int(brightness)))
        bright = max(0, min(100, bright))

        errors = {}
        pad_snap = None

        def _kb():
            if brightness is not None:
                bc.set_keyboard_brightness(bright)
            bc.set_keyboard_effect(
                mode,
                color=list(rgb) if mode in ('static', 'breathing') else None,
                color2=list(rgb2) if mode == 'breathing' and rgb2 else None,
                direction=dir_val if mode == 'wave' else None,
            )

        def _pad():
            pad.set_lighting(bright, eff_id, rgb, dir_val)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_kb = pool.submit(_kb)
            f_pad = pool.submit(_pad)
            try:
                f_kb.result()
            except Exception as exc:
                errors['keyboard'] = _short_err(exc)
            try:
                f_pad.result()
            except Exception as exc:
                errors['pad'] = _short_err(exc)
        try:
            pad_snap = pad.snapshot(features=('lighting',))
        except Exception:
            pass
        if not errors:
            summary = '键盘与底座灯效已同步下发。'
        else:
            summary = '部分未同步：' + '；'.join(f'{k}: {v}' for k, v in errors.items())
        return _json_safe({'ok': not errors, 'errors': errors, 'pad': pad_snap, 'summary': summary})

    # ---- G-Helper style Razer native services & processes suite ----
    def _razer_protected(self, name):
        return name == 'thx_rznb11_service'

    def get_razer_services_status(self):
        sm = self._mod('service_manager')
        bc = self._mod('background_cleanup')
        services = []
        can_restore = False
        err = None
        try:
            snap = sm.snapshot()
            for row in (snap.get('services') or []):
                if row.get('category') != 'Razer':
                    continue
                is_prot = self._razer_protected(row.get('name'))
                services.append({
                    **row,
                    'protected': is_prot,
                    'state_label': sm.STATES.get(row.get('state'), '未知') if row.get('available') else '不可读',
                    'start_label': sm.START_TYPES.get(row.get('start_type'), '未知') if row.get('available') else '—',
                })
            can_restore = any(r.get('backed_up') and not r.get('protected') and not r.get('fan_owned')
                              for r in services)
        except Exception as exc:
            err = _short_err(exc)
        procs = []
        try:
            ps = bc.scan()
            procs = [r for r in (ps.get('processes') or []) if r.get('category') == 'Razer']
        except Exception as exc:
            err = err or _short_err(exc)
        fan_owner_managed = False
        try:
            owner_snap = self._mod('fan_control_owner').Controller().snapshot()
            fan_owner_managed = bool(owner_snap.get('managed'))
        except Exception:
            pass
        run_entries, run_backed_up, run_error = [], False, None
        try:
            run_entries = _read_razer_run_entries()
            if os.name == 'nt':
                reg = __import__('winreg')
                try:
                    data = _load_razer_run_backup(RAZER_RUN_BACKUP, reg)
                    run_backed_up = bool(data['entries'])
                except ValueError as exc:
                    run_error = _short_err(exc)
                    run_backed_up = RAZER_RUN_BACKUP.exists()
            else:
                run_backed_up = RAZER_RUN_BACKUP.exists()
        except Exception as exc:
            run_error = _short_err(exc)
        running_svcs = sum(1 for r in services if not r.get('protected') and r.get('available') and r.get('state') == 4)
        disabled_svcs = sum(1 for r in services if not r.get('protected') and r.get('available') and r.get('start_type') == 4)
        return _json_safe({
            'services': services,
            'procs': procs,
            'run_entries': run_entries,
            'run_count': len(run_entries),
            'running_count': running_svcs,
            'disabled_count': disabled_svcs,
            'proc_count': len(procs),
            'can_restore': can_restore or run_backed_up,
            'fan_owner_managed': fan_owner_managed,
            'run_backup_error': run_error,
            'error': err,
        })

    def stop_razer_suite(self, disable_autostart=True):
        import service_manager as sm
        bc = self._mod('background_cleanup')
        disable = bool(disable_autostart)
        status_before = self.get_razer_services_status()
        fan_managed = bool(status_before.get('fan_owner_managed'))
        svc_targets, skipped_msgs = [], []
        fan_skipped = False
        for row in status_before.get('services') or []:
            if row.get('protected') or not row.get('available'):
                continue
            name = row['name']
            if name == sm.FAN_SERVICE and (fan_managed or row.get('fan_owned')):
                fan_skipped = True
                continue
            state, start_type = row.get('state'), row.get('start_type')
            if state == 4 and start_type == 4:
                skipped_msgs.append(f'{row.get("label") or name} 已禁用但仍在运行，已跳过')
                continue
            if state == 4 or (disable and start_type != 4 and state in (1, 4)):
                svc_targets.append(name)
        if fan_skipped:
            skipped_msgs.append('雷蛇 Game Manager：风扇接管中，已跳过')
        svc_ok, svc_skip, svc_fail = 0, 0, []
        if svc_targets:
            res = sm.stop_selected(svc_targets, persistent=disable)
            for item in (res or {}).get('results') or []:
                if item.get('skipped'):
                    svc_skip += 1
                    skipped_msgs.append(str(item.get('reason') or f"{item.get('name')}：已跳过"))
                elif item.get('success'):
                    svc_ok += 1
                else:
                    svc_fail.append(f"{item.get('name')}: {item.get('error')}")

        proc_summary, proc_fail, proc_skipped = '', [], 0
        try:
            ps = bc.scan()
            proc_rows = [r for r in (ps.get('processes') or []) if r.get('category') == 'Razer']
            if proc_rows:
                pres = bc.stop_processes(ps.get('scan_id'), [r['pid'] for r in proc_rows], exact=True)
                proc_summary = (pres or {}).get('summary') or ''
                proc_skipped = int((pres or {}).get('skipped') or 0)
                proc_fail = [f"{r.get('name')} (PID {r.get('pid')}): {r.get('error')}"
                             for r in (pres or {}).get('results') or []
                             if not r.get('success') and not r.get('skipped')]
        except Exception as exc:
            proc_summary = '雷蛇进程处理未完成：' + _short_err(exc)
            proc_fail = [_short_err(exc)]

        run_res = {'removed': [], 'conflicts': [], 'errors': [], 'backed_up': 0}
        run_summary = '未修改登录自启项'
        if disable:
            try:
                run_res = _backup_and_remove_razer_run()
            except Exception as exc:
                run_res = {'removed': [], 'conflicts': [], 'errors': [_short_err(exc)], 'backed_up': 0}
            run_summary = f'登录自启项移除 {len(run_res.get("removed") or [])} 条'
            if run_res.get('conflicts'):
                run_summary += f'，{len(run_res["conflicts"])} 条因同名异值已跳过'
            if run_res.get('errors'):
                run_summary += '，未完成：' + '；'.join(run_res['errors'][:2])

        status_after = self.get_razer_services_status()
        parts = []
        if svc_targets:
            action_lbl = '已停止并禁用' if disable else '已停止'
            parts.append(f'{action_lbl} {svc_ok}/{len(svc_targets)} 个雷蛇服务')
        if proc_summary:
            parts.append(proc_summary.rstrip('。'))
        parts.append(run_summary)
        if skipped_msgs:
            parts.append('已跳过：' + '；'.join(skipped_msgs))
        failures = svc_fail + proc_fail + list(run_res.get('errors') or [])
        if failures:
            parts.append('未完成：' + '；'.join(failures[:4]))
        ok = not failures
        return _json_safe({
            'ok': ok,
            'summary': '；'.join(parts) + '。',
            'error': None if ok else '；'.join(failures[:4]),
            'status': status_after,
            'results': {
                'services': {'ok': svc_ok, 'skipped': svc_skip + (1 if fan_skipped else 0), 'failed': svc_fail},
                'processes': {'failed': proc_fail, 'skipped': proc_skipped, 'summary': proc_summary},
                'autorun': run_res,
            },
        })

    def restore_razer_suite(self):
        import service_manager as sm
        from contextlib import nullcontext
        lock = getattr(sm, 'LOCK', None)
        ctx = lock if lock is not None else nullcontext()
        with ctx:
            names = [
                name for name, meta in getattr(sm, 'SERVICE_META', {}).items()
                if meta.get('category') == 'Razer' and not self._razer_protected(name)
            ]
            res = sm.restore_selected(names)
            results = (res or {}).get('results') or []
            ok_cnt = sum(1 for r in results if r.get('success') and not r.get('skipped'))
            skip_cnt = sum(1 for r in results if r.get('skipped'))
            fail = [f"{r.get('name')}: {r.get('error')}" for r in results
                    if not r.get('success') and not r.get('skipped')]
            run_res = {'restored': [], 'conflicts': [], 'errors': []}
            try:
                run_res = _restore_razer_run()
            except Exception as exc:
                run_res['errors'] = [_short_err(exc)]
        status_after = self.get_razer_services_status()
        parts = []
        if results:
            if fail:
                parts.append(f'已恢复 {ok_cnt}/{len(results)} 个雷蛇服务')
            elif ok_cnt:
                parts.append(f'已恢复 {ok_cnt} 个雷蛇服务并核对原启动类型')
            if skip_cnt:
                parts.append(f'跳过 {skip_cnt} 个（风扇接管中）')
        if run_res.get('restored'):
            parts.append(f'已恢复 {len(run_res["restored"])} 条注册表自启项')
        if run_res.get('conflicts'):
            parts.append(f'{len(run_res["conflicts"])} 条自启项被外部修改，保留当前值')
        failures = fail + list(run_res.get('errors') or [])
        if failures:
            parts.append('未完成：' + '；'.join(failures[:4]))
        ok = not failures
        summary = ('；'.join(parts) + '。') if parts else '没有需要恢复的雷蛇服务、进程或自启项。'
        return _json_safe({
            'ok': ok,
            'summary': summary,
            'error': None if ok else '；'.join(failures[:4]),
            'status': status_after,
            'results': {'services': results, 'autorun': run_res},
        })

    def open_installed_apps(self):
        try:
            os.startfile('ms-settings:appsfeatures')
            return {'ok': True}
        except OSError as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def blade_restore(self, only=None):
        bc = self._mod('blade_control')
        try:
            scope = None
            if only is not None:
                if not isinstance(only, (list, tuple)):
                    return {'ok': False, 'error': '恢复范围格式无效。'}
                scope = tuple(str(item) for item in only)
            if scope is not None:
                snap_now = bc.snapshot()
                available = set(snap_now.get('restore_features') or [])
                scope = tuple(item for item in scope if item in available)
                if not scope:
                    return _json_safe({'ok': True, 'blade': snap_now, 'summary': '所选范围内没有可恢复的项目。',
                                       'skipped': True, 'restore_features': snap_now.get('restore_features', [])})
                res = bc.restore(only=scope)
            else:
                res = bc.restore()
            errs = (res or {}).get('errors') or {}
            snap = bc.snapshot()
            label_scope = scope is not None
            if errs:
                summary = '部分未恢复：' + '；'.join(f'{key}：{value}' for key, value in errs.items()) + '。'
            else:
                if label_scope and set(scope) <= {'keyboard_brightness', 'keyboard_effect', 'logo_lighting', 'logo_brightness'}:
                    summary = '所选灯光设置已恢复并读回。'
                elif label_scope:
                    summary = '所选散热与性能设置已恢复并读回。'
                else:
                    summary = '原设置已恢复并读回。'
            return _json_safe({'ok': not errs, 'blade': snap, 'errors': errs, 'summary': summary,
                               'restore_features': snap.get('restore_features', [])})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_pad_fan(self, mode, rpm=None):
        pad = self._pad()
        try:
            res = pad.set_fan(str(mode), int(rpm) if rpm is not None else None)
            self._sync_sampling()
            return _json_safe({'ok': True, 'pad': pad.snapshot(), 'summary': (res or {}).get('summary', '底座风扇已更新。')})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'pad': pad.snapshot()})

    def set_pad_curve(self, points, apply=False):
        pad = self._pad()
        try:
            if not isinstance(points, (list, tuple)):
                return {'ok': False, 'error': '曲线点格式无效。'}
            norm = [[int(p[0]), int(p[1])] for p in points]
            saved = pad.set_curve(norm, apply=False)
            out = {'ok': True, 'saved': True, 'applied': False, 'pad': pad.snapshot(),
                   'summary': (saved or {}).get('summary', '曲线已保存。')}
            if apply:
                try:
                    res = pad.set_fan('curve')
                    self._sync_sampling()
                    out.update(applied=True, pad=pad.snapshot(), ok=True,
                               summary=(res or {}).get('summary', '自定义曲线已启用。'))
                except Exception as exc:
                    out.update(ok=False, applied=False, error='曲线已保存，应用失败：' + _short_err(exc),
                               summary='曲线已保存，应用失败：' + _short_err(exc),
                               pad=pad.snapshot())
            return _json_safe(out)
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_pad_brightness(self, percent):
        pad = self._pad()
        try:
            pad.set_brightness(int(percent))
            return _json_safe({'ok': True, 'pad': pad.snapshot(features=('lighting',))})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def set_pad_lighting(self, brightness, effect_id, color, direction):
        pad = self._pad()
        try:
            pad.set_lighting(int(brightness), int(effect_id), tuple(int(c) for c in color), int(direction))
            return _json_safe({'ok': True, 'pad': pad.snapshot(features=('lighting',))})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def pad_restore(self):
        pad = self._pad()
        try:
            res = pad.restore()
            self._sync_sampling()
            return _json_safe({'ok': True, 'pad': pad.snapshot(), 'summary': (res or {}).get('summary', '底座已恢复。')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def get_cpu_snapshot(self):
        try:
            cp = self._mod('cpu_power')
            rec = cp.snapshot()
            live = self._mod('quick_power').current_scope()
            overlay = cp.get_overlay_guid() if hasattr(cp, 'get_overlay_guid') else rec.get('overlay_guid')
            if isinstance(rec, dict) and overlay is not None:
                rec = {**rec, 'overlay_guid': overlay}
            return _json_safe({'record': rec, 'live_scope': live,
                               'overlay_guid': overlay})
        except Exception as exc:
            return {'error': _short_err(exc)}

    def apply_cpu_field(self, scope, values, plan_guid, overlay_guid=None):
        cp = self._mod('cpu_power')
        self._cancel_resume_timer()
        try:
            if overlay_guid is None:
                overlay_guid = cp.get_overlay_guid() if hasattr(cp, 'get_overlay_guid') else 'unchecked'
            cp.apply(str(scope), {k: int(v) for k, v in values.items()},
                     plan_guid=plan_guid, overlay_guid=overlay_guid)
            return _json_safe({'ok': True, 'record': cp.snapshot(), 'summary': '策略已写入并读回。'})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cp.snapshot()})

    def apply_cpu_preset(self, name, scope):
        qp = self._mod('quick_power')
        cp = self._mod('cpu_power')
        self._cancel_resume_timer()
        try:
            res = qp.apply_preset(str(name), scope=str(scope))
            return _json_safe({'ok': True, 'record': cp.snapshot(), 'summary': (res or {}).get('summary', '方案已应用。')})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cp.snapshot()})

    def restore_cpu(self, scope, plan_guid, overlay_guid=None):
        cp = self._mod('cpu_power')
        self._cancel_resume_timer()
        try:
            if overlay_guid is None:
                overlay_guid = cp.get_overlay_guid() if hasattr(cp, 'get_overlay_guid') else 'unchecked'
            if hasattr(cp, 'restore'):
                try:
                    res = cp.restore(str(scope), plan_guid=plan_guid, overlay_guid=overlay_guid)
                except TypeError:
                    res = cp.restore(str(scope), plan_guid=plan_guid)
            msg = '已恢复可确认的首次原值；外部修改项已保留。' if (res or {}).get('conflicts') else '已恢复首次原值。'
            return _json_safe({'ok': True, 'record': cp.snapshot(), 'summary': msg})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cp.snapshot()})

    def get_curve_snapshot(self):
        try:
            return _json_safe({'record': self._mod('cpu_curve').snapshot()})
        except Exception as exc:
            return {'record': {'ready': False, 'reason': _short_err(exc)}}

    def apply_curve(self, value):
        cc = self._mod('cpu_curve')
        try:
            cc.apply_all_core(int(value))
            return _json_safe({'ok': True, 'record': cc.snapshot(), 'summary': f'已发送全核 CO {int(value)}。'})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cc.snapshot()})

    def reset_curve(self):
        cc = self._mod('cpu_curve')
        try:
            cc.reset()
            return _json_safe({'ok': True, 'record': cc.snapshot(), 'summary': '已恢复默认曲线 0。'})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cc.snapshot()})

    def launch_pawnio_installer(self):
        try:
            path = self._mod('cpu_curve').verified_installer()
            subprocess.Popen([str(path)], shell=False)
            return {'ok': True}
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def uninstall_pawnio(self):
        cc = self._mod('cpu_curve')
        try:
            path = cc.verified_installer()
            proc = subprocess.Popen([str(path), '-uninstall'], shell=False)
            code = proc.wait()
            if code not in (0, 3010):
                raise RuntimeError(f'官方卸载器退出码 {code}')
            return _json_safe({'ok': True, 'record': cc.snapshot(),
                               'summary': '卸载完成，请重启系统。' if code == 3010 else 'PawnIO 已卸载。'})
        except Exception as exc:
            return _json_safe({'ok': False, 'error': _short_err(exc), 'record': cc.snapshot()})

    def get_ram_status(self):
        try:
            return _json_safe(self._mod('memory_booster').memory_status())
        except Exception as exc:
            return {'available': False, 'error': _short_err(exc)}

    def _self_pids(self):
        pids = {os.getpid()}
        try:
            import psutil
            pids.update(child.pid for child in psutil.Process().children(recursive=True))
            if self._ui_proc is not None and self._ui_proc.poll() is None:
                pids.add(self._ui_proc.pid)
                try:
                    pids.update(child.pid for child in psutil.Process(self._ui_proc.pid).children(recursive=True))
                except Exception:
                    pass
        except Exception:
            if self._ui_proc is not None and self._ui_proc.poll() is None:
                pids.add(self._ui_proc.pid)
        return sorted(pids)

    def release_memory(self, mode='standard'):
        try:
            res = self._mod('memory_booster').release_memory(mode=str(mode), skip_pids=self._self_pids())
            return _json_safe({'ok': True, 'after': (res or {}).get('after'),
                               'skipped': bool((res or {}).get('skipped')),
                               'summary': (res or {}).get('summary', '内存释放完成。')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def scan_processes(self):
        try:
            ps = self._mod('background_cleanup').scan()
            ram = self._mod('memory_booster').memory_status()
            self._last_procs = list((ps or {}).get('processes') or [])
            self._last_scan_id = (ps or {}).get('scan_id')
            return _json_safe({'ok': True, 'processes': self._last_procs, 'ram': ram,
                               'scan_id': self._last_scan_id, 'error': (ps or {}).get('error')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def stop_processes(self, scan_id, pids):
        bc = self._mod('background_cleanup')
        try:
            if scan_id is None:
                return {'ok': False, 'error': '缺少进程扫描编号，请重新扫描。'}
            res = bc.stop_processes(scan_id, list(pids))
            ps = bc.scan()
            ram = self._mod('memory_booster').memory_status()
            self._last_procs = list((ps or {}).get('processes') or [])
            self._last_scan_id = (ps or {}).get('scan_id')
            failed = int((res or {}).get('failed') or 0)
            ok = failed == 0
            return _json_safe({'ok': ok, 'summary': (res or {}).get('summary', '清理完成。'),
                               'results': (res or {}).get('results') or [],
                               'processes': self._last_procs, 'ram': ram,
                               'scan_id': self._last_scan_id,
                               'error': None if ok else (res or {}).get('summary')})
        except Exception as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def open_logs(self):
        try:
            d = ROOT / 'panel_runs'
            d.mkdir(exist_ok=True)
            os.startfile(str(d))
            return {'ok': True}
        except OSError as exc:
            return {'ok': False, 'error': _short_err(exc)}

    def export_hardware_probe(self, basic=False, output_dir=None, reveal=True):
        import re
        try:
            probe_intel = self._mod('probe_intel')
            start = time.perf_counter()
            report = probe_intel.collect(basic=bool(basic))
            elapsed_ms = round((time.perf_counter() - start) * 1000)
            if isinstance(report, dict):
                report['elapsed_ms'] = elapsed_ms
            text = json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2) + '\n'
            board_slug = re.sub(r'[^A-Za-z0-9_-]+', '', str((report or {}).get('baseboard') or ''))[:24] or 'unknown'
            stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime())
            target_dir = Path(output_dir) if output_dir is not None else (ROOT / 'panel_runs')
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = None
            for _ in range(3):
                candidate = target_dir / f'vagus-probe-{board_slug}-{stamp}-{secrets.token_hex(2)}.json'
                try:
                    with open(candidate, 'x', encoding='utf-8', newline='\n') as stream:
                        stream.write(text)
                    out_path = candidate
                    break
                except FileExistsError:
                    continue
            if out_path is None:
                raise OSError('未能生成唯一的诊断输出文件名。')
            if reveal and os.name == 'nt':
                try:
                    subprocess.Popen(['explorer.exe', f'/select,{out_path}'])
                except OSError:
                    pass
            intel_info = (report or {}).get('intel') or {}
            devices_info = (report or {}).get('devices') or {}
            board = (report or {}).get('baseboard') or '未知'
            intel_status = intel_info.get('status') or 'skipped'
            return _json_safe({
                'ok': True,
                'path': str(out_path),
                'filename': out_path.name,
                'baseboard': (report or {}).get('baseboard'),
                'bios_version': (report or {}).get('bios_version'),
                'intel_status': intel_status,
                'razer_hid': list(devices_info.get('razer_hid') or []),
                'blade_hid_candidates': list(devices_info.get('blade_hid_candidates') or []),
                'elapsed_ms': elapsed_ms,
                'summary': f'已导出 {out_path.name}（主板 {board} · {intel_status} · {elapsed_ms} ms）',
            })
        except Exception as exc:
            self._log_error('probe.export', exc)
            return {'ok': False, 'error': _short_err(exc)}

    def reset_monitor(self):
        if self.poller is not None and self.poller.sensors is not None:
            self.poller.sensors.reset()
        self._clear_gpu_backoff()
        self._changed.set()
        return {'ok': True}


class Api:
    """Thin public RPC surface exposed to pywebview (no unserializable attrs!)."""

    def __init__(self, ctrl: _AppController):
        self._c = ctrl

    def get_initial_state(self): return self._c.get_initial_state()
    def save_prefs(self, patch): return self._c.save_prefs(patch)
    def set_autostart(self, enabled): return self._c.set_autostart(enabled)
    def toggle_hud(self, show=None): return self._c.toggle_hud(show)
    def set_hud_pref(self, key, value, persist=True): return self._c.set_hud_pref(key, value, persist)
    def show_main(self): return self._c.show_main() or {'ok': True}
    def open_logs(self): return self._c.open_logs()
    def export_hardware_probe(self, basic=False): return self._c.export_hardware_probe(basic=basic)
    def reset_monitor(self): return self._c.reset_monitor()
    def restart_app(self): return self._c.restart_app()
    def exit_app(self): return self._c.exit_app()
    def get_blade_overview(self): return self._c.get_blade_overview()
    def set_device_mode(self, mode, link=False): return self._c.set_device_mode(mode, link)
    def set_charge_limit(self, percent): return self._c.set_charge_limit(percent)
    def get_charge_state(self, force=False): return self._c.get_charge_state(force)
    def set_temp_charge(self, action, expected_id=None): return self._c.set_temp_charge(action, expected_id)
    def get_runtime_status(self): return self._c.get_runtime_status()
    def get_gpu_status(self, include_activity=True): return self._c.get_gpu_status(include_activity)
    def gpu_prepare_off(self): return self._c.gpu_prepare_off()
    def gpu_execute_off(self, token, choices): return self._c.gpu_execute_off(token, choices)
    def gpu_cancel_off(self, token): return self._c.gpu_cancel_off(token)
    def gpu_restore(self): return self._c.gpu_restore()
    def gpu_cut_gpio_only(self): return self._c.gpu_cut_gpio_only()
    def gpu_restore_services(self): return self._c.gpu_restore_services()
    def gpu_preferences_backup(self): return self._c.gpu_preferences_backup()
    def restore_gpu_preferences(self, keys=None): return self._c.restore_gpu_preferences(keys)
    def get_displays(self): return self._c.get_displays()
    def apply_display_rate(self, device, hz): return self._c.apply_display_rate(device, hz)
    def keep_display_rate(self, token): return self._c.keep_display_rate(token)
    def revert_display_rate(self, token): return self._c.revert_display_rate(token)
    def get_brightness(self, force=False): return self._c.get_brightness(force)
    def set_brightness(self, percent, instance=None): return self._c.set_brightness(percent, instance)
    def get_power_mode(self): return self._c.get_power_mode()
    def get_overlay_guid(self): return self._c.get_overlay_guid()
    def set_power_mode(self, guid): return self._c.set_power_mode(guid)
    def get_cooling_snapshot(self): return self._c.get_cooling_snapshot()
    def get_pad_snapshot(self): return self._c.get_pad_snapshot()
    def set_blade_fans(self, mode, cpu_rpm=None, gpu_rpm=None): return self._c.set_blade_fans(mode, cpu_rpm, gpu_rpm)
    def set_blade_quiet(self): return self._c.set_blade_quiet()
    def set_fan_owner(self, acquire): return self._c.set_fan_owner(acquire)
    def set_blade_levels(self, cpu, gpu): return self._c.set_blade_levels(cpu, gpu)
    def set_kb_brightness(self, percent): return self._c.set_kb_brightness(percent)
    def set_kb_effect(self, mode, color=None, color2=None, direction=None): return self._c.set_kb_effect(mode, color, color2, direction)
    def set_logo_lighting(self, mode): return self._c.set_logo_lighting(mode)
    def set_logo_brightness(self, percent): return self._c.set_logo_brightness(percent)
    def set_linked_brightness(self, percent): return self._c.set_linked_brightness(percent)
    def set_linked_lighting(self, mode, brightness=None, color=None, color2=None, direction=None): return self._c.set_linked_lighting(mode, brightness, color, color2, direction)
    def get_razer_services_status(self): return self._c.get_razer_services_status()
    def stop_razer_suite(self, disable_autostart=True): return self._c.stop_razer_suite(disable_autostart)
    def restore_razer_suite(self): return self._c.restore_razer_suite()
    def open_installed_apps(self): return self._c.open_installed_apps()
    def blade_restore(self, only=None): return self._c.blade_restore(only)
    def set_pad_fan(self, mode, rpm=None): return self._c.set_pad_fan(mode, rpm)
    def set_pad_curve(self, points, apply=False): return self._c.set_pad_curve(points, apply)
    def set_pad_brightness(self, percent): return self._c.set_pad_brightness(percent)
    def set_pad_lighting(self, brightness, effect_id, color, direction): return self._c.set_pad_lighting(brightness, effect_id, color, direction)
    def pad_restore(self): return self._c.pad_restore()
    def get_cpu_snapshot(self): return self._c.get_cpu_snapshot()
    def apply_cpu_field(self, scope, values, plan_guid, overlay_guid=None): return self._c.apply_cpu_field(scope, values, plan_guid, overlay_guid)
    def apply_cpu_preset(self, name, scope): return self._c.apply_cpu_preset(name, scope)
    def restore_cpu(self, scope, plan_guid, overlay_guid=None): return self._c.restore_cpu(scope, plan_guid, overlay_guid)
    def get_curve_snapshot(self): return self._c.get_curve_snapshot()
    def apply_curve(self, value): return self._c.apply_curve(value)
    def reset_curve(self): return self._c.reset_curve()
    def launch_pawnio_installer(self): return self._c.launch_pawnio_installer()
    def uninstall_pawnio(self): return self._c.uninstall_pawnio()
    def get_ram_status(self): return self._c.get_ram_status()
    def release_memory(self, mode='standard'): return self._c.release_memory(mode)
    def scan_processes(self): return self._c.scan_processes()
    def stop_processes(self, scan_id, pids): return self._c.stop_processes(scan_id, pids)


class _ThreadedLoopbackServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class _CoreIpcServer:
    """Tiny stdlib loopback NDJSON bridge between lightweight core and ephemeral WebView2 UI."""

    def __init__(self, ctrl: _AppController, api: Api):
        self.ctrl = ctrl
        self.api = api
        self.token = secrets.token_hex(16)
        self._allowed = {
            name for name in dir(api)
            if not name.startswith('_') and callable(getattr(api, name))
        }
        self._ev_lock = threading.Lock()
        self._ev_sock = None
        self._ev_ui_id = None
        self._server = None
        self.port = 0

    @property
    def has_event_client(self):
        return self._ev_sock is not None

    def start(self):
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    line = self.rfile.readline(4 * 1024 * 1024)
                    if not line:
                        return
                    req = json.loads(line.decode('utf-8'))
                except Exception:
                    return
                if not isinstance(req, dict) or req.get('token') != outer.token:
                    return
                op = req.get('op')
                if op == 'events':
                    ui_id = req.get('ui_id')
                    if ui_id is not None and ui_id != outer.ctrl._ui_id:
                        return
                    with outer._ev_lock:
                        old = outer._ev_sock
                        outer._ev_sock = self.connection
                        outer._ev_ui_id = ui_id
                    if old is not None and old is not self.connection:
                        try:
                            old.close()
                        except OSError:
                            pass
                    outer.ctrl.ui_connected(ui_id)
                    # Keep socket open until UI disconnects or core shuts down.
                    try:
                        while not outer.ctrl.closing:
                            data = self.rfile.readline(65536)
                            if not data:
                                break
                            try:
                                msg = json.loads(data.decode('utf-8'))
                            except Exception:
                                continue
                            if isinstance(msg, dict) and msg.get('op') == 'minimized':
                                outer.ctrl.set_ui_minimized(bool(msg.get('value')), ui_id)
                    finally:
                        with outer._ev_lock:
                            current = outer._ev_sock is self.connection
                            if current:
                                outer._ev_sock = None
                                outer._ev_ui_id = None
                        if current:
                            outer.ctrl.detach_ui(ui_id)
                    return
                if op == 'ui_detached':
                    outer.ctrl.on_ui_detached(req.get('width'), req.get('height'), req.get('ui_id'))
                    self._reply({'ok': True, 'result': {'ok': True}})
                    return
                if op == 'call':
                    method = req.get('method')
                    args = req.get('args') if isinstance(req.get('args'), list) else []
                    if method not in outer._allowed:
                        self._reply({'ok': False, 'error': '未知接口'})
                        return
                    if method == 'gpu_execute_off':
                        replied = False

                        def accept(result):
                            nonlocal replied
                            replied = True
                            return self._reply({'ok': True, 'result': result})

                        try:
                            with outer.ctrl._write_guard('关闭独显'):
                                result = outer.ctrl.gpu_execute_off(*args, ui_id=req.get('ui_id'), accept=accept)
                            if not replied:
                                self._reply({'ok': True, 'result': result})
                        except Exception as exc:
                            if not replied:
                                self._reply({'ok': False, 'error': _short_err(exc)})
                        return
                    try:
                        if method == 'gpu_prepare_off':
                            with outer.ctrl._write_guard('检查独显'):
                                result = outer.ctrl.gpu_prepare_off(ui_id=req.get('ui_id'))
                        elif method in WRITE_METHODS:
                            with outer.ctrl._write_guard('操作'):
                                result = getattr(outer.api, method)(*args)
                        else:
                            result = getattr(outer.api, method)(*args)
                        self._reply({'ok': True, 'result': _json_safe(result)})
                    except Exception as exc:
                        self._reply({'ok': False, 'error': _short_err(exc)})

            def _reply(self, obj):
                try:
                    raw = (json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8')
                    self.wfile.write(raw)
                    self.wfile.flush()
                    return True
                except OSError:
                    return False

        self._server = _ThreadedLoopbackServer(('127.0.0.1', 0), Handler)
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, name='VagusCoreIpc', daemon=True).start()

    def push_event(self, payload, *, ui_id=None):
        with self._ev_lock:
            sock = self._ev_sock
        if sock is None:
            return
        raw = (json.dumps(_json_safe(payload), ensure_ascii=False) + '\n').encode('utf-8')
        try:
            with self._ev_lock:
                if self._ev_sock is sock and (ui_id is None or ui_id == self._ev_ui_id):
                    sock.sendall(raw)
                    return True
        except OSError:
            with self._ev_lock:
                if self._ev_sock is sock:
                    self._ev_sock = None

    def close(self):
        with self._ev_lock:
            sock = self._ev_sock
            self._ev_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None


class _CoreClient:
    """Thin loopback RPC client used only by the ephemeral WebView2 UI subprocess."""

    def __init__(self, port, token, ui_id=None):
        self.port = int(port)
        self.token = str(token)
        self.ui_id = ui_id

    def _send(self, payload, timeout=120.0):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5.0) as s:
            s.settimeout(timeout)
            body = (json.dumps({**payload, 'token': self.token}, ensure_ascii=False) + '\n').encode('utf-8')
            s.sendall(body)
            chunks = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                nl = buf.find(b'\n')
                if nl >= 0:
                    chunks.append(buf[:nl])
                    break
                chunks.append(buf)
        if not chunks:
            raise RuntimeError('核心进程连接已断开')
        resp = json.loads(b''.join(chunks).decode('utf-8'))
        if not resp.get('ok'):
            raise RuntimeError(resp.get('error') or '调用失败')
        return resp.get('result')

    def call(self, method, *args):
        return self._send({'op': 'call', 'method': method, 'args': list(args), 'ui_id': self.ui_id})

    def notify_detached(self, width=None, height=None):
        try:
            self._send({'op': 'ui_detached', 'width': width, 'height': height,
                        'ui_id': self.ui_id}, timeout=3.0)
        except Exception:
            pass

    def open_events(self):
        s = socket.create_connection(('127.0.0.1', self.port), timeout=5.0)
        s.settimeout(None)
        body = (json.dumps({'op': 'events', 'token': self.token, 'ui_id': self.ui_id}) + '\n').encode('utf-8')
        s.sendall(body)
        return s


def _is_window_iconic(hwnd):
    if os.name != 'nt' or not hwnd:
        return False
    try:
        user = C.WinDLL('user32')
        user.IsIconic.argtypes = [W.HWND]
        user.IsIconic.restype = W.BOOL
        return bool(user.IsIconic(hwnd))
    except Exception:
        return False


class RemoteApi:
    """Explicit pywebview js_api proxy forwarding calls to the lightweight resident core."""

    def __init__(self, client: _CoreClient, on_prefs=None):
        self._cli = client
        self._on_prefs = on_prefs

    def get_initial_state(self):
        res = self._cli.call('get_initial_state')
        if self._on_prefs and isinstance(res, dict):
            self._on_prefs(res.get('prefs') or {}, res.get('sys_dark', True))
        return res

    def save_prefs(self, patch):
        res = self._cli.call('save_prefs', patch)
        if self._on_prefs and isinstance(res, dict):
            self._on_prefs(res.get('prefs') or {}, res.get('dark', True))
        return res

    def set_autostart(self, enabled): return self._cli.call('set_autostart', enabled)
    def toggle_hud(self, show=None): return self._cli.call('toggle_hud', show)
    def set_hud_pref(self, key, value, persist=True): return self._cli.call('set_hud_pref', key, value, persist)
    def show_main(self): return self._cli.call('show_main')
    def open_logs(self): return self._cli.call('open_logs')
    def export_hardware_probe(self, basic=False): return self._cli.call('export_hardware_probe', basic)
    def reset_monitor(self): return self._cli.call('reset_monitor')
    def restart_app(self): return self._cli.call('restart_app')
    def exit_app(self): return self._cli.call('exit_app')
    def get_blade_overview(self): return self._cli.call('get_blade_overview')
    def set_device_mode(self, mode, link=False): return self._cli.call('set_device_mode', mode, link)
    def set_charge_limit(self, percent): return self._cli.call('set_charge_limit', percent)
    def get_charge_state(self, force=False): return self._cli.call('get_charge_state', force)
    def set_temp_charge(self, action, expected_id=None): return self._cli.call('set_temp_charge', action, expected_id)
    def get_runtime_status(self): return self._cli.call('get_runtime_status')
    def get_gpu_status(self, include_activity=True): return self._cli.call('get_gpu_status', include_activity)
    def gpu_prepare_off(self): return self._cli.call('gpu_prepare_off')
    def gpu_execute_off(self, token, choices): return self._cli.call('gpu_execute_off', token, choices)
    def gpu_cancel_off(self, token): return self._cli.call('gpu_cancel_off', token)
    def gpu_restore(self): return self._cli.call('gpu_restore')
    def gpu_cut_gpio_only(self): return self._cli.call('gpu_cut_gpio_only')
    def gpu_restore_services(self): return self._cli.call('gpu_restore_services')
    def gpu_preferences_backup(self): return self._cli.call('gpu_preferences_backup')
    def restore_gpu_preferences(self, keys=None): return self._cli.call('restore_gpu_preferences', keys)
    def get_displays(self): return self._cli.call('get_displays')
    def apply_display_rate(self, device, hz): return self._cli.call('apply_display_rate', device, hz)
    def keep_display_rate(self, token): return self._cli.call('keep_display_rate', token)
    def revert_display_rate(self, token): return self._cli.call('revert_display_rate', token)
    def get_brightness(self, force=False): return self._cli.call('get_brightness', force)
    def set_brightness(self, percent, instance=None): return self._cli.call('set_brightness', percent, instance)
    def get_power_mode(self): return self._cli.call('get_power_mode')
    def get_overlay_guid(self): return self._cli.call('get_overlay_guid')
    def set_power_mode(self, guid): return self._cli.call('set_power_mode', guid)
    def get_cooling_snapshot(self): return self._cli.call('get_cooling_snapshot')
    def get_pad_snapshot(self): return self._cli.call('get_pad_snapshot')
    def set_blade_fans(self, mode, cpu_rpm=None, gpu_rpm=None): return self._cli.call('set_blade_fans', mode, cpu_rpm, gpu_rpm)
    def set_blade_quiet(self): return self._cli.call('set_blade_quiet')
    def set_fan_owner(self, acquire): return self._cli.call('set_fan_owner', acquire)
    def set_blade_levels(self, cpu, gpu): return self._cli.call('set_blade_levels', cpu, gpu)
    def set_kb_brightness(self, percent): return self._cli.call('set_kb_brightness', percent)
    def set_kb_effect(self, mode, color=None, color2=None, direction=None): return self._cli.call('set_kb_effect', mode, color, color2, direction)
    def set_logo_lighting(self, mode): return self._cli.call('set_logo_lighting', mode)
    def set_logo_brightness(self, percent): return self._cli.call('set_logo_brightness', percent)
    def set_linked_brightness(self, percent): return self._cli.call('set_linked_brightness', percent)
    def set_linked_lighting(self, mode, brightness=None, color=None, color2=None, direction=None): return self._cli.call('set_linked_lighting', mode, brightness, color, color2, direction)
    def get_razer_services_status(self): return self._cli.call('get_razer_services_status')
    def stop_razer_suite(self, disable_autostart=True): return self._cli.call('stop_razer_suite', disable_autostart)
    def restore_razer_suite(self): return self._cli.call('restore_razer_suite')
    def open_installed_apps(self): return self._cli.call('open_installed_apps')
    def blade_restore(self, only=None): return self._cli.call('blade_restore', only)
    def set_pad_fan(self, mode, rpm=None): return self._cli.call('set_pad_fan', mode, rpm)
    def set_pad_curve(self, points, apply=False): return self._cli.call('set_pad_curve', points, apply)
    def set_pad_brightness(self, percent): return self._cli.call('set_pad_brightness', percent)
    def set_pad_lighting(self, brightness, effect_id, color, direction): return self._cli.call('set_pad_lighting', brightness, effect_id, color, direction)
    def pad_restore(self): return self._cli.call('pad_restore')
    def get_cpu_snapshot(self): return self._cli.call('get_cpu_snapshot')
    def apply_cpu_field(self, scope, values, plan_guid, overlay_guid=None): return self._cli.call('apply_cpu_field', scope, values, plan_guid, overlay_guid)
    def apply_cpu_preset(self, name, scope): return self._cli.call('apply_cpu_preset', name, scope)
    def restore_cpu(self, scope, plan_guid, overlay_guid=None): return self._cli.call('restore_cpu', scope, plan_guid, overlay_guid)
    def get_curve_snapshot(self): return self._cli.call('get_curve_snapshot')
    def apply_curve(self, value): return self._cli.call('apply_curve', value)
    def reset_curve(self): return self._cli.call('reset_curve')
    def launch_pawnio_installer(self): return self._cli.call('launch_pawnio_installer')
    def uninstall_pawnio(self): return self._cli.call('uninstall_pawnio')
    def get_ram_status(self): return self._cli.call('get_ram_status')
    def release_memory(self, mode='standard'): return self._cli.call('release_memory', mode)
    def scan_processes(self): return self._cli.call('scan_processes')
    def stop_processes(self, scan_id, pids): return self._cli.call('stop_processes', scan_id, pids)


def run_ui_client():
    """Ephemeral WebView2 UI process: closing to tray terminates this process and frees 100% of Chromium/CLR RAM."""
    port = os.environ.get('VAGUS_UI_PORT', '')
    token = os.environ.get('VAGUS_UI_TOKEN', '')
    if not port.isdigit() or not token:
        return
    import apple_theme
    apple_theme.enable_dpi_awareness()
    _set_app_id('Vagus.ControlCenter')
    _ensure_webview2_software_gpu()

    ui_id_raw = os.environ.get('VAGUS_UI_ID', '')
    ui_id = int(ui_id_raw) if ui_id_raw.isdigit() else None
    client = _CoreClient(int(port), token, ui_id)
    try:
        init = client.call('get_initial_state') or {}
    except Exception:
        return
    prefs = init.get('prefs') or {}
    tray_available = init.get('tray_available', True) is not False
    state = {
        'close_to_tray': (prefs.get('close_to_tray', True) is not False and tray_available),
        'tray_available': tray_available,
        'dark': (False if prefs.get('appearance') == 'light' else True if prefs.get('appearance') == 'dark' else bool(init.get('sys_dark', True))),
        'ready': False,
        'force_exit': False,
        'stop': threading.Event(),
    }

    def clamp_dim(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(prefs.get(key, default))))
        except (TypeError, ValueError):
            return default

    import webview
    _hook_webview2_software_gpu()
    main_win = None

    def on_prefs(new_prefs, dark_flag):
        if isinstance(new_prefs, dict) and 'close_to_tray' in new_prefs:
            state['close_to_tray'] = bool(new_prefs['close_to_tray']) and state['tray_available']
        if isinstance(dark_flag, bool):
            state['dark'] = dark_flag
            if main_win is not None:
                _apply_dwm(main_win, dark=dark_flag, rounded=True)

    api = RemoteApi(client, on_prefs=on_prefs)
    main_win = webview.create_window(
        'Vagus',
        url=(WEB_DIR / 'index.html').as_uri(),
        js_api=api,
        width=clamp_dim('webview_width', 580, 440, 1400),
        height=clamp_dim('webview_height', 720, 480, 1200),
        min_size=(440, 460),
        hidden=False,
        background_color='#0E0E11' if state['dark'] else '#F3F4F6',
        text_select=False,
    )

    ev_sock_holder = {'sock': None}

    def event_reader():
        try:
            sock = client.open_events()
            ev_sock_holder['sock'] = sock
            rf = sock.makefile('r', encoding='utf-8')
            for line in rf:
                if state['stop'].is_set():
                    break
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                kind = msg.get('type')
                if kind == 'close':
                    state['force_exit'] = True
                    try:
                        main_win.destroy()
                    except Exception:
                        pass
                    return
                if kind == 'show':
                    try:
                        main_win.show()
                        main_win.restore()
                        _bring_window_to_front(_window_hwnd(main_win))
                    except Exception:
                        pass
                elif kind == 'telemetry':
                    if state['ready'] and not _is_window_iconic(_window_hwnd(main_win)):
                        try:
                            payload = json.dumps(msg.get('data'), ensure_ascii=False)
                            main_win.evaluate_js(f'window.onTelemetry && window.onTelemetry({payload});')
                        except Exception:
                            pass
                elif kind == 'tray':
                    if state['ready']:
                        try:
                            payload = json.dumps(msg.get('data'), ensure_ascii=False)
                            main_win.evaluate_js(f'window.onTrayEvent && window.onTrayEvent({payload});')
                        except Exception:
                            pass
                else:
                    if state['ready']:
                        try:
                            payload = json.dumps(msg, ensure_ascii=False)
                            main_win.evaluate_js(f'window.onTrayEvent && window.onTrayEvent({payload});')
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            if not state['stop'].is_set():
                state['force_exit'] = True
                try:
                    main_win.destroy()
                except Exception:
                    pass

    def iconic_watcher():
        last = None
        while not state['stop'].wait(0.5):
            if not state['ready']:
                continue
            cur = _is_window_iconic(_window_hwnd(main_win))
            if cur != last:
                last = cur
                sock = ev_sock_holder.get('sock')
                if sock is not None:
                    try:
                        sock.sendall((json.dumps({'op': 'minimized', 'value': cur,
                                                  'ui_id': ui_id}) + '\n').encode('utf-8'))
                    except OSError:
                        return

    def on_loaded():
        state['ready'] = True
        _apply_dwm(main_win, dark=state['dark'], rounded=True)
        _apply_window_icon(main_win)
        try:
            st = client.call('get_initial_state') or {}
            payload = json.dumps({
                'type': 'autostart',
                'enabled': bool(st.get('autostart')),
                'error': st.get('autostart_error') or '',
            }, ensure_ascii=False)
            main_win.evaluate_js(f'window.onTrayEvent && window.onTrayEvent({payload});')
        except Exception:
            pass

    def on_closing():
        state['stop'].set()
        if state['force_exit']:
            return True
        if state['close_to_tray']:
            try:
                w = int(main_win.width) if main_win.width else None
                h = int(main_win.height) if main_win.height else None
            except Exception:
                w, h = None, None
            client.notify_detached(w, h)
        else:
            state['force_exit'] = True
            try:
                client.call('exit_app')
            except Exception:
                pass
        return True

    def on_start():
        _apply_dwm(main_win, dark=state['dark'], rounded=True)
        _apply_window_icon(main_win)
        _bring_window_to_front(_window_hwnd(main_win))
        threading.Thread(target=event_reader, name='VagusUiEvents', daemon=True).start()
        threading.Thread(target=iconic_watcher, name='VagusUiIconic', daemon=True).start()

    main_win.events.loaded += on_loaded
    main_win.events.closing += on_closing
    WEBVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    icon_arg = str(ICON_PATH) if ICON_PATH.is_file() else None
    webview.start(
        on_start,
        gui='edgechromium',
        debug=False,
        private_mode=False,
        storage_path=str(WEBVIEW_CACHE_DIR),
        icon=icon_arg,
    )
    # UI subprocess owns zero hardware state; exit immediately so Chromium/CLR tear down fully.
    sock = ev_sock_holder.get('sock')
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    os._exit(0)


def main(controller=None):
    """Lightweight resident core: zero WebView2, zero pythonnet/CLR in this process."""
    import apple_theme

    apple_theme.enable_dpi_awareness()
    _set_app_id('Vagus.ControlCenter')
    auto_started = '--autostart' in sys.argv[1:]
    ctrl = _AppController(controller=controller)
    api = Api(ctrl)
    ipc = _CoreIpcServer(ctrl, api)
    ipc.start()
    ctrl._ipc = ipc
    ctrl._ui_connected = False
    ctrl.main_shown = False
    ctrl.start_loops(auto_start_hidden=auto_started)
    if not auto_started or ctrl.tray is None or not getattr(ctrl.tray, 'available', True):
        ctrl.open_ui()
    ctrl._sync_sampling()
    try:
        ctrl._exit_event.wait()
    except KeyboardInterrupt:
        ctrl.request_exit(False)
    finally:
        ctrl.shutdown()
    return ctrl._exit_code


if __name__ == '__main__':
    if '--ui-client' in sys.argv[1:]:
        run_ui_client()
    else:
        from app_instance import run
        run(main)

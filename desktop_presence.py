"""Native Windows tray and sleek Canvas-based HUD monitor (no hardware polling)."""
import ctypes as C
from ctypes import wintypes as W
import json
import math
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
import uuid


TRAY_CLASS = 'SO6110Eco.DesktopTray.v1'
TRAY_TITLE = 'SO6110 控制中心通知区'
WM_ACTIVATE_MAIN = 0x8000 + 42
WM_TRAY = 0x8000 + 43
WM_GPU_RECOVERY = 0x8000 + 44
WM_DISPLAYCHANGE = 0x007E
WM_DEVICECHANGE = 0x0219
DBT_DEVICEARRIVAL = 0x8000
DBT_DEVICEREMOVECOMPLETE = 0x8004
DBT_DEVNODES_CHANGED = 0x0007
DBT_DEVTYP_DEVICEINTERFACE = 5
GUID_DEVINTERFACE_MONITOR = uuid.UUID('e6f07b5f-ee97-4a90-b076-33f57bf4eaa7')
WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8013
GUID_CONSOLE_DISPLAY_STATE = uuid.UUID('6fe69556-704a-47a0-8f24-c28d936fda47')
DISPLAY_CHANGE_COALESCE_S = 0.5
DEVICE_NOTIFY_WINDOW_HANDLE = 0
GWL_STYLE = -16
GWL_EXSTYLE = -20
GWLP_WNDPROC = -4
GA_ROOT = 2
WS_CAPTION = 0x00C00000
WS_MAXIMIZE = 0x01000000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WM_MOUSEACTIVATE = 0x0021
WM_NCDESTROY = 0x0082
MA_NOACTIVATE = 3
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
MONITOR_DEFAULTTONEAREST = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
FULLSCREEN_CHECK_INTERVAL = 0.5
SHELL_CLASSES = frozenset({
    'Progman', 'WorkerW', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd',
    'TaskListThumbnailWnd', 'MultitaskingViewFrame',
    'NotifyIconOverflowWindow', 'ForegroundStaging',
})
COMMANDS = (
    ('open', '打开 Vagus'),
    ('restart', '重启 Vagus'),
    ('exit', '退出 Vagus'),
    None,
    ('float', '监控浮窗'),
    ('float_click_through', '浮窗鼠标穿透'),
    ('float_auto_passthrough', '全屏自动穿透'),
    ('boost_memory', '一键释放内存'),
    None,
    ('device_modes', '设备模式'),
    ('gpu_off', '关闭独显'),
    ('gpu_on', '开启独显'),
    ('gpu_quiet', '切屏前暂停独显监控 30 秒'),
    None,
    ('battery', '调度：续航'),
    ('daily', '调度：日常'),
    ('performance', '调度：性能'),
    None,
    ('autostart', '开机自动启动'),
)
COMMANDS_EN = (
    ('open', 'Open Vagus'),
    ('restart', 'Restart Vagus'),
    ('exit', 'Exit Vagus'),
    None,
    ('float', 'Monitor HUD'),
    ('float_click_through', 'HUD Click-through'),
    ('float_auto_passthrough', 'Auto Passthrough (Fullscreen)'),
    ('boost_memory', 'Free Up RAM'),
    None,
    ('device_modes', 'Device Mode'),
    ('gpu_off', 'Disable dGPU'),
    ('gpu_on', 'Enable dGPU'),
    ('gpu_quiet', 'Pause dGPU Monitoring for 30s'),
    None,
    ('battery', 'Power: Battery'),
    ('daily', 'Power: Balanced'),
    ('performance', 'Power: Performance'),
    None,
    ('autostart', 'Launch at Startup'),
)
MENU_GROUPS = {
    'device_modes': (('device_balanced', '平衡'), ('device_performance', '性能'),
                     ('device_hyperboost', 'HyperBoost'), ('device_quiet', '静音'),
                     ('device_battery_balanced', '电池平衡'),
                     ('device_battery_saver', '电池省电'), ('device_custom', '自定义（Custom）')),
}
MENU_GROUPS_EN = {
    'device_modes': (('device_balanced', 'Balanced'), ('device_performance', 'Performance'),
                     ('device_hyperboost', 'HyperBoost'), ('device_quiet', 'Quiet'),
                     ('device_battery_balanced', 'Battery Balanced'),
                     ('device_battery_saver', 'Battery Saver'), ('device_custom', 'Custom')),
}
SNAP_PX = 16

_HUD_TEXTS = {
    'zh': {
        'title': 'Vagus 监控浮窗',
        'bar': '极简横条',
        'card': '紧凑卡片',
        'style_menu': '浮窗样式',
        'alpha_menu': '不透明度',
        'font_menu': '字号',
        'small': '小',
        'medium': '中',
        'large': '大',
        'ram_item': '内存',
        'power_item': '功耗 / 电量',
        'items_menu': '显示项',
        'click_through': '鼠标穿透（可在托盘关闭）',
        'auto_passthrough': '全屏自动穿透',
        'open_main': '打开主窗口',
        'hide_hud': '隐藏浮窗',
        'exit': '退出程序',
        'paused': '暂停',
        'disabled': '已关',
        'missing': 'Eco',
        'sleeping': '休眠',
        'total': '合计',
        'charging': '充电',
        'ac': '电源',
        'discharge': '放电',
        'battery': '电池',
        'ram_card': '内存',
        'none': '无显示项',
    },
    'en': {
        'title': 'Vagus Monitor HUD',
        'bar': 'Minimal Bar',
        'card': 'Compact Card',
        'style_menu': 'HUD Style',
        'alpha_menu': 'Opacity',
        'font_menu': 'Font Size',
        'small': 'Small',
        'medium': 'Medium',
        'large': 'Large',
        'ram_item': 'RAM',
        'power_item': 'Power / Battery',
        'items_menu': 'Metrics',
        'click_through': 'Click-through (disable in tray)',
        'auto_passthrough': 'Auto Passthrough (Fullscreen)',
        'open_main': 'Open Main Window',
        'hide_hud': 'Hide HUD',
        'exit': 'Exit Vagus',
        'paused': 'Paused',
        'disabled': 'Off',
        'missing': 'Eco',
        'sleeping': 'Sleep',
        'total': 'Total',
        'charging': 'Chg',
        'ac': 'AC',
        'discharge': 'Dis',
        'battery': 'Bat',
        'ram_card': 'RAM',
        'none': 'No items',
    },
}


def _norm_lang(lang):
    return 'en' if str(lang or '').strip().lower().startswith('en') else 'zh'


def tray_command_ids():
    items = [child for item in COMMANDS if item for child in MENU_GROUPS.get(item[0], (item,))]
    return {key: index + 1 for index, (key, _) in enumerate(items)}


def append_tray_menu(user, handle, enabled, checked, *, lang='zh'):
    ids = tray_command_ids()
    is_en = _norm_lang(lang) == 'en'
    commands = COMMANDS_EN if is_en else COMMANDS
    groups = MENU_GROUPS_EN if is_en else MENU_GROUPS

    def append(target, key, label):
        flags = (0 if enabled.get(key, True) else 1) | (8 if checked.get(key) else 0)
        user.AppendMenuW(target, flags, ids[key], label)

    for item in commands:
        if item is None:
            user.AppendMenuW(handle, 0x800, 0, None)
        elif item[0] in groups:
            children = groups[item[0]]
            child_menu = user.CreatePopupMenu()
            if not child_menu:
                raise RuntimeError('Cannot create the tray menu.' if is_en else '无法创建托盘模式菜单。')
            for key, label in children:
                append(child_menu, key, label)
            flags = 0x10 | (0 if any(enabled.get(key, True) for key, _ in children) else 1)
            if not user.AppendMenuW(handle, flags, child_menu, item[1]):
                user.DestroyMenu(child_menu)
                raise RuntimeError('Cannot add the tray menu.' if is_en else '无法添加托盘模式菜单。')
        else:
            append(handle, *item)


def activate_existing():
    """Ask the existing tray owner to show its main window."""
    if os.name != 'nt':
        return False
    api = C.WinDLL('user32', use_last_error=True)
    api.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
    api.FindWindowW.restype = W.HWND
    api.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    api.PostMessageW.restype = W.BOOL
    hwnd = api.FindWindowW(TRAY_CLASS, TRAY_TITLE)
    return bool(hwnd and api.PostMessageW(hwnd, WM_ACTIVATE_MAIN, 0, 0))


class _PowerGuid(C.Structure):
    _fields_ = [('data1', W.DWORD), ('data2', W.WORD), ('data3', W.WORD),
                ('data4', C.c_ubyte * 8)]


class _PowerBroadcastSetting(C.Structure):
    _fields_ = [('guid', _PowerGuid), ('data_length', W.DWORD), ('data', W.DWORD)]


def _parse_display_power_state(lparam):
    """Decode WM_POWERBROADCAST/PBT_POWERSETTINGCHANGE for GUID_CONSOLE_DISPLAY_STATE."""
    if not lparam:
        return None
    setting = _PowerBroadcastSetting.from_address(int(lparam))
    if bytes(setting.guid) != GUID_CONSOLE_DISPLAY_STATE.bytes_le or setting.data_length < 4:
        return None
    if setting.data == 0:
        return 'display_power_off'
    if setting.data == 1:
        return 'display_power_on'
    return None


class TrayIcon:
    """The native thread blocks in GetMessage; callbacks only enqueue keys."""
    def __init__(self, events, title='Vagus', *, lang='zh'):
        self.events, self.title = events, title
        self.lang = _norm_lang(lang)
        self.available = False
        self.error = ''
        self.hwnd = None
        self.enabled = {}
        self.checked = {}
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self._closing = False
        self.thread = threading.Thread(target=self._run, name='SO6110Tray', daemon=True)
        self.thread.start()
        self.ready.wait(2)

    def set_state(self, enabled=None, checked=None):
        with self.lock:
            if enabled is not None:
                self.enabled = dict(enabled)
            if checked is not None:
                self.checked = dict(checked)

    def set_language(self, lang):
        with self.lock:
            self.lang = _norm_lang(lang)

    def notify_gpu_recovery(self):
        if self.available and self.hwnd and not self._closing:
            self._post(self.hwnd, WM_GPU_RECOVERY, 0, 0)

    def _run(self):
        if os.name != 'nt':
            self.error = 'The tray requires Windows.' if self.lang == 'en' else '通知区仅适用于 Windows。'
            self.ready.set()
            self.closed.set()
            return
        try:
            self._message_loop()
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.available = False
            self.ready.set()
            self.closed.set()

    def _message_loop(self):
        user = C.WinDLL('user32', use_last_error=True)
        shell = C.WinDLL('shell32', use_last_error=True)
        kernel = C.WinDLL('kernel32', use_last_error=True)
        result_type = C.c_ssize_t
        procedure = C.WINFUNCTYPE(result_type, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        class WindowClass(C.Structure):
            _fields_ = [('style', W.UINT), ('proc', procedure), ('class_extra', C.c_int),
                        ('window_extra', C.c_int), ('instance', W.HINSTANCE),
                        ('icon', W.HICON), ('cursor', W.HANDLE), ('background', W.HANDLE),
                        ('menu', W.LPCWSTR), ('name', W.LPCWSTR)]

        class DeviceInterface(C.Structure):
            _fields_ = [('size', W.DWORD), ('kind', W.DWORD), ('reserved', W.DWORD),
                        ('guid', _PowerGuid), ('name', W.WCHAR)]

        class NotifyData(C.Structure):
            _fields_ = [('size', W.DWORD), ('hwnd', W.HWND), ('id', W.UINT),
                        ('flags', W.UINT), ('callback', W.UINT), ('icon', W.HICON),
                        ('tip', W.WCHAR * 128), ('state', W.DWORD), ('state_mask', W.DWORD),
                        ('info', W.WCHAR * 256), ('version', W.UINT),
                        ('info_title', W.WCHAR * 64), ('info_flags', W.DWORD),
                        ('guid', _PowerGuid), ('balloon_icon', W.HICON)]

        signatures = (
            ('RegisterClassW', [C.POINTER(WindowClass)], W.ATOM),
            ('UnregisterClassW', [W.LPCWSTR, W.HINSTANCE], W.BOOL),
            ('CreateWindowExW', [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
             C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p], W.HWND),
            ('DefWindowProcW', [W.HWND, W.UINT, W.WPARAM, W.LPARAM], result_type),
            ('DestroyWindow', [W.HWND], W.BOOL),
            ('PostMessageW', [W.HWND, W.UINT, W.WPARAM, W.LPARAM], W.BOOL),
            ('PostQuitMessage', [C.c_int], None),
            ('GetMessageW', [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT], W.BOOL),
            ('TranslateMessage', [C.POINTER(W.MSG)], W.BOOL),
            ('DispatchMessageW', [C.POINTER(W.MSG)], result_type),
            ('RegisterWindowMessageW', [W.LPCWSTR], W.UINT),
            ('RegisterDeviceNotificationW', [W.HANDLE, C.c_void_p, W.DWORD], W.HANDLE),
            ('UnregisterDeviceNotification', [W.HANDLE], W.BOOL),
            ('ChangeWindowMessageFilterEx', [W.HWND, W.UINT, W.DWORD, C.c_void_p], W.BOOL),
            ('CreatePopupMenu', [], W.HMENU),
            ('AppendMenuW', [W.HMENU, W.UINT, C.c_size_t, W.LPCWSTR], W.BOOL),
            ('DestroyMenu', [W.HMENU], W.BOOL),
            ('SetForegroundWindow', [W.HWND], W.BOOL),
            ('GetCursorPos', [C.POINTER(W.POINT)], W.BOOL),
            ('TrackPopupMenu', [W.HMENU, W.UINT, C.c_int, C.c_int, C.c_int,
                                W.HWND, C.c_void_p], W.UINT),
            ('CreateIcon', [W.HINSTANCE, C.c_int, C.c_int, W.BYTE, W.BYTE,
                            C.c_void_p, C.c_void_p], W.HICON),
            ('DestroyIcon', [W.HICON], W.BOOL),
        )
        for name, args, result in signatures:
            function = getattr(user, name)
            function.argtypes, function.restype = args, result
        kernel.GetModuleHandleW.argtypes = [W.LPCWSTR]
        kernel.GetModuleHandleW.restype = W.HMODULE
        shell.Shell_NotifyIconW.argtypes = [W.DWORD, C.POINTER(NotifyData)]
        shell.Shell_NotifyIconW.restype = W.BOOL
        self._post = user.PostMessageW
        instance = kernel.GetModuleHandleW(None)
        icon = self._icon(user, instance)
        data = NotifyData(size=C.sizeof(NotifyData), id=1, flags=1 | 2 | 4 | 0x80,
                          callback=WM_TRAY, icon=icon, tip=self.title)
        restart_message = user.RegisterWindowMessageW('TaskbarCreated')
        keys = {identifier: key for key, identifier in tray_command_ids().items()}

        def add_icon():
            self.available = bool(shell.Shell_NotifyIconW(0, C.byref(data)))
            if self.available:
                data.version = 4
                shell.Shell_NotifyIconW(4, C.byref(data))
            else:
                code = C.get_last_error()
                self.error = (f'Cannot add the tray icon (Windows error {code}).' if self.lang == 'en'
                              else f'无法添加 Windows 通知区图标（错误 {code}）。')

        def menu(hwnd):
            handle = user.CreatePopupMenu()
            if not handle:
                return
            try:
                with self.lock:
                    enabled, checked, lang = dict(self.enabled), dict(self.checked), self.lang
                append_tray_menu(user, handle, enabled, checked, lang=lang)
                point = W.POINT()
                user.GetCursorPos(C.byref(point))
                user.SetForegroundWindow(hwnd)
                choice = user.TrackPopupMenu(handle, 0x100 | 2, point.x, point.y, 0, hwnd, None)
                if choice in keys and enabled.get(keys[choice], True):
                    self.events.put(keys[choice])
                user.PostMessageW(hwnd, 0, 0, 0)
                shell.Shell_NotifyIconW(3, C.byref(data))
            finally:
                user.DestroyMenu(handle)

        last_display_change = -float('inf')

        @procedure
        def receive(hwnd, message, wparam, lparam):
            nonlocal last_display_change
            if message == WM_ACTIVATE_MAIN:
                self.events.put('open')
                return 0
            if message == WM_GPU_RECOVERY:
                with self.lock:
                    is_en = self.lang == 'en'
                notice = NotifyData(
                    size=C.sizeof(NotifyData), hwnd=hwnd, id=1, flags=0x10,
                    info_title='Vagus · dGPU Recovery Pending' if is_en else 'Vagus · 独显恢复未完成',
                    info_flags=2,
                    info='Open Vagus from the tray and select "Restore dGPU".' if is_en else '请从托盘打开 Vagus，检查状态并选择“恢复独显”。',
                )
                shell.Shell_NotifyIconW(1, C.byref(notice))
                return 0
            if message == WM_TRAY:
                event = lparam & 0xFFFF
                if event in (0x203, 0x405):
                    self.events.put('open')
                elif event in (0x202, 0x400, 0x401, 0x205, 0x7B):
                    menu(hwnd)
                return 0
            if message == restart_message:
                add_icon()
                return 0
            if message == WM_DISPLAYCHANGE or (message == WM_DEVICECHANGE and
                    wparam in (DBT_DEVICEARRIVAL, DBT_DEVICEREMOVECOMPLETE, DBT_DEVNODES_CHANGED)):
                now = time.monotonic()
                if now - last_display_change >= DISPLAY_CHANGE_COALESCE_S:
                    last_display_change = now
                    self.events.put('display_change')
                return user.DefWindowProcW(hwnd, message, wparam, lparam)
            if message == WM_POWERBROADCAST:
                if wparam == PBT_APMSUSPEND:
                    self.events.put('power_suspend')
                elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                    self.events.put('power_resume')
                elif wparam == PBT_POWERSETTINGCHANGE:
                    evt = _parse_display_power_state(lparam)
                    if evt:
                        self.events.put(evt)
                return user.DefWindowProcW(hwnd, message, wparam, lparam)
            if message == 0x10:
                user.DestroyWindow(hwnd)
                return 0
            if message == 2:
                self.available = False
                shell.Shell_NotifyIconW(2, C.byref(data))
                user.PostQuitMessage(0)
                return 0
            return user.DefWindowProcW(hwnd, message, wparam, lparam)

        window_class = WindowClass(proc=receive, instance=instance, name=TRAY_CLASS)
        atom = user.RegisterClassW(C.byref(window_class))
        if not atom:
            if icon:
                user.DestroyIcon(icon)
            raise C.WinError(C.get_last_error())
        power_notify = None
        display_power_notify = None
        monitor_notify = None
        unregister_power = None
        unregister_display_power = None
        try:
            self.hwnd = user.CreateWindowExW(0, TRAY_CLASS, TRAY_TITLE, 0,
                                              0, 0, 0, 0, None, None, instance, None)
            if not self.hwnd:
                raise C.WinError(C.get_last_error())
            for message_id in (WM_ACTIVATE_MAIN, restart_message):
                user.ChangeWindowMessageFilterEx(self.hwnd, message_id, 1, None)
            # Ask for monitor arrival/removal only. Do not poll the PnP tree.
            monitor = DeviceInterface(size=C.sizeof(DeviceInterface), kind=DBT_DEVTYP_DEVICEINTERFACE,
                                      guid=_PowerGuid.from_buffer_copy(GUID_DEVINTERFACE_MONITOR.bytes_le))
            monitor_notify = user.RegisterDeviceNotificationW(
                self.hwnd, C.byref(monitor), DEVICE_NOTIFY_WINDOW_HANDLE)
            try:
                register_power = user.RegisterSuspendResumeNotification
                unregister_power = user.UnregisterSuspendResumeNotification
                register_power.argtypes = [W.HANDLE, W.DWORD]
                register_power.restype = W.HANDLE
                unregister_power.argtypes = [W.HANDLE]
                unregister_power.restype = W.BOOL
                power_notify = register_power(self.hwnd, DEVICE_NOTIFY_WINDOW_HANDLE)
            except (AttributeError, OSError):
                power_notify = None
                unregister_power = None
            try:
                reg_setting = user.RegisterPowerSettingNotification
                unreg_setting = user.UnregisterPowerSettingNotification
                reg_setting.argtypes = [W.HANDLE, C.POINTER(_PowerGuid), W.DWORD]
                reg_setting.restype = W.HANDLE
                unreg_setting.argtypes = [W.HANDLE]
                unreg_setting.restype = W.BOOL
                display_guid = _PowerGuid.from_buffer_copy(GUID_CONSOLE_DISPLAY_STATE.bytes_le)
                display_power_notify = reg_setting(self.hwnd, C.byref(display_guid), DEVICE_NOTIFY_WINDOW_HANDLE)
                unregister_display_power = unreg_setting
            except (AttributeError, OSError):
                display_power_notify = None
                unregister_display_power = None
            data.hwnd = self.hwnd
            add_icon()
            self.ready.set()
            if self._closing or not self.available:
                user.DestroyWindow(self.hwnd)
                return
            message = W.MSG()
            while user.GetMessageW(C.byref(message), None, 0, 0) > 0:
                user.TranslateMessage(C.byref(message))
                user.DispatchMessageW(C.byref(message))
        finally:
            if monitor_notify:
                user.UnregisterDeviceNotification(monitor_notify)
            if display_power_notify and unregister_display_power is not None:
                try:
                    unregister_display_power(display_power_notify)
                except OSError:
                    pass
            if power_notify and unregister_power is not None:
                try:
                    unregister_power(power_notify)
                except OSError:
                    pass
            if self.hwnd:
                shell.Shell_NotifyIconW(2, C.byref(data))
                user.DestroyWindow(self.hwnd)
                self.hwnd = None
            user.UnregisterClassW(TRAY_CLASS, instance)
            if icon:
                user.DestroyIcon(icon)

    @staticmethod
    def _icon(user, instance):
        # Load our crisp Razer-green S1 app.ico if present; fallback to built-in 16x16 bitmap.
        ico_path = Path(__file__).resolve().parent / 'assets' / 'app.ico'
        if ico_path.is_file():
            try:
                user.LoadImageW.argtypes = [W.HINSTANCE, W.LPCWSTR, W.UINT, C.c_int, C.c_int, W.UINT]
                user.LoadImageW.restype = W.HICON
                loaded = user.LoadImageW(None, str(ico_path), 1, 16, 16, 0x0010)
                if loaded:
                    return loaded
            except Exception:
                pass
        pixels = (C.c_uint32 * 256)(0)
        for y in range(16):
            for x in range(16):
                dx, dy = x - 7.5, y - 7.5
                dist = (dx * dx + dy * dy) ** 0.5
                if dist <= 7.4:
                    pixels[y * 16 + x] = 0xFF44D62C
                    in_ring = (2.1 <= dist <= 3.7) and not (dy < 0 and abs(dx) < abs(dy) * 0.9)
                    in_stem = (-5.5 <= dy <= 0.2 and abs(dx) <= 0.9)
                    in_nodes = (
                        ((dx) ** 2 + (dy + 5.1) ** 2) <= 1.4 ** 2
                        or ((dx - 4.4) ** 2 + (dy - 2.6) ** 2) <= 1.4 ** 2
                        or ((dx + 4.4) ** 2 + (dy - 2.6) ** 2) <= 1.4 ** 2
                    )
                    if in_ring or in_stem or in_nodes:
                        pixels[y * 16 + x] = 0xFF101012
        mask = (C.c_ubyte * 32)()
        return user.CreateIcon(instance, 16, 16, 1, 32, mask, pixels)

    def close(self):
        self._closing = True
        hwnd = self.hwnd
        if hwnd and hasattr(self, '_post'):
            self._post(hwnd, 0x10, 0, 0)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _temp_color(temp):
    if not _finite(temp):
        return '#8C8C96'
    if temp >= 85:
        return '#FF453A'
    if temp >= 70:
        return '#FF9F0A'
    return '#44D62C'


def _battery_pct(battery):
    rem, full = battery.get('remaining_capacity_mwh'), battery.get('max_capacity_mwh')
    if _finite(rem) and _finite(full) and full > 0:
        return max(0, min(100, round(rem * 100 / full)))
    return None


class _MonitorInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('monitor', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


_WIN_API = None


def _win_api():
    """Return cached (user32, dwmapi, get_long, set_long) with argtypes configured."""
    global _WIN_API
    if os.name != 'nt':
        return None
    if _WIN_API is not None:
        return _WIN_API
    user = C.WinDLL('user32', use_last_error=True)
    dwm = C.WinDLL('dwmapi', use_last_error=True)
    user.GetAncestor.argtypes = [W.HWND, W.UINT]
    user.GetAncestor.restype = W.HWND
    user.MonitorFromPoint.argtypes = [W.POINT, W.DWORD]
    user.MonitorFromPoint.restype = W.HANDLE
    user.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
    user.MonitorFromWindow.restype = W.HANDLE
    user.GetMonitorInfoW.argtypes = [W.HANDLE, C.POINTER(_MonitorInfo)]
    user.GetMonitorInfoW.restype = W.BOOL
    user.GetForegroundWindow.argtypes = []
    user.GetForegroundWindow.restype = W.HWND
    user.GetDesktopWindow.argtypes = []
    user.GetDesktopWindow.restype = W.HWND
    user.GetShellWindow.argtypes = []
    user.GetShellWindow.restype = W.HWND
    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.GetWindowThreadProcessId.restype = W.DWORD
    user.IsWindow.argtypes = [W.HWND]
    user.IsWindow.restype = W.BOOL
    user.IsWindowVisible.argtypes = [W.HWND]
    user.IsWindowVisible.restype = W.BOOL
    user.IsIconic.argtypes = [W.HWND]
    user.IsIconic.restype = W.BOOL
    user.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetClassNameW.restype = C.c_int
    user.GetWindowRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
    user.GetWindowRect.restype = W.BOOL
    user.ShowWindow.argtypes = [W.HWND, C.c_int]
    user.ShowWindow.restype = W.BOOL
    user.SetWindowPos.argtypes = [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]
    user.SetWindowPos.restype = W.BOOL
    user.CallWindowProcW.argtypes = [C.c_void_p, W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    user.CallWindowProcW.restype = C.c_ssize_t
    if C.sizeof(C.c_void_p) == 8:
        get_long = user.GetWindowLongPtrW
        set_long = user.SetWindowLongPtrW
        get_long.restype = C.c_ssize_t
        set_long.argtypes = [W.HWND, C.c_int, C.c_ssize_t]
        set_long.restype = C.c_ssize_t
    else:
        get_long = user.GetWindowLongW
        set_long = user.SetWindowLongW
        get_long.restype = C.c_long
        set_long.argtypes = [W.HWND, C.c_int, C.c_long]
        set_long.restype = C.c_long
    get_long.argtypes = [W.HWND, C.c_int]
    dwm.DwmGetWindowAttribute.argtypes = [W.HWND, W.DWORD, C.c_void_p, W.DWORD]
    dwm.DwmGetWindowAttribute.restype = C.c_long
    _WIN_API = (user, dwm, get_long, set_long)
    return _WIN_API


def _root_hwnd(window):
    api = _win_api()
    if api is None or window is None:
        return None
    user = api[0]
    try:
        raw = window.winfo_id()
    except tk.TclError:
        return None
    return user.GetAncestor(raw, GA_ROOT) or raw


def _is_foreground_fullscreen(float_hwnd, self_hwnds=()):
    """Return True when another app covers the monitor holding float_hwnd."""
    api = _win_api()
    if api is None:
        return False
    user, dwm, get_long, _set_long = api
    try:
        fg = user.GetForegroundWindow()
        if not fg or fg in self_hwnds:
            return False
        if fg == user.GetDesktopWindow() or fg == user.GetShellWindow():
            return False
        pid = W.DWORD(0)
        user.GetWindowThreadProcessId(fg, C.byref(pid))
        if pid.value == os.getpid():
            return False
        if not user.IsWindowVisible(fg) or user.IsIconic(fg):
            return False
        cls_buf = C.create_unicode_buffer(128)
        user.GetClassNameW(fg, cls_buf, 128)
        if cls_buf.value in SHELL_CLASSES:
            return False
        fg_mon = user.MonitorFromWindow(fg, MONITOR_DEFAULTTONEAREST)
        if not fg_mon:
            return False
        if float_hwnd:
            float_mon = user.MonitorFromWindow(float_hwnd, MONITOR_DEFAULTTONEAREST)
            if float_mon and fg_mon != float_mon:
                return False
        info = _MonitorInfo(size=C.sizeof(_MonitorInfo))
        if not user.GetMonitorInfoW(fg_mon, C.byref(info)):
            return False
        mon = info.monitor
        wrect = W.RECT()
        if not user.GetWindowRect(fg, C.byref(wrect)):
            return False
        rect = wrect
        frect = W.RECT()
        if dwm.DwmGetWindowAttribute(fg, DWMWA_EXTENDED_FRAME_BOUNDS,
                                     C.byref(frect), C.sizeof(frect)) == 0:
            # Guard against DPI virtualization mismatch between DWM and GetWindowRect.
            if (abs((frect.right - frect.left) - (wrect.right - wrect.left)) < 40
                    and abs((frect.bottom - frect.top) - (wrect.bottom - wrect.top)) < 40):
                rect = frect
        style = get_long(fg, GWL_STYLE)
        if (style & WS_MAXIMIZE) and (style & WS_CAPTION) == WS_CAPTION:
            return False
        return (rect.left <= mon.left and rect.top <= mon.top
                and rect.right >= mon.right and rect.bottom >= mon.bottom)
    except Exception:
        return False


def _work_area(window, point=None):
    api = _win_api()
    if api is not None:
        user = api[0]
        position = point or (window.winfo_rootx(), window.winfo_rooty())
        info = _MonitorInfo(size=C.sizeof(_MonitorInfo))
        monitor = user.MonitorFromPoint(W.POINT(*position), MONITOR_DEFAULTTONEAREST)
        if monitor and user.GetMonitorInfoW(monitor, C.byref(info)):
            return info.work.left, info.work.top, info.work.right, info.work.bottom
    return 0, 0, window.winfo_screenwidth(), window.winfo_screenheight()


class MonitorFloat:
    """Borderless non-activating Canvas HUD: auto-passthrough, snap & fixed-slot sizing."""
    DEFAULT_PREFS = {
        'style': 'bar',       # 'bar' | 'card'
        'alpha': 0.88,        # 0.70 | 0.85 | 0.88 | 0.95 | 1.0
        'font_size': 9,       # 8 | 9 | 11
        'click_through': False,
        'auto_passthrough': True,
        'show_cpu': True,
        'show_gpu': True,
        'show_ram': True,
        'show_power': True,
    }

    def __init__(self, root, show_main, changed, position=None, *,
                 exit_app=None, is_enabled=None, prefs=None, lang='zh'):
        self.root, self.changed = root, changed
        self.lang = _norm_lang(lang)
        self.show_main = show_main
        self.exit_app = exit_app
        self.is_enabled = is_enabled or (lambda _key: True)
        self.prefs = {**self.DEFAULT_PREFS, **(prefs if isinstance(prefs, dict) else {})}
        if self.prefs['style'] not in ('bar', 'card'):
            self.prefs['style'] = 'bar'
        if not isinstance(self.prefs['alpha'], (int, float)) or not 0.4 <= self.prefs['alpha'] <= 1.0:
            self.prefs['alpha'] = 0.88
        if self.prefs['font_size'] not in (8, 9, 10, 11, 12):
            self.prefs['font_size'] = 9
        self.prefs['click_through'] = bool(self.prefs['click_through'])
        self.prefs['auto_passthrough'] = self.prefs.get('auto_passthrough', True) is not False
        for key in ('show_cpu', 'show_gpu', 'show_ram', 'show_power'):
            self.prefs[key] = self.prefs.get(key, True) is not False

        self.visible = False
        self.hover = False
        self._auto_click_through = False
        self.position = position
        self.drag = None
        self._last_battery = {}
        self._last_signature = None
        self._btn_boxes = {}
        self._slot_widths_cache = None
        self._wndproc_cb = None
        self._prev_wndproc = None
        self._subclass_hwnd = None

        self.window = tk.Toplevel(root)
        self.window.withdraw()
        self.window.title(_HUD_TEXTS[self.lang]['title'])
        self.window.overrideredirect(True)
        self.window.attributes('-topmost', True)
        self.bg = '#111115'
        self.border = '#2B2B33'
        self.fg = '#F5F5F7'
        self.muted = '#8C8C96'
        self.accent = '#44D62C'
        self.window.configure(bg=self.bg)

        self.canvas = tk.Canvas(self.window, bg=self.bg, highlightthickness=1,
                                highlightbackground=self.border, borderwidth=0)
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<ButtonPress-1>', self._press)
        self.canvas.bind('<B1-Motion>', self._drag_move)
        self.canvas.bind('<ButtonRelease-1>', self._drag_end)
        self.canvas.bind('<Double-Button-1>', lambda _e: self.show_main())
        self.canvas.bind('<Enter>', self._on_enter)
        self.canvas.bind('<Leave>', self._on_leave)
        self.canvas.bind('<Button-3>', self._context_menu)
        self.window.protocol('WM_DELETE_WINDOW', self.hide)

        self._apply_alpha()
        self._build_menu()
        self._draw(force=True)

    @property
    def effective_click_through(self):
        return bool(self.prefs['click_through']
                    or (self.prefs['auto_passthrough'] and self._auto_click_through))

    def _dpi(self):
        try:
            import apple_theme
            return apple_theme.dpi_scale(self.root)
        except Exception:
            return 1.0

    def _apply_alpha(self):
        try:
            self.window.attributes('-alpha', float(self.prefs['alpha']))
        except Exception:
            pass

    def _install_noactivate_subclass(self):
        """Intercept WM_MOUSEACTIVATE so clicks/drags never steal foreground focus."""
        api = _win_api()
        if api is None:
            return
        user, _dwm, _get_long, set_long = api
        hwnd = _root_hwnd(self.window)
        if not hwnd or self._subclass_hwnd == hwnd:
            return
        self._remove_noactivate_subclass()
        proc_type = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        @proc_type
        def wndproc(h, msg, wp, lp):
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            prev = self._prev_wndproc
            if not prev:
                return 0
            res = user.CallWindowProcW(prev, h, msg, wp, lp)
            if msg == WM_NCDESTROY:
                try:
                    set_long(h, GWLP_WNDPROC, prev.value)
                except Exception:
                    pass
                self._prev_wndproc = None
                self._subclass_hwnd = None
            return res

        self._wndproc_cb = wndproc
        new_ptr = C.cast(wndproc, C.c_void_p).value
        prev = set_long(hwnd, GWLP_WNDPROC, new_ptr)
        if prev:
            self._prev_wndproc = C.c_void_p(prev)
            self._subclass_hwnd = hwnd
        else:
            self._wndproc_cb = None

    def _remove_noactivate_subclass(self):
        hwnd, prev = self._subclass_hwnd, self._prev_wndproc
        self._subclass_hwnd = None
        self._prev_wndproc = None
        if hwnd and prev:
            api = _win_api()
            if api is not None:
                user, _dwm, _get_long, set_long = api
                try:
                    if user.IsWindow(hwnd):
                        set_long(hwnd, GWLP_WNDPROC, prev.value)
                except Exception:
                    pass
        self._wndproc_cb = None

    def _apply_exstyle(self):
        api = _win_api()
        if api is None:
            return
        try:
            user, _dwm, get_long, set_long = api
            hwnd = _root_hwnd(self.window)
            if not hwnd:
                return
            style = get_long(hwnd, GWL_EXSTYLE)
            new_style = (style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED) & ~WS_EX_APPWINDOW
            if self.effective_click_through:
                new_style |= WS_EX_TRANSPARENT
            else:
                new_style &= ~WS_EX_TRANSPARENT
            if new_style != style:
                set_long(hwnd, GWL_EXSTYLE, new_style)
                user.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                  SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
                self._apply_alpha()
        except Exception:
            pass

    def _apply_click_through(self):
        self._apply_exstyle()

    def set_auto_click_through(self, active):
        """Toggle transient fullscreen passthrough without mutating saved manual pref."""
        active = bool(active)
        if active == self._auto_click_through:
            return
        was_effective = self.effective_click_through
        self._auto_click_through = active
        if self.effective_click_through != was_effective:
            if self.effective_click_through:
                self.drag = None
                self.hover = False
            if self.visible:
                self._apply_exstyle()
                self._draw(force=True)

    def _build_menu(self):
        t = _HUD_TEXTS[self.lang]
        if getattr(self, 'menu', None) is not None:
            try:
                self.menu.destroy()
            except Exception:
                pass
        self.menu = tk.Menu(self.window, tearoff=False)
        self.style_var = tk.StringVar(value=self.prefs['style'])
        style_menu = tk.Menu(self.menu, tearoff=False)
        style_menu.add_radiobutton(label=t['bar'], value='bar', variable=self.style_var,
                                   command=lambda: self.set_pref('style', 'bar'))
        style_menu.add_radiobutton(label=t['card'], value='card', variable=self.style_var,
                                   command=lambda: self.set_pref('style', 'card'))
        self.menu.add_cascade(label=t['style_menu'], menu=style_menu)

        self.alpha_var = tk.DoubleVar(value=self.prefs['alpha'])
        alpha_menu = tk.Menu(self.menu, tearoff=False)
        for val, label in ((0.65, '65%'), (0.75, '75%'), (0.85, '85%'), (0.95, '95%'), (1.0, '100%')):
            alpha_menu.add_radiobutton(label=label, value=val, variable=self.alpha_var,
                                       command=lambda v=val: self.set_pref('alpha', v))
        self.menu.add_cascade(label=t['alpha_menu'], menu=alpha_menu)

        self.font_var = tk.IntVar(value=self.prefs['font_size'])
        font_menu = tk.Menu(self.menu, tearoff=False)
        for val, label in ((8, t['small']), (9, t['medium']), (11, t['large'])):
            font_menu.add_radiobutton(label=label, value=val, variable=self.font_var,
                                      command=lambda v=val: self.set_pref('font_size', v))
        self.menu.add_cascade(label=t['font_menu'], menu=font_menu)

        items_menu = tk.Menu(self.menu, tearoff=False)
        self.item_vars = {}
        for key, label in (('show_cpu', 'CPU'), ('show_gpu', 'GPU'),
                           ('show_ram', t['ram_item']), ('show_power', t['power_item'])):
            var = tk.BooleanVar(value=self.prefs[key])
            self.item_vars[key] = var
            items_menu.add_checkbutton(label=label, variable=var,
                                       command=lambda k=key, v=var: self.set_pref(k, bool(v.get())))
        self.menu.add_cascade(label=t['items_menu'], menu=items_menu)

        self.click_var = tk.BooleanVar(value=self.prefs['click_through'])
        self.menu.add_checkbutton(label=t['click_through'], variable=self.click_var,
                                  command=lambda: self.set_pref('click_through', bool(self.click_var.get())))
        self.auto_passthrough_var = tk.BooleanVar(value=self.prefs['auto_passthrough'])
        self.menu.add_checkbutton(label=t['auto_passthrough'], variable=self.auto_passthrough_var,
                                  command=lambda: self.set_pref('auto_passthrough', bool(self.auto_passthrough_var.get())))
        self.menu.add_separator()
        self.menu.add_command(label=t['open_main'], command=self.show_main)
        self.menu.add_command(label=t['hide_hud'], command=self.hide)
        self.menu.add_separator()
        self.exit_index = self.menu.index('end') + 1
        self.menu.add_command(label=t['exit'], command=self._exit)

    def set_language(self, lang):
        norm = _norm_lang(lang)
        if norm == self.lang:
            return
        self.lang = norm
        self.window.title(_HUD_TEXTS[self.lang]['title'])
        self._build_menu()
        self._draw(force=True)
        if self.visible and self.position is not None:
            self._place(*self.position, snap=False)

    def set_pref(self, key, value, *, persist=True):
        if key == 'alpha':
            try:
                value = max(0.4, min(1.0, round(float(value), 2)))
            except (TypeError, ValueError):
                return
            self.prefs['alpha'] = value
            self.alpha_var.set(value)
            self._apply_alpha()
            if persist and self.changed:
                self.changed()
            return
        self.prefs[key] = value
        if key == 'style':
            self.style_var.set(value)
        elif key == 'font_size':
            self.font_var.set(value)
        elif key == 'click_through':
            self.click_var.set(bool(value))
            if self.effective_click_through:
                self.hover = False
                self.drag = None
            self._apply_exstyle()
        elif key == 'auto_passthrough':
            value = bool(value)
            self.prefs[key] = value
            self.auto_passthrough_var.set(value)
            if not value:
                self._auto_click_through = False
            if self.effective_click_through:
                self.hover = False
                self.drag = None
            self._apply_exstyle()
        elif key in self.item_vars:
            self.prefs[key] = bool(value)
            self.item_vars[key].set(bool(value))
        self._draw(force=True)
        if self.visible and self.position is not None:
            self._place(*self.position, snap=False)
        if persist and self.changed:
            self.changed()

    def export_prefs(self):
        return dict(self.prefs)

    def _metrics(self, battery):
        monitor = battery.get('monitor') or {}
        cpu = monitor.get('cpu') or {}
        gpu = monitor.get('gpu') or {}
        ram = monitor.get('ram') or {}
        ac = bool(battery.get('ac_online'))
        charging = bool(battery.get('charging'))
        discharge_mw = battery.get('whole_system_discharge_mw')
        discharge_w = discharge_mw / 1000 if _finite(discharge_mw) and discharge_mw >= 0 else None
        pct = _battery_pct(battery)

        cpu_t, cpu_w = cpu.get('temperature_c'), cpu.get('power_w')
        gpu_t, gpu_w = gpu.get('temperature_c'), gpu.get('power_w')
        gpu_state = gpu.get('state')

        if cpu.get('state') == 'active':
            cpu_str = f"{cpu_t:2.0f}°C" if _finite(cpu_t) else ' — '
            cpu_p = f"{cpu_w:2.0f}W" if _finite(cpu_w) else '—W'
        else:
            cpu_str, cpu_p = '—', ''

        t = _HUD_TEXTS.get(getattr(self, 'lang', None), _HUD_TEXTS['zh'])
        if gpu_state == 'active':
            gpu_str = f"{gpu_t:2.0f}°C" if _finite(gpu_t) else ' — '
            gpu_p = f"{gpu_w:3.0f}W" if _finite(gpu_w) else '—W'
        elif gpu.get('paused'):
            gpu_str, gpu_p = t['paused'], ''
        else:
            gpu_str = {'disabled': t['disabled'], 'missing': t['missing'], 'sleeping': t['sleeping']}.get(gpu_state, '—')
            gpu_p = ''

        ram_pct = ram.get('percent')
        ram_str = f"{ram_pct:2d}%" if isinstance(ram_pct, int) else '—'

        if ac or charging:
            total_w = ((cpu_w if _finite(cpu_w) else 0) + (gpu_w if gpu_state == 'active' and _finite(gpu_w) else 0))
            if gpu.get('paused'):
                pwr_key, pwr_str, pwr_color = 'total', '—', self.muted
            elif total_w > 0:
                pwr_key, pwr_str, pwr_color = 'total', f'{total_w:3.0f}W', self.accent
            elif charging and pct is not None:
                pwr_key, pwr_str, pwr_color = 'charging', f'{pct:2d}%', '#44D62C'
            else:
                pwr_key, pwr_str, pwr_color = 'ac', 'AC', self.accent
        else:
            if pct is not None and discharge_w is not None:
                pwr_key, pwr_str, pwr_color = 'battery', f'{pct}% -{discharge_w:.1f}W', '#44D62C' if pct > 30 else '#FF9F0A'
            elif discharge_w is not None:
                pwr_key, pwr_str, pwr_color = 'discharge', f'{discharge_w:.1f}W', self.accent
            elif pct is not None:
                pwr_key, pwr_str, pwr_color = 'battery', f'{pct}%', '#44D62C'
            else:
                pwr_key, pwr_str, pwr_color = 'battery', '—', self.muted

        return {
            'cpu_temp': cpu_t, 'cpu_str': cpu_str, 'cpu_p': cpu_p,
            'gpu_temp': gpu_t, 'gpu_str': gpu_str, 'gpu_p': gpu_p, 'gpu_active': gpu_state == 'active',
            'gpu_off': gpu_state in ('disabled', 'missing'),
            'ram_pct': ram_pct, 'ram_str': ram_str,
            'pwr_key': pwr_key, 'pwr_label': t[pwr_key], 'pwr_str': pwr_str, 'pwr_color': pwr_color,
        }

    def _slot_widths(self, font_num):
        key = font_num
        if self._slot_widths_cache is None or self._slot_widths_cache[0] != key:
            c = self.canvas
            def measure(sample):
                tid = c.create_text(0, 0, text=sample, anchor='w', font=font_num)
                box = c.bbox(tid)
                c.delete(tid)
                return (box[2] - box[0]) if box else 0
            self._slot_widths_cache = (key, {
                'cpu': measure('100°C 100W'),
                'gpu': measure('100°C 175W'),
                'ram': measure('100%'),
                'total': measure('999W'),
                'charging': measure('100%'),
                'discharge': measure('99.9W'),
                'battery_dis': measure('100% -99.9W'),
                'battery': measure('100%'),
            })
        return self._slot_widths_cache[1]

    def _resize_window(self, width, height):
        """Resize only on real changes via SWP_NOACTIVATE, clamping hover growth on-screen."""
        api = _win_api()
        if api is None:
            self.window.geometry(f'{width}x{height}')
            return
        user = api[0]
        hwnd = _root_hwnd(self.window)
        if not hwnd:
            return
        if self.position is not None:
            px, py = self.position
            left, top, right, bottom = _work_area(self.root, (px, py))
            cx = max(left, min(px, right - width))
            cy = max(top, min(py, bottom - height))
            user.SetWindowPos(hwnd, None, cx, cy, width, height, SWP_NOZORDER | SWP_NOACTIVATE)
        else:
            user.SetWindowPos(hwnd, None, 0, 0, width, height, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)

    def _draw(self, force=False):
        t = _HUD_TEXTS.get(getattr(self, 'lang', None), _HUD_TEXTS['zh'])
        m = self._metrics(self._last_battery)
        eff_ct = self.effective_click_through
        sig = (self.lang, m['cpu_str'], m['cpu_p'], m['gpu_str'], m['gpu_p'], m['ram_str'],
               m['pwr_label'], m['pwr_str'], self.prefs['style'], self.prefs['font_size'],
               self.hover, eff_ct, self.prefs['show_cpu'], self.prefs['show_gpu'],
               self.prefs['show_ram'], self.prefs['show_power'])
        if not force and sig == self._last_signature:
            return
        self._last_signature = sig

        scale = self._dpi()
        fs = int(self.prefs['font_size'])
        font_lbl = ('Microsoft YaHei UI', fs, 'bold')
        font_num = ('Consolas', fs, 'bold')
        font_sm = ('Microsoft YaHei UI', max(7, fs - 1))
        c = self.canvas
        c.delete('all')
        self._btn_boxes = {}

        if self.prefs['style'] == 'bar':
            pad_x = round(8 * scale)
            h = round((20 + fs) * scale)
            x = pad_x
            cy = h // 2
            slots = self._slot_widths(font_num)
            segs = []
            if self.prefs['show_cpu']:
                c_val = f"{m['cpu_str']} {m['cpu_p']}".strip()
                min_w = slots['cpu'] if m['cpu_p'] else 0
                segs.append(('CPU', c_val, _temp_color(m['cpu_temp']), min_w))
            if self.prefs['show_gpu']:
                gc = _temp_color(m['gpu_temp']) if m['gpu_active'] else (self.accent if m.get('gpu_off') else self.muted)
                g_val = f"{m['gpu_str']} {m['gpu_p']}".strip()
                min_w = slots['gpu'] if m['gpu_active'] else 0
                segs.append(('GPU', g_val, gc, min_w))
            if self.prefs['show_ram']:
                rc = '#FF453A' if (m['ram_pct'] or 0) >= 85 else '#FF9F0A' if (m['ram_pct'] or 0) >= 70 else self.fg
                segs.append(('RAM', m['ram_str'], rc, slots['ram']))
            if self.prefs['show_power']:
                pl = m['pwr_label']
                pk = m['pwr_key']
                if pk == 'battery' and '-' in m['pwr_str']:
                    min_w = slots['battery_dis']
                else:
                    min_w = slots.get(pk, 0)
                segs.append((pl, m['pwr_str'], m['pwr_color'], min_w))
            if not segs:
                segs.append(('Vagus', t['none'], self.muted, 0))

            for idx, (tag, val, col, min_w) in enumerate(segs):
                if idx:
                    x += round(5 * scale)
                    c.create_line(x, round(6 * scale), x, h - round(6 * scale), fill=self.border)
                    x += round(5 * scale)
                t_id = c.create_text(x, cy, text=tag, anchor='w', fill=self.muted, font=font_lbl)
                x = c.bbox(t_id)[2] + round(3 * scale)
                if min_w > 0:
                    v_id = c.create_text(x + min_w, cy, text=val, anchor='e', fill=col, font=font_num)
                    actual_w = c.bbox(v_id)[2] - c.bbox(v_id)[0]
                    if actual_w > min_w:
                        c.move(v_id, actual_w - min_w, 0)
                        x += actual_w
                    else:
                        x += min_w
                else:
                    v_id = c.create_text(x, cy, text=val, anchor='w', fill=col, font=font_num)
                    x = c.bbox(v_id)[2]

            if self.hover and not eff_ct:
                x += round(6 * scale)
                bw = round(17 * scale)
                for key, symbol in (('main', '↗'), ('hide', '×')):
                    c.create_rectangle(x, cy - round(8 * scale), x + bw, cy + round(8 * scale),
                                       fill='#222229', outline='')
                    c.create_text(x + bw // 2, cy, text=symbol, fill=self.fg, font=font_sm)
                    self._btn_boxes[key] = (x, cy - round(8 * scale), x + bw, cy + round(8 * scale))
                    x += bw + round(3 * scale)
            w = x + pad_x
        else:
            pad_x, pad_y = round(10 * scale), round(8 * scale)
            row_h = round((12 + fs) * scale)
            rows = []
            if self.prefs['show_cpu']:
                rows.append(('CPU', f"{m['cpu_str']}   {m['cpu_p']}".strip(), _temp_color(m['cpu_temp'])))
            if self.prefs['show_gpu']:
                gc = _temp_color(m['gpu_temp']) if m['gpu_active'] else (self.accent if m.get('gpu_off') else self.muted)
                rows.append(('GPU', f"{m['gpu_str']}   {m['gpu_p']}".strip(), gc))
            if self.prefs['show_ram']:
                rc = '#FF453A' if (m['ram_pct'] or 0) >= 85 else '#FF9F0A' if (m['ram_pct'] or 0) >= 70 else self.fg
                rows.append((t['ram_card'], m['ram_str'], rc))
            if self.prefs['show_power']:
                rows.append((m['pwr_label'], m['pwr_str'], m['pwr_color']))
            if not rows:
                rows.append(('Vagus', t['none'], self.muted))

            w = round(176 * scale)
            h = pad_y * 2 + row_h * len(rows)
            for idx, (tag, val, col) in enumerate(rows):
                cy = pad_y + idx * row_h + row_h // 2
                c.create_oval(pad_x, cy - 3, pad_x + 6, cy + 3, fill=col, outline='')
                c.create_text(pad_x + round(12 * scale), cy, text=tag, anchor='w', fill=self.muted, font=font_lbl)
                c.create_text(w - pad_x, cy, text=val, anchor='e', fill=self.fg if col == self.muted else col,
                              font=font_num)
            if self.hover and not eff_ct:
                bw = round(18 * scale)
                bx = w - round(4 * scale) - bw * 2 - round(3 * scale)
                by = round(3 * scale)
                for key, symbol in (('main', '↗'), ('hide', '×')):
                    c.create_rectangle(bx, by, bx + bw, by + round(16 * scale), fill='#27272A', outline='')
                    c.create_text(bx + bw // 2, by + round(8 * scale), text=symbol, fill=self.fg, font=font_sm)
                    self._btn_boxes[key] = (bx, by, bx + bw, by + round(16 * scale))
                    bx += bw + round(3 * scale)

        prev_size = (getattr(self, 'WIDTH', None), getattr(self, 'HEIGHT', None))
        self.WIDTH, self.HEIGHT = max(60, w), max(24, h)
        if (self.WIDTH, self.HEIGHT) != prev_size:
            c.configure(width=self.WIDTH, height=self.HEIGHT)
            if self.visible:
                self._resize_window(self.WIDTH, self.HEIGHT)

    def _on_enter(self, _event=None):
        if not self.effective_click_through and not self.hover:
            self.hover = True
            self._draw(force=True)

    def _on_leave(self, _event=None):
        if self.hover:
            self.hover = False
            self._draw(force=True)

    def _hit(self, x, y):
        for key, (x1, y1, x2, y2) in self._btn_boxes.items():
            if x1 <= x <= x2 and y1 <= y <= y2:
                return key
        return None

    def _press(self, event):
        hit = self._hit(event.x, event.y)
        if hit == 'hide':
            self.hide()
            return
        if hit == 'main':
            self.show_main()
            return
        self.drag = (event.x_root, event.y_root, self.window.winfo_x(), self.window.winfo_y())

    def _drag_move(self, event):
        if self.drag:
            ox, oy, wx, wy = self.drag
            self._place(wx + event.x_root - ox, wy + event.y_root - oy, snap=False)

    def _drag_end(self, _event):
        if self.drag:
            self.drag = None
            self._place(self.window.winfo_x(), self.window.winfo_y(), snap=True)
            if self.changed:
                self.changed()

    def _context_menu(self, event):
        self.menu.entryconfigure(self.exit_index, state='normal' if self.exit_app and self.is_enabled('exit') else 'disabled')
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.menu.grab_release()
            except tk.TclError:
                pass
        return 'break'

    def _exit(self):
        if self.exit_app and self.is_enabled('exit'):
            self.exit_app()

    def _place(self, x, y, *, snap=True, topmost=False):
        left, top, right, bottom = _work_area(self.root, (x, y))
        x = max(left, min(int(x), right - self.WIDTH))
        y = max(top, min(int(y), bottom - self.HEIGHT))
        if snap:
            if abs(x - left) <= SNAP_PX:
                x = left + 4
            elif abs(x + self.WIDTH - right) <= SNAP_PX:
                x = right - self.WIDTH - 4
            if abs(y - top) <= SNAP_PX:
                y = top + 4
            elif abs(y + self.HEIGHT - bottom) <= SNAP_PX:
                y = bottom - self.HEIGHT - 4
        self.position = [x, y]
        api = _win_api()
        if api is not None:
            user = api[0]
            hwnd = _root_hwnd(self.window)
            if hwnd:
                insert_after = W.HWND(HWND_TOPMOST) if topmost else None
                flags = SWP_NOACTIVATE if topmost else (SWP_NOZORDER | SWP_NOACTIVATE)
                user.SetWindowPos(hwnd, insert_after, x, y, self.WIDTH, self.HEIGHT, flags)
        else:
            self.window.geometry(f'{self.WIDTH}x{self.HEIGHT}{x:+d}{y:+d}')

    def show(self):
        self.visible = True
        self._draw(force=True)
        if self.position is None:
            left, top, right, _bottom = _work_area(self.root)
            self.position = [right - self.WIDTH - 16, top + 12]
        api = _win_api()
        if api is not None:
            user = api[0]
            self.window.update_idletasks()
            self._install_noactivate_subclass()
            self._apply_exstyle()
            self._place(*self.position, snap=False, topmost=True)
            hwnd = _root_hwnd(self.window)
            if hwnd:
                user.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                user.SetWindowPos(hwnd, W.HWND(HWND_TOPMOST),
                                  self.position[0], self.position[1], self.WIDTH, self.HEIGHT,
                                  SWP_NOACTIVATE | SWP_SHOWWINDOW)
            try:
                import apple_theme
                apple_theme.apply_dwm_window(self.window, dark=True, rounded=True)
            except Exception:
                pass
            self._apply_exstyle()
        else:
            self.window.deiconify()
            self._place(*self.position, snap=False)
        if self.changed:
            self.changed()

    def hide(self):
        self.visible = False
        self.hover = False
        self.drag = None
        self.window.withdraw()
        if self.changed:
            self.changed()

    def render(self, battery):
        self._last_battery = battery or {}
        if self.visible:
            self._draw()

    def close(self):
        self.changed = None
        self.exit_app = self.is_enabled = None
        self._remove_noactivate_subclass()
        # Release Tk Variable objects on the Tk thread to avoid Tcl_AsyncDelete at exit.
        self.style_var = self.alpha_var = self.font_var = None
        self.click_var = self.auto_passthrough_var = None
        self.item_vars.clear()
        self.menu = None
        self.window.destroy()
        self.root = None


class DesktopPresence:
    def __init__(self, window, callbacks, *, on_visibility=None, settings_path=None,
                 auto_pump=True, tray_factory=TrayIcon):
        self.window = window
        self.callbacks = dict(callbacks)
        self.enabled = {}
        self.checked = {}
        self.on_visibility = on_visibility
        self.settings_path = Path(settings_path or Path(__file__).with_name('desktop_state.json'))
        self.events = queue.Queue()
        self.closed = False
        self.timer = None
        self.auto_pump = auto_pump
        self.tray = tray_factory(self.events)
        self.floating = None
        self.last_record = None
        self._last_fs_check = 0.0
        self._saved = self._load()
        self._restore_timer = window.after_idle(self._restore_float)
        if auto_pump:
            self.timer = window.after(250, self._tick)

    @property
    def available(self):
        return bool(self.tray.available)

    @property
    def float_visible(self):
        return bool(self.floating and self.floating.visible)

    @property
    def click_through(self):
        return bool(self.floating and self.floating.prefs.get('click_through'))

    @property
    def auto_passthrough(self):
        if self.floating is not None:
            return bool(self.floating.prefs.get('auto_passthrough', True))
        prefs = self._saved.get('prefs') or {}
        return prefs.get('auto_passthrough', True) is not False

    def _update_fullscreen_passthrough(self, *, force=False):
        if os.name != 'nt' or self.floating is None or not self.float_visible:
            return
        if not self.floating.prefs.get('auto_passthrough', True):
            self.floating.set_auto_click_through(False)
            return
        now = time.monotonic()
        if not force and now - self._last_fs_check < FULLSCREEN_CHECK_INTERVAL:
            return
        self._last_fs_check = now
        float_hwnd = _root_hwnd(self.floating.window)
        self_hwnds = {h for h in (_root_hwnd(self.window), float_hwnd, getattr(self.tray, 'hwnd', None)) if h}
        self.floating.set_auto_click_through(_is_foreground_fullscreen(float_hwnd, self_hwnds))

    def _load(self):
        try:
            record = json.loads(self.settings_path.read_text(encoding='utf-8'))
            floating = record.get('floating') or {}
            return floating if isinstance(floating, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def _save(self):
        if self.floating is None:
            return
        try:
            try:
                record = json.loads(self.settings_path.read_text(encoding='utf-8'))
                if not isinstance(record, dict):
                    record = {}
            except (OSError, ValueError):
                record = {}
            record['floating'] = {
                'visible': self.float_visible,
                'position': self.floating.position,
                'prefs': self.floating.export_prefs(),
            }
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.settings_path.with_suffix(self.settings_path.suffix + '.tmp')
            temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(self.settings_path)
        except OSError:
            pass

    def _restore_float(self):
        self._restore_timer = None
        if not self.closed and self._saved.get('visible') is True:
            self.toggle_float()

    def _visibility_changed(self):
        if self.closed:
            return
        self._save()
        self.set_checked({
            'float': self.float_visible,
            'float_click_through': self.click_through,
            'float_auto_passthrough': self.auto_passthrough,
        })
        if self.on_visibility:
            self.on_visibility()

    def show_main(self):
        if self.closed:
            return
        if self.window.state() in ('withdrawn', 'iconic'):
            self.window.deiconify()
        self.window.lift()
        self.window.focus_force()
        self._visibility_changed()

    def hide_main(self):
        if self.closed or not self.available:
            return False
        self.window.withdraw()
        self._visibility_changed()
        return True

    def toggle_float(self):
        if self.closed:
            return False
        if self._restore_timer is not None:
            self.window.after_cancel(self._restore_timer)
            self._restore_timer = None
        if self.floating is None:
            position = self._saved.get('position')
            if not (isinstance(position, (list, tuple)) and len(position) == 2
                    and all(type(value) is int and abs(value) <= 100000 for value in position)):
                position = None
            prefs = self._saved.get('prefs')
            self.floating = MonitorFloat(
                self.window, self.show_main, self._visibility_changed, position,
                exit_app=lambda: self.dispatch('exit'),
                is_enabled=lambda key: self.enabled.get(key, True),
                prefs=prefs,
            )
        if self.floating.visible:
            self.floating.hide()
        else:
            self.floating.render(self.last_record or {})
            self.floating.show()
            self._update_fullscreen_passthrough(force=True)
        return self.float_visible

    def toggle_click_through(self):
        if self.closed or self.floating is None:
            return False
        self.floating.set_pref('click_through', not self.floating.prefs['click_through'])
        return self.floating.prefs['click_through']

    def toggle_auto_passthrough(self):
        if self.closed or self.floating is None:
            return self.auto_passthrough
        nxt = not self.floating.prefs['auto_passthrough']
        self.floating.set_pref('auto_passthrough', nxt)
        if nxt:
            self._update_fullscreen_passthrough(force=True)
        return nxt

    def set_enabled(self, values):
        self.enabled = dict(values)
        self.tray.set_state(enabled=self.enabled)

    def render(self, battery_record):
        if battery_record is not None:
            self.last_record = battery_record
        if self.floating and self.float_visible and battery_record:
            self.floating.render(battery_record)

    def set_checked(self, values):
        self.checked.update(values)
        self.checked['float'] = self.float_visible
        self.checked['float_click_through'] = self.click_through
        self.checked['float_auto_passthrough'] = self.auto_passthrough
        self.tray.set_state(checked=self.checked)

    def pump(self):
        if self.closed:
            return
        for _ in range(32):
            try:
                key = self.events.get_nowait()
            except queue.Empty:
                break
            self.dispatch(key)
            if self.closed:
                break
        if not self.closed:
            self._update_fullscreen_passthrough()

    def dispatch(self, key):
        if self.closed or not self.enabled.get(key, True):
            return
        if key == 'open':
            self.show_main()
        elif key == 'float':
            self.toggle_float()
        elif key == 'float_click_through':
            self.toggle_click_through()
        elif key == 'float_auto_passthrough':
            self.toggle_auto_passthrough()
        else:
            callback = self.callbacks.get(key)
            if callback:
                callback()

    def _tick(self):
        self.timer = None
        self.pump()
        if not self.closed and self.auto_pump:
            self.timer = self.window.after(250, self._tick)

    def close(self):
        if self.closed:
            return
        self._save()
        self.closed = True
        for timer in (self.timer, self._restore_timer):
            if timer is not None:
                self.window.after_cancel(timer)
        self.timer = self._restore_timer = None
        if self.floating:
            self.floating.close()
            self.floating = None
        self.callbacks.clear()
        self.on_visibility = None
        self.tray.close()

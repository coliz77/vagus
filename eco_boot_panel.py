"""Vagus Control Center (Route A1: DPI v2 Tkinter fallback, 4 flat views, local locks).

Layout:
  • Normal resizable desktop window (~560x640 logical, DPI-scaled).
  • Single-row live monitor strip (CPU / GPU / RAM / Details).
  • 4 flat navigation tabs (zero nested tabs, zero modal bloat):
      总览 (one screen reaches all high-frequency toggles)
      散热与灯效 (Blade 16 fans + HyperBoost pad + collapsed Custom/Lighting)
      处理器 (HX 370 Windows power console + collapsed Curve Optimizer)
      加速 (lossless memory release + user-session process cleanup)
"""
import json
import ntpath
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk


ROOT = Path(__file__).resolve().parent
BATTERY_INTERVAL_MS = 500
CORE_MODES = (('静音', 5), ('平衡', 0), ('性能', 2), ('HyperBoost', 7))
EXTRA_MODES = {'电池平衡': 6, '电池省电': 3, '自定义': 4}
ALL_MODE_LABELS = {0: '平衡', 2: '性能', 3: '电池省电', 4: '自定义', 5: '静音', 6: '电池平衡', 7: 'HyperBoost'}
CHARGE_QUICK = (60, 80, 100)
CHARGE_ALL = (50, 55, 60, 65, 70, 75, 80, 100)


def battery_text(record):
    if record.get('charging'):
        return '正在充电'
    if record.get('ac_online'):
        return '已接通电源'
    watts = record.get('whole_system_discharge_mw')
    if isinstance(watts, (int, float)) and not isinstance(watts, bool) and watts >= 0:
        return f'{watts / 1000:.1f} W'
    return '—'


def _battery_pct(record):
    rem, full = record.get('remaining_capacity_mwh'), record.get('max_capacity_mwh')
    if isinstance(rem, (int, float)) and isinstance(full, (int, float)) and full > 0:
        return max(0, min(100, round(rem * 100 / full)))
    return None


def summarize(record):
    state = record.get('gpu_modes') or {}
    sb = record.get('secure_boot_active')
    security = ('安全启动已开启' if sb is True
                else '安全启动未开启' if sb is False
                else '安全启动：未确认')
    return {'mode': state.get('title', 'Windows 运行时控制'),
            'message': state.get('message', ''),
            'power': battery_text(record.get('battery') or {}),
            'security': security}


def error_summary(error):
    text = str(error).strip()
    known = (
        ('Eco db read failed', '无法读取 BIOS 的 db/dbx，请以管理员运行并刷新。'),
        ('Eco dbx revoked', '当前 Eco 文件或证书已被 dbx 吊销，不能启用。'),
        ('Eco db missing', 'BIOS 的 db 尚未允许当前 EcoBootPersistent.efi。'),
        ('win32_error=19', '固件写保护拒绝更改显卡模式。'),
        ('Persistent Eco rollback incomplete', '持续 Eco 回滚未完成，请先切回标准模式并重启。'),
        ('Secure Boot active', '请先在 BIOS 开启安全启动。'),
        ('BootNext is pending', '已有待执行的启动请求。'),
        ('Eco request already exists', '已有 Eco 请求。'),
    )
    for key, message in known:
        if key in text:
            return message
    return (text.splitlines()[0] if text else '未知错误')[:200]


class EcoPanel:
    def __init__(self, window, controller=None, display_backend=None, battery_reader=None,
                 enable_shortcuts=False, quick_backends=None, enable_extensions=False,
                 extension_backends=None, enable_presence=False, presence_factory=None,
                 autostart_backend=None):
        self.window, self.eco = window, controller
        if controller is None:
            import gpu_power
            self._status_fn = gpu_power.runtime_status
        else:
            self._status_fn = controller.status
        if display_backend is None:
            import display_refresh
            display_backend = display_refresh
        self.display = display_backend
        if battery_reader is None:
            from battery_poll import BatteryPoller
            from system_monitor import Controller as Monitor
            if self.eco is not None and hasattr(self.eco, 'port'):
                read_battery = self.eco.port.battery
            else:
                import eco_control
                read_battery = eco_control.battery
            battery_reader = BatteryPoller(read_battery, sensors=Monitor())
        self.battery_reader = battery_reader
        self.extensions = bool(enable_extensions)
        self.enable_shortcuts = bool(enable_shortcuts)
        self.quick_power_backend = None
        self.brightness_backend = None
        if quick_backends is not None:
            self.quick_power_backend, self.brightness_backend = quick_backends
        elif enable_shortcuts:
            import quick_power
            import display_brightness
            self.quick_power_backend = quick_power
            self.brightness_backend = display_brightness
        ext_gpu = (extension_backends or {}).get('gpu', {})
        self.gpu_backend = ext_gpu.get('backend')
        self.charge_backend = ext_gpu.get('charge')
        if self.extensions:
            if self.gpu_backend is None:
                import gpu_runtime
                self.gpu_backend = gpu_runtime
            if self.charge_backend is None:
                import temporary_charge
                self.charge_backend = temporary_charge.Controller()
        if autostart_backend is None:
            import autostart
            autostart_backend = autostart
        self.autostart = autostart_backend

        # Queues & per-domain local locks (brightness / RAM / power never lock the whole app).
        self.pending = queue.Queue()
        self.job_queue = queue.Queue()
        self.desktop_pending = queue.Queue()
        self.domain_busy = set()
        self.busy = False  # True only for exclusive boot/eco firmware ops.
        self.closing = False
        self.close_after_charge = False
        self.active_page = 'daily'
        self.panels = {}
        self.quick = None
        self.snapshot = {}
        self.status_valid = False
        self.latest_log = None
        self.settings_panel = None
        self.presence = None
        self.operation_locked = False
        self.autostart_busy = False
        self.autostart_record = {'enabled': False}
        self.gpu_record = {}
        self.blade_overview = {'mode': None, 'hyperboost_available': False, 'charge_percent': None}
        self.charge_record = {}
        self.power_mode_guid = 'unknown'
        self.power_plan_ok = False
        self.brightness_state = {}
        self.displays = {}
        self.display_status_note = ''
        self.pending_display = None
        self.display_deadline = 0
        self.auto_charge_attempted = None
        self.last_battery = {}
        self.battery_paused = False
        self.battery_updating = False
        self._pad_auto_sampling_active = False
        self.battery_timer = self.display_timer = self.poll_timer = self.job_timer = self.expiry_timer = None
        self._toast_timer = None
        self._resume_timer = None
        self._resume_checked_startup = False
        self._resume_retried = False
        self._switch_plan = None
        self._single_display = True

        set_consumer = getattr(self.battery_reader, 'set_consumer', None)
        if set_consumer is not None:
            set_consumer(self.consume_pad_monitor)

        self.ui_path = ROOT / 'ui_preferences.json'
        try:
            self.ui_preferences = json.loads(self.ui_path.read_text(encoding='utf-8'))
            if not isinstance(self.ui_preferences, dict):
                self.ui_preferences = {}
        except (ValueError, OSError):
            self.ui_preferences = {}
        self.close_to_tray = tk.BooleanVar(value=self.ui_preferences.get('close_to_tray', True) is not False)
        self.auto_reassert_gpio = tk.BooleanVar(value=self.ui_preferences.get('auto_reassert_gpio', False) is True)
        self.appearance_var = tk.StringVar(
            value=self.ui_preferences.get('appearance')
            if self.ui_preferences.get('appearance') in ('system', 'light', 'dark') else 'system')
        self.autostart_var = tk.BooleanVar(value=False)
        self.float_var = tk.BooleanVar(value=False)
        self.hyperboost_link = tk.BooleanVar(value=True)
        self.message = tk.StringVar(value='')
        self.security = tk.StringVar(value='安全启动：读取中')
        self.power = tk.StringVar(value='—')
        self.power_sub = tk.StringVar(value='整机功率')

        # Window setup with DPI v2 scaling.
        import apple_theme
        self.palette = apple_theme.apply_style(window, self.appearance_var.get())
        scale = apple_theme.dpi_scale(window)
        self._dpi_scale = scale
        window.title('Vagus 控制中心')
        def dim(key, default, minimum, maximum):
            try:
                return min(maximum, max(minimum, int(self.ui_preferences.get(key, default))))
            except (TypeError, ValueError, OverflowError):
                return min(maximum, default)
        default_w = round(560 * scale)
        default_h = round(650 * scale)
        min_w = round(440 * scale)
        min_h = round(400 * scale)
        w = dim('width', default_w, min_w, window.winfo_screenwidth())
        h = dim('height', default_h, min_h, max(min_h, window.winfo_screenheight() - 60))
        window.geometry(f'{w}x{h}')
        window.minsize(min_w, min_h)

        # ---- Root shell ----
        frame = ttk.Frame(window, padding=(12, 8))
        frame.pack(fill='both', expand=True)

        # Header
        header = ttk.Frame(frame)
        header.pack(fill='x')
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text='Vagus', style='Title.TLabel').grid(row=0, column=0, sticky='w')
        pwr_box = ttk.Frame(header)
        pwr_box.grid(row=0, column=1, sticky='e', padx=10)
        ttk.Label(pwr_box, textvariable=self.power, style='Power.TLabel').pack(side='left')
        ttk.Label(pwr_box, textvariable=self.power_sub, style='Muted.TLabel').pack(side='left', padx=(5, 0))
        self.menu_button = ttk.Menubutton(header, text='工具')
        self.menu_button.grid(row=0, column=2, sticky='e')
        self._build_menu()

        # Compact single-row monitor strip
        from monitor_view import MonitorView
        self.monitor_view = MonitorView(frame)
        self.monitor_view.window.pack(fill='x', pady=(6, 5))

        # 4 flat navigation pills
        navigation = ttk.Frame(frame, style='PillBar.TFrame', padding=3)
        navigation.pack(fill='x', pady=(0, 6))
        self.nav_buttons = {}
        nav_items = [('daily', '总览'), ('hardware', '散热与灯效'), ('cpu', '处理器'), ('boost', '加速')]
        for col, (key, text) in enumerate(nav_items):
            navigation.columnconfigure(col, weight=1, uniform='nav')
            button = ttk.Button(navigation, text=text, style='Nav.TButton',
                                command=lambda page=key: self.select_page(page))
            button.grid(row=0, column=col, sticky='ew', padx=(0 if col == 0 else 3, 0))
            self.nav_buttons[key] = button
            window.bind(f'<Control-Key-{col + 1}>', lambda _, page=key: self.select_page(page))

        # Footer (packed before notebook so it always stays visible)
        bottom = ttk.Frame(frame)
        bottom.pack(side='bottom', fill='x', pady=(5, 0))
        ttk.Label(bottom, textvariable=self.security, style='Muted.TLabel').pack(side='left')
        self.exit_button = ttk.Button(bottom, text='退出', style='DangerQuiet.TButton',
                                      command=self.close, width=5)
        self.exit_button.pack(side='right', padx=(5, 0))
        self.refresh_button = ttk.Button(bottom, text='刷新', command=self.refresh, width=6)
        self.refresh_button.pack(side='right')
        self.toast_label = ttk.Label(frame, textvariable=self.message, style='Muted.TLabel',
                                     wraplength=round(520 * scale), justify='left')
        self.toast_label.pack(side='bottom', fill='x', pady=(3, 0))

        # Pages notebook (hidden tab strip)
        from responsive_ui import ScrollPage
        self.notebook = ttk.Notebook(frame, style='Pages.TNotebook')
        self.notebook.pack(fill='both', expand=True)
        self.pages, self.page_content = {}, {}
        for key, label in nav_items:
            page = ScrollPage(self.notebook, padding=4)
            self.notebook.add(page, text=label)
            self.pages[key] = page
            self.page_content[key] = page.content

        self._build_overview(self.page_content['daily'])
        self.notebook.bind('<<NotebookTabChanged>>', self.page_changed)

        # Window bindings
        window.protocol('WM_DELETE_WINDOW', self.request_close)
        window.bind('<Map>', self.visibility_changed, add='+')
        window.bind('<Unmap>', self.visibility_changed, add='+')
        window.bind('<Control-m>', lambda _: self.toggle_float())
        window.bind('<Control-w>', lambda _: self.request_close())

        # Tray presence
        if enable_presence:
            from desktop_presence import DesktopPresence
            self.presence = (presence_factory or DesktopPresence)(window, {
                'open': self.show_main,
                'restart': self.restart_app,
                'float': self.toggle_float,
                'boost_memory': lambda: self.quick_boost('standard'),
                'battery': lambda: self.tray_preset('battery'),
                'daily': lambda: self.tray_preset('daily'),
                'performance': lambda: self.tray_preset('performance'),
                'gpu_off': lambda: self.tray_gpu(False),
                'gpu_on': lambda: self.tray_gpu(True),
                'gpu_quiet': lambda: self._defer_gpu_monitor(30),
                'display_change': self._defer_gpu_monitor,
                'device_balanced': lambda: self.tray_device_mode(0),
                'device_performance': lambda: self.tray_device_mode(2),
                'device_hyperboost': lambda: self.tray_device_mode(7),
                'device_quiet': lambda: self.tray_device_mode(5),
                'device_battery_balanced': lambda: self.tray_device_mode(6),
                'device_battery_saver': lambda: self.tray_device_mode(3),
                'device_custom': lambda: self.tray_device_mode(4),
                'autostart': lambda: self.toggle_autostart(not self.autostart_record.get('enabled')),
                'power_resume': self.on_power_resume,
                'exit': self.close,
            }, on_visibility=self.sampling_visibility_changed,
                settings_path=ROOT / 'desktop_state.json', auto_pump=False)
            self.float_var.set(self.presence.float_visible)
            self.start_autostart_job()

        # Load cached charge token safely.
        if self.charge_backend is not None:
            try:
                self.charge_record['token'] = self.charge_backend.token()
            except Exception:
                pass

        self._render_navigation()
        self.controls()
        # Initial parallel non-blocking reads.
        self.read_displays()
        self.update_battery()
        self._kick_overview_reads()
        self.start('status', self._status_fn)

    # ---- Menus ---------------------------------------------------------
    def _build_menu(self):
        self.menu = tk.Menu(self.menu_button, tearoff=False)
        self.menu.add_command(label='一键释放内存', command=lambda: self.quick_boost('standard'))
        self.menu.add_command(label='恢复 NVIDIA 服务 / FrameView', command=self.restore_nvidia_services)
        self.menu.add_separator()
        self.menu.add_command(label='查看诊断记录', command=self.open_logs)
        self.menu.add_command(label='重置本次功耗统计', command=self.reset_monitor)
        self.menu.add_separator()
        self.menu.add_checkbutton(label='监控浮窗', variable=self.float_var, command=self.toggle_float)
        self.menu.add_checkbutton(label='关闭窗口时留在托盘', variable=self.close_to_tray,
                                  command=self.save_ui_preferences)
        self.menu.add_checkbutton(label='开机自启', variable=self.autostart_var,
                                  command=lambda: self.toggle_autostart())
        self.appearance_menu = tk.Menu(self.menu, tearoff=False)
        for mode_key, mode_label in (('system', '跟随系统'), ('light', '浅色外观'), ('dark', '深色外观')):
            self.appearance_menu.add_radiobutton(
                label=mode_label, value=mode_key, variable=self.appearance_var,
                command=self.apply_appearance)
        self.menu.add_cascade(label='界面外观', menu=self.appearance_menu)
        self.menu.add_separator()
        self.menu.add_command(label='重启 Vagus', command=self.restart_app)
        self.menu.add_command(label='退出程序', command=self.close)
        self.menu_button.configure(menu=self.menu)

    # ---- One-Screen Overview -------------------------------------------
    def _build_overview(self, parent):
        from responsive_ui import Disclosure
        from apple_theme import Tooltip

        # 1. Performance Mode + Windows Power Mode
        perf = ttk.LabelFrame(parent, text='性能模式', padding=(10, 7))
        perf.pack(fill='x', pady=(0, 6))
        perf_row = ttk.Frame(perf)
        perf_row.pack(fill='x')
        self.perf_buttons = {}
        for col, (label, mode) in enumerate(CORE_MODES):
            perf_row.columnconfigure(col, weight=1, uniform='perf')
            btn = ttk.Button(perf_row, text=label, style='Pill.TButton',
                             command=lambda m=mode: self.set_device_mode(m))
            btn.grid(row=0, column=col, sticky='ew', padx=(0 if col == 0 else 4, 0))
            self.perf_buttons[mode] = btn
        self.extra_mode_var = tk.StringVar(value='更多')
        self.extra_mode_box = ttk.Combobox(perf_row, textvariable=self.extra_mode_var,
                                           values=list(EXTRA_MODES), state='readonly', width=7)
        self.extra_mode_box.grid(row=0, column=len(CORE_MODES), padx=(5, 0))
        self.extra_mode_box.bind('<<ComboboxSelected>>', self._extra_mode_selected)

        link_row = ttk.Frame(perf)
        link_row.pack(fill='x', pady=(5, 0))
        self.hb_link_check = ttk.Checkbutton(
            link_row, text='HyperBoost 联动自动风扇与底座高档', variable=self.hyperboost_link)
        self.hb_link_check.pack(side='left')
        info = ttk.Label(link_row, text='ⓘ', style='Muted.TLabel', cursor='question_arrow')
        info.pack(side='right')
        Tooltip(info, '进入 HyperBoost 时自动切到风扇自动温控（解锁 5400 RPM）并把底座拉到 2700 RPM；'
                      '退出时自动还原底座风速。')

        win_row = ttk.Frame(perf)
        win_row.pack(fill='x', pady=(5, 0))
        ttk.Label(win_row, text='Windows 电源', style='Muted.TLabel').pack(side='left', padx=(0, 8))
        self.win_mode_buttons = {}
        modes = (('961cc777-2547-4f9d-8174-7d86181b8a7a', '最佳能效'),
                 (None, '平衡'),
                 ('ded574b5-45a0-4f42-8737-46345c09c238', '最佳性能'))
        for guid, label in modes:
            btn = ttk.Button(win_row, text=label, style='Pill.TButton',
                             command=lambda g=guid: self.set_win_power_mode(g))
            btn.pack(side='left', expand=True, fill='x', padx=(0, 4))
            self.win_mode_buttons[guid] = btn

        # 2. Windows Runtime GPU control (GPIO power-cut scheme)
        gpu = ttk.LabelFrame(parent, text='显卡模式（Windows 运行时）', padding=(10, 8))
        gpu.pack(fill='x', pady=(0, 6))
        gpu_row = ttk.Frame(gpu)
        gpu_row.pack(fill='x')
        gpu_row.columnconfigure((0, 1), weight=1, uniform='gpu_main')
        self.quick_gpu_on = ttk.Button(gpu_row, text='开启 / 恢复独显', style='Pill.TButton',
                                       command=lambda: self.tray_gpu(True))
        self.quick_gpu_on.grid(row=0, column=0, sticky='ew', padx=(0, 4))
        self.quick_gpu_off = ttk.Button(gpu_row, text='关闭独显（GPIO 关电）', style='Pill.TButton',
                                        command=lambda: self.tray_gpu(False))
        self.quick_gpu_off.grid(row=0, column=1, sticky='ew', padx=(4, 0))

        gpu_status_row = ttk.Frame(gpu)
        gpu_status_row.pack(fill='x', pady=(6, 0))
        self.mode = tk.StringVar(value='正在读取…')
        self.gpu_state_text = tk.StringVar(value='正在读取…')
        ttk.Label(gpu_status_row, textvariable=self.gpu_state_text, style='Muted.TLabel').pack(side='left')
        self.gpu_svc_btn = ttk.Button(gpu_status_row, text='恢复 NV 服务', style='Quiet.TButton',
                                      command=self.restore_nvidia_services)
        self.gpu_svc_btn.pack(side='right')
        self.gpu_gpio_btn = ttk.Button(gpu_status_row, text='补拉 GPIO', style='Quiet.TButton',
                                       command=self.cut_gpio_only)
        self.gpu_gpio_btn.pack(side='right', padx=(0, 4))

        self.auto_reassert_check = ttk.Checkbutton(
            gpu, text='休眠唤醒后自动拉低独显 GPIO',
            variable=self.auto_reassert_gpio, command=self.save_ui_preferences)
        self.auto_reassert_check.pack(anchor='w', pady=(4, 0))

        self.gpu_drawer = Disclosure(gpu, '查看独显占用进程 (0)',
                                     on_open=lambda _body: self.read_gpu_status())
        self.gpu_drawer.pack(fill='x', pady=(3, 0))
        body = self.gpu_drawer.body
        self.gpu_proc_tree = ttk.Treeview(body, columns=('pid', 'name', 'mem'), show='headings', height=3)
        for key, label, width in (('pid', 'PID', 52), ('name', '独显占用程序', 220), ('mem', '显存+共享', 90)):
            self.gpu_proc_tree.heading(key, text=label)
            self.gpu_proc_tree.column(key, width=width, minwidth=44, stretch=key == 'name')
        self.gpu_proc_tree.pack(fill='x', pady=(0, 4))
        drawer_foot = ttk.Frame(body)
        drawer_foot.pack(fill='x')
        self.runtime_gpu_note = tk.StringVar(value='')
        ttk.Label(drawer_foot, textvariable=self.runtime_gpu_note, style='Muted.TLabel').pack(side='left')
        self.gpu_refresh_btn = ttk.Button(drawer_foot, text='刷新占用', style='Pill.TButton',
                                          command=self.read_gpu_status)
        self.gpu_refresh_btn.pack(side='right')

        # 3. Screen & Battery (2-column compact card)
        sb = ttk.Frame(parent)
        sb.pack(fill='x', pady=(0, 6))
        sb.columnconfigure((0, 1), weight=1, uniform='sb')

        screen = ttk.LabelFrame(sb, text='屏幕', padding=(10, 7))
        screen.grid(row=0, column=0, sticky='nsew', padx=(0, 4))
        self.display_choice = tk.StringVar()
        self.display_box = ttk.Combobox(screen, textvariable=self.display_choice, state='readonly', width=14)
        self.display_box.bind('<<ComboboxSelected>>', lambda _: self.choose_display())

        self.rate_container = ttk.Frame(screen)
        self.rate_container.pack(fill='x')
        self.rate_pills_frame = ttk.Frame(self.rate_container)
        self.rate_box_row = ttk.Frame(self.rate_container)
        ttk.Label(self.rate_box_row, text='刷新率', style='Muted.TLabel').pack(side='left', padx=(0, 6))
        self.rate_choice = tk.StringVar()
        self.rate_box = ttk.Combobox(self.rate_box_row, textvariable=self.rate_choice, state='readonly', width=10)
        self.rate_box.pack(side='left', fill='x', expand=True)
        self.rate_box.bind('<<ComboboxSelected>>', lambda _: self.apply_display())
        self.display_note = tk.StringVar(value='')
        self.display_note_label = ttk.Label(self.rate_container, textvariable=self.display_note,
                                            style='Muted.TLabel', wraplength=round(220 * self._dpi_scale), justify='left')
        self.rate_buttons = {}

        self.confirm_row = ttk.Frame(screen)
        self.countdown = tk.StringVar()
        ttk.Label(self.confirm_row, textvariable=self.countdown, style='Muted.TLabel').pack(side='left')
        ttk.Button(self.confirm_row, text='保留', style='Pill.TButton', command=self.keep_display).pack(side='right')
        ttk.Button(self.confirm_row, text='恢复', style='Pill.TButton', command=self.restore_display).pack(side='right', padx=3)

        b_row = ttk.Frame(screen)
        b_row.pack(fill='x', pady=(6, 0))
        ttk.Label(b_row, text='亮度', style='Muted.TLabel').pack(side='left')
        self.bright_text = tk.StringVar(value='—')
        ttk.Label(b_row, textvariable=self.bright_text, style='Muted.TLabel').pack(side='right')
        self.bright_val = tk.DoubleVar(value=50)
        self.bright_scale = ttk.Scale(screen, from_=0, to=100, variable=self.bright_val,
                                      command=lambda v: self.bright_text.set(f'{round(float(v))}%'))
        self.bright_scale.pack(fill='x', pady=(2, 0))
        self.bright_scale.bind('<ButtonRelease-1>', lambda _: self.apply_brightness())
        for key in ('Left', 'Right', 'Home', 'End'):
            self.bright_scale.bind('<KeyRelease-' + key + '>', lambda _: self.apply_brightness())

        battery = ttk.LabelFrame(sb, text='电池', padding=(10, 7))
        battery.grid(row=0, column=1, sticky='nsew', padx=(4, 0))
        cap_row = ttk.Frame(battery)
        cap_row.pack(fill='x')
        self.charge_buttons = {}
        for pct in CHARGE_QUICK:
            btn = ttk.Button(cap_row, text=f'{pct}%', style='Pill.TButton', width=4,
                             command=lambda p=pct: self.set_charge_limit(p))
            btn.pack(side='left', expand=True, fill='x', padx=(0, 3))
            self.charge_buttons[pct] = btn
        self.charge_more_var = tk.StringVar(value='')
        self.charge_more_box = ttk.Combobox(cap_row, textvariable=self.charge_more_var,
                                            values=[f'{v}%' for v in CHARGE_ALL], state='readonly', width=5)
        self.charge_more_box.pack(side='left')
        self.charge_more_box.bind('<<ComboboxSelected>>', self._charge_more_selected)

        chg_act = ttk.Frame(battery)
        chg_act.pack(fill='x', pady=(6, 0))
        self.temp_full_btn = ttk.Button(chg_act, text='临时充满 (12h)', style='Pill.TButton',
                                        command=self.toggle_temp_charge)
        self.temp_full_btn.pack(fill='x')
        self.battery_health_text = tk.StringVar(value='健康度 —')
        ttk.Label(battery, textvariable=self.battery_health_text, style='Muted.TLabel').pack(anchor='w', pady=(4, 0))

        # 4. Compact RAM quick-boost strip
        ram_bar = ttk.Frame(parent, style='PillBar.TFrame', padding=(10, 6))
        ram_bar.pack(fill='x')
        self.ram_summary = tk.StringVar(value='内存 —')
        self.ram_label = ttk.Label(ram_bar, textvariable=self.ram_summary,
                                   background=self.palette['bg_subtle'])
        self.ram_label.pack(side='left')
        self.quick_boost_btn = ttk.Button(ram_bar, text='一键释放内存', style='Pill.TButton',
                                          command=lambda: self.quick_boost('standard'))
        self.quick_boost_btn.pack(side='right')

    # ---- Appearance & Navigation ---------------------------------------
    def apply_appearance(self):
        import apple_theme
        self.palette = apple_theme.apply_style(self.window, self.appearance_var.get())
        self.monitor_view.sync_theme(self.palette)
        self.ram_label.configure(background=self.palette['bg_subtle'])
        for page in self.pages.values():
            sync = getattr(page, 'sync_background', None)
            if sync:
                sync(self.palette['bg_window'])
        hardware = self.panels.get('hardware')
        pad = getattr(hardware, 'pad_panel', None)
        if pad is not None and hasattr(pad, 'draw_curve'):
            pad.draw_curve()
        boost = self.panels.get('boost')
        if boost is not None and hasattr(boost, 'sync_theme'):
            boost.sync_theme(self.palette)
        self.save_ui_preferences()

    def _render_navigation(self):
        for key, button in self.nav_buttons.items():
            button.configure(style='Selected.Nav.TButton' if key == self.active_page else 'Nav.TButton')

    def select_page(self, key):
        if key in self.pages:
            self.notebook.select(self.pages[key])
            self.page_changed()

    def page_changed(self, _event=None):
        selected = self.notebook.select()
        key = next((name for name, page in self.pages.items() if str(page) == selected), 'daily')
        previous = self.active_page
        self.active_page = key
        self._render_navigation()
        if previous == 'hardware' and key != 'hardware' and 'hardware' in self.panels:
            release = getattr(self.panels['hardware'], 'release_channel', None)
            if release:
                release()
        if key == 'daily':
            return
        if key in self.panels:
            # Stale-while-revalidate: keep showing cached UI while refreshing quietly.
            panel = self.panels[key]
            if not getattr(panel, 'busy', False) and not self.busy:
                if key == 'boost':
                    panel.refresh_ram()
                elif key in ('cpu', 'hardware'):
                    panel.read(preserve_edits=True)
            return
        if key == 'hardware':
            import hardware_panel
            child = hardware_panel.embed(self.page_content[key], eco_locked=self.eco_power_locked(),
                                         on_busy=lambda b: self._set_domain('hardware', b))
            child.hyperboost_link = self.hyperboost_link
        elif key == 'cpu':
            import cpu_panel
            child = cpu_panel.embed(self.page_content[key],
                                    on_busy=lambda b: self._set_domain('cpu', b))
        else:
            import cleanup_panel
            child = cleanup_panel.embed(self.page_content[key],
                                        on_busy=lambda b: self._set_domain('boost', b))
        self.panels[key] = child
        child.window.pack(fill='both', expand=True)
        self.controls()

    # ---- Per-domain async runner ---------------------------------------
    def _set_domain(self, domain, active):
        if active:
            self.domain_busy.add(domain)
        else:
            self.domain_busy.discard(domain)
        self.controls()

    def _run_domain(self, domain, work, done, *, message=None):
        if domain in self.domain_busy or self.busy or self.closing:
            return False
        self.domain_busy.add(domain)
        if message:
            self.set_toast(message, auto_clear=False)
        self.controls()

        def runner():
            result, error = None, None
            sensors = getattr(self.battery_reader, 'sensors', None)
            switching = getattr(sensors, 'set_gpu_switching', None) if domain == 'gpu_switch' else None
            try:
                if switching:
                    switching(True)
                result = work()
            except Exception as exc:
                error = exc
            finally:
                if switching:
                    try:
                        switching(False, settle=True)
                    except Exception as exc:
                        error = error or exc
            self.job_queue.put((domain, result, error, done))

        threading.Thread(target=runner, name=f'SO6110-{domain}', daemon=True).start()
        if self.job_timer is None:
            self.job_timer = self.window.after(60, self._poll_jobs)
        return True

    def _poll_jobs(self):
        self.job_timer = None
        while not self.closing:
            try:
                domain, result, error, done = self.job_queue.get_nowait()
            except queue.Empty:
                break
            self.domain_busy.discard(domain)
            try:
                done(result, error)
            except Exception as exc:
                self.set_toast('未完成：' + error_summary(exc))
            self.controls()
        if self.domain_busy and not self.closing and self.job_timer is None:
            self.job_timer = self.window.after(60, self._poll_jobs)

    def set_toast(self, text, *, auto_clear=True):
        if self._toast_timer is not None:
            self.window.after_cancel(self._toast_timer)
            self._toast_timer = None
        self.message.set(text)
        if auto_clear and text:
            self._toast_timer = self.window.after(4500, lambda: self.message.set(''))

    # ---- Initial lightweight reads -------------------------------------
    def _kick_overview_reads(self):
        if self.brightness_backend is not None:
            self._run_domain('brightness_read', self.brightness_backend.snapshot, self._on_brightness_read)
        if self.quick_power_backend is not None:
            self._run_domain('power_read', self.quick_power_backend.snapshot, self._on_power_read)
        if self.gpu_backend is not None:
            self._run_domain('gpu_read', self._read_gpu_snapshot, self._on_gpu_read)
        def read_blade():
            import blade_control
            snap = blade_control.snapshot_features(('performance', 'charge_limit'))
            perf = snap.get('features', {}).get('performance') or {}
            chg = snap.get('features', {}).get('charge_limit') or {}
            return {
                'mode': perf.get('mode'),
                'hyperboost_available': bool(perf.get('hyperboost_available')),
                'charge_percent': chg.get('percent'),
            }
        self._run_domain('blade_read', read_blade, self._on_blade_read)

    def _on_brightness_read(self, result, error):
        if error is not None:
            self.brightness_state = {'available': False}
            self.bright_text.set('—')
        else:
            self.brightness_state = result or {}
            if self.brightness_state.get('available'):
                self.bright_val.set(self.brightness_state['percent'])
                self.bright_text.set(f"{self.brightness_state['percent']}%")
            else:
                self.bright_text.set('不可用')

    def _on_power_read(self, result, error):
        if error is None and isinstance(result, dict):
            self.power_mode_guid = result.get('overlay_guid')
            self.power_plan_ok = bool(result.get('plan_guid'))

    def _on_gpu_read(self, result, error):
        if error is None and isinstance(result, dict):
            self.gpu_record = result
            self._render_gpu_drawer()

    def _on_blade_read(self, result, error):
        if error is None and isinstance(result, dict):
            self.blade_overview.update(result)
            if isinstance(result.get('charge_percent'), int):
                self.charge_record['percent'] = result['charge_percent']
                self.charge_more_var.set(f"{result['charge_percent']}%")

    # ---- High-frequency Overview actions -------------------------------
    def _extra_mode_selected(self, _event=None):
        mode = EXTRA_MODES.get(self.extra_mode_var.get())
        self.extra_mode_var.set('更多')
        if mode is not None:
            self.set_device_mode(mode)

    def set_device_mode(self, mode):
        if mode not in ALL_MODE_LABELS:
            return
        if 'hardware' in self.domain_busy or 'device_mode' in self.domain_busy:
            return
        link = bool(self.hyperboost_link.get())
        hardware = self.panels.get('hardware')
        backend = hardware.backend if hardware is not None else None
        pad_ctrl = getattr(getattr(hardware, 'pad_panel', None), 'backend', None)
        def work():
            if backend is None:
                import blade_control
                mod = blade_control
            else:
                mod = backend
            try:
                return mod.set_performance(mode, auto_fan_on_hyperboost=link,
                                           link_cooling_pad=link, pad_controller=pad_ctrl)
            except TypeError:
                return mod.set_performance(mode)
        def done(result, error):
            if error is not None:
                self.set_toast('性能模式未切换：' + error_summary(error))
                return
            self.blade_overview['mode'] = mode
            extra = []
            if isinstance(result, dict) and result.get('auto_fan_switched'):
                extra.append('风扇已切自动')
            pad_sum = ((result or {}).get('cooling_pad_sync') or {}).get('summary') if isinstance(result, dict) else None
            if pad_sum:
                extra.append(pad_sum.rstrip('。'))
            self.set_toast(f'性能模式：{ALL_MODE_LABELS[mode]}' + ((' · ' + '，'.join(extra)) if extra else ''))
            if hardware is not None and not hardware.busy:
                hardware.read(preserve_edits=True)
        self._run_domain('device_mode', work, done, message=f'正在切换到{ALL_MODE_LABELS[mode]}…')

    def set_win_power_mode(self, guid):
        if self.quick_power_backend is None:
            return
        def work():
            return self.quick_power_backend.set_power_mode(guid)
        def done(result, error):
            if error is not None:
                self.set_toast('电源模式未切换：' + error_summary(error))
                return
            self.power_mode_guid = guid
            label = (result or {}).get('result', {}).get('label') or (result or {}).get('summary') or '已切换'
            self.set_toast(f'Windows 电源模式：{label}')
            cpu = self.panels.get('cpu')
            if cpu is not None and not cpu.busy:
                cpu.read()
        self._run_domain('power_mode', work, done, message='正在切换 Windows 电源模式…')

    def apply_brightness(self):
        state = self.brightness_state or {}
        if not state.get('available') or self.brightness_backend is None:
            return
        percent = round(self.bright_val.get())
        levels = state.get('levels') or list(range(101))
        percent = min(levels, key=lambda v: abs(v - percent))
        self.bright_val.set(percent)
        self.bright_text.set(f'{percent}%')
        if percent == state.get('percent'):
            return
        def done(result, error):
            if error is not None:
                rb = getattr(error, 'readback', None)
                if isinstance(rb, dict):
                    self._on_brightness_read(rb, None)
                self.set_toast('亮度未调整：' + error_summary(error))
            else:
                self._on_brightness_read(result, None)
                self.set_toast(f'亮度已调至 {percent}%')
        self._run_domain('brightness', lambda: self.brightness_backend.set_brightness(
            percent, instance=state.get('instance')), done)

    def _charge_more_selected(self, _event=None):
        try:
            pct = int(self.charge_more_var.get().rstrip('%'))
            if pct in CHARGE_ALL:
                self.set_charge_limit(pct)
        except ValueError:
            pass

    def set_charge_limit(self, percent):
        if percent not in CHARGE_ALL:
            return
        def work():
            import blade_control
            return blade_control.set_charge_limit(percent)
        def done(_res, error):
            if error is not None:
                self.set_toast('充电上限未修改：' + error_summary(error))
                return
            self.blade_overview['charge_percent'] = percent
            self.charge_record['percent'] = percent
            self.charge_more_var.set(f'{percent}%')
            self.set_toast(f'充电上限已设为 {percent}%')
        self._run_domain('charge', work, done, message=f'正在设置充电上限 {percent}%…')

    def toggle_temp_charge(self):
        if self.charge_backend is None:
            return
        token = self.charge_record.get('token') or {}
        active = token.get('status') in ('pending', 'active', 'restoring')
        def work():
            return self.charge_backend.finish(token.get('id')) if active else self.charge_backend.begin(12)
        def done(result, error):
            if error is not None:
                self.set_toast('临时充满未完成：' + error_summary(error))
                return
            if isinstance(result, dict):
                self.charge_record.update(result)
            if active:
                self.set_toast('已结束临时充满并恢复原充电上限。')
            else:
                self.set_toast('已开启临时充满（充满/12h/退出自动恢复）。')
        self._run_domain('charge', work, done, message='正在切换临时充满…')

    def quick_boost(self, mode='standard'):
        def work():
            import memory_booster
            return memory_booster.release_memory(mode=mode)
        def done(result, error):
            if error is not None:
                self.set_toast('内存释放未完成：' + error_summary(error))
                return
            if isinstance(result, dict):
                after = result.get('after') or {}
                if after.get('available'):
                    self.ram_summary.set(f"内存 {after['percent']}%（{after['used_mb']/1024:.1f}/{after['total_mb']/1024:.1f} GB）")
                self.set_toast(result.get('summary') or '内存释放完成。')
                boost = self.panels.get('boost')
                if boost is not None and not boost.busy:
                    boost.refresh_ram()
        self._run_domain('boost', work, done, message='正在释放内存…')

    # ---- GPU runtime switching (unified in Overview) -------------------
    def _read_gpu_snapshot(self):
        rec = dict(self.gpu_backend.snapshot() or {})
        if (rec.get('cut_supported') is True and rec.get('nvidia_state') in ('disabled', 'missing')
                and 'gpio_state' not in rec):
            try:
                import gpu_power
                rec['gpio_state'] = gpu_power.read_gpio_state()
            except Exception as exc:
                rec['gpio_state'] = {'available': False, 'error': str(exc)}
        return rec

    def _gpu_phase(self):
        st = self.gpu_record.get('nvidia_state', 'unknown')
        if st == 'enabled':
            return 'on'
        if st == 'error':
            return 'error'
        if st in ('disabled', 'missing'):
            gpio = self.gpu_record.get('gpio_state') or {}
            if gpio.get('gpio_low') is True:
                return 'off_low'
            if gpio.get('gpio_high') is True:
                return 'off_high'
            if st == 'disabled' or gpio.get('has_session') is True:
                return 'off_unknown'
            return 'missing'
        return 'unknown'

    def read_gpu_status(self, *, quiet=False):
        if self.gpu_backend is None:
            return
        self._run_domain('gpu_read', self._read_gpu_snapshot, self._on_gpu_read,
                         message=None if quiet else '正在读取独显状态…')

    def _render_gpu_drawer(self):
        phase_labels = {
            'on': '状态：独显运行中（混合模式）',
            'off_low': '状态：GPIO40/9 为低（未测量供电轨电压）',
            'off_high': '状态：独显已停用 · GPIO 为高',
            'off_unknown': '状态：独显已停用（GPIO 未读取）',
            'missing': '状态：独显未枚举',
            'error': '状态：独显驱动异常',
            'unknown': '状态：待确认',
        }
        if self.status_valid and not self.runtime_gpu_allowed():
            gate_msg = str((self.snapshot.get('gpu_modes') or {}).get('message') or '当前不是已生效的标准模式。')
            self.gpu_state_text.set(('暂不可切：' + gate_msg)[:48])
        else:
            self.gpu_state_text.set(self.gpu_record.get('cut_driver_reason') or
                                    phase_labels.get(self._gpu_phase(), '状态：待确认'))
        st = self.gpu_record.get('nvidia_state', 'unknown')
        self.gpu_proc_tree.delete(*self.gpu_proc_tree.get_children())
        activity = self.gpu_record.get('activity') or {}
        sys_disp = {r.get('pid') for r in self.gpu_record.get('system_display_processes') or []
                    if isinstance(r, dict) and r.get('identity_confirmed') is True}
        procs = activity.get('processes') or []
        for row in procs:
            mb = ((row.get('dedicated_bytes') or 0) + (row.get('shared_bytes') or 0)) / 1048576
            name = 'System（驱动内存）' if row.get('pid') == 4 else row.get('name') or '未知'
            if row.get('pid') in sys_disp:
                name += '（系统显示）'
            self.gpu_proc_tree.insert('', 'end', values=(row.get('pid'), name, f'{mb:.1f} MiB'))
        self.gpu_drawer.set_text(f'查看独显占用进程 ({len(procs)})')
        reasons = (self.gpu_record.get('reasons') or {}).get('disable') or []
        self.runtime_gpu_note.set(('暂不能停用：' + '；'.join(reasons[:2])) if reasons else
                                  '已就绪，可安全停用独显。' if st == 'enabled' else '')

    def tray_gpu(self, enabled):
        if self.closing or self.gpu_backend is None or not self.runtime_gpu_allowed():
            if not self.runtime_gpu_allowed():
                self.set_toast('仅已生效的标准模式可使用 Windows 独显开关。')
            return
        if not enabled:
            import gpu_switch
            def done(plan, error):
                if error is not None or plan is None:
                    self.set_toast('无法关闭独显：' + error_summary(error))
                    return
                self._confirm_gpu_off(plan)
            self._run_domain('gpu_switch', lambda: gpu_switch.prepare_off(self.gpu_backend),
                             done, message='正在检查独显占用…')
        else:
            import gpu_switch
            def done(result, error):
                if error is not None:
                    self.set_toast('恢复独显未完成：' + error_summary(error))
                    messagebox.showerror('独显操作未完成', error_summary(error), parent=self.window)
                else:
                    ok = (result or {}).get('success') is not False
                    self.set_toast((result or {}).get('summary', '独显已恢复。').splitlines()[0])
                    if not ok:
                        messagebox.showerror('独显操作未完成', (result or {}).get('summary', ''), parent=self.window)
                self.read_gpu_status()
            self._run_domain('gpu_switch', lambda: gpu_switch.restore(self.gpu_backend),
                             done, message='正在恢复独显及 NVIDIA 服务…')

    def _confirm_gpu_off(self, plan):
        queued = False
        try:
            app_lines, svc_lines = [], []
            for item in plan.targets:
                if item.get('kind') in ('unknown', 'protected', 'self_ui'):
                    messagebox.showwarning('暂时无法关闭独显', item['name'] + '：' + item['reason'],
                                           parent=self.window)
                    return
                raw = str(item.get('path') or item.get('name') or '应用')
                exe_part, bracket, tag = raw.partition(' [')
                short = ntpath.basename(exe_part.strip()) or raw
                entry = f'• {short}（PID {item["pid"]}）' + (f'  [{tag}' if bracket else '')
                (svc_lines if bracket else app_lines).append(entry)
            sections = list(getattr(plan, 'warnings', []))
            if app_lines:
                sections.append('将请求退出的应用：\n' + '\n'.join(app_lines[:10])
                                + (f'\n…等共 {len(app_lines)} 项' if len(app_lines) > 10 else ''))
            if svc_lines:
                sections.append('将自动暂停/刷新的后台组件（恢复时还原）：\n' + '\n'.join(svc_lines[:8]))
            prompt = '\n\n'.join(sections)
            verb = {'disable': '停用独显驱动', 'release': '释放占用'}.get(plan.action, '关闭独显')
            accepted = not prompt or messagebox.askyesno(
                verb, prompt + f'\n\n确认继续{verb}？', parent=self.window)
            if accepted:
                from gpu_panel import confirm_gpu_choices
                choices = confirm_gpu_choices(plan, self.window)
                self._switch_plan = plan
                def done(result, error):
                    p, self._switch_plan = self._switch_plan, None
                    if p is not None:
                        p.close()
                    if error is not None or (result or {}).get('success') is False:
                        msg = error_summary(error) if error else (result or {}).get('summary', '未能关闭独显。')
                        self.set_toast(verb + '未完成：' + msg.splitlines()[0])
                        messagebox.showerror('独显操作未完成', msg, parent=self.window)
                    else:
                        self.set_toast(verb + '完成。')
                    self.read_gpu_status()
                queued = self._run_domain('gpu_switch', lambda: plan.execute(acknowledged=True, choices=choices),
                                          done, message=f'正在{verb}…')
        finally:
            if not queued:
                plan.close()

    def cut_gpio_only(self):
        if (self.gpu_backend is None or not self.runtime_gpu_allowed()
                or self.gpu_record.get('cut_supported') is not True):
            return
        import gpu_power
        def done(_res, error):
            if error is not None:
                self.set_toast('GPIO 关电未完成：' + error_summary(error))
                messagebox.showerror('GPIO 关电', error_summary(error), parent=self.window)
            else:
                self.set_toast('GPIO 关电完成。')
            self.read_gpu_status(quiet=True)
        self._run_domain('gpu_switch', gpu_power.cut_gpio_only, done, message='正在执行 GPIO 关电…')

    def _defer_gpu_monitor(self, seconds=4.0):
        sensors = getattr(self.battery_reader, 'sensors', None)
        if hasattr(sensors, 'defer_gpu'):
            sensors.defer_gpu(seconds)
            if seconds == 30:
                self.set_toast('独显监控已暂停，30 秒后自动恢复。')

    def on_power_resume(self):
        self._defer_gpu_monitor()
        self._resume_retried = False
        self.schedule_resume_check(delay_ms=2500, reason='resume')

    def schedule_resume_check(self, delay_ms=2500, reason='resume'):
        if self.closing or self.gpu_backend is None or not self.auto_reassert_gpio.get():
            return
        if self._resume_timer is not None:
            try:
                self.window.after_cancel(self._resume_timer)
            except tk.TclError:
                pass
        self._resume_timer = self.window.after(
            delay_ms, lambda r=reason: self._run_resume_check(r))

    def _run_resume_check(self, reason='resume'):
        self._resume_timer = None
        if self.closing or self.gpu_backend is None or not self.auto_reassert_gpio.get():
            return
        if (not self.status_valid or self.busy or 'gpu_switch' in self.domain_busy
                or self.pending_display is not None):
            if not self._resume_retried:
                self._resume_retried = True
                self.schedule_resume_check(delay_ms=3000, reason=reason)
            return
        if not self.runtime_gpu_allowed():
            return
        import gpu_power
        if not gpu_power.has_pending_resume_session():
            return
        def done(result, error):
            if error is not None:
                self.set_toast('自动拉低独显 GPIO 未完成：' + error_summary(error))
                return
            action = (result or {}).get('action')
            if action == 'cut':
                label = '启动' if reason == 'startup' else '唤醒'
                self.set_toast(f'{label}后已自动拉低独显 GPIO（GPIO40/9）。')
                self.read_gpu_status(quiet=True)
            elif action == 'retryable':
                if not self._resume_retried:
                    self._resume_retried = True
                    self.schedule_resume_check(delay_ms=3000, reason=reason)
                else:
                    self.set_toast('自动拉低独显 GPIO 跳过：' + error_summary(
                        (result or {}).get('error') or '环境未就绪'))
            elif action == 'error':
                self.set_toast('自动拉低独显 GPIO 未完成：' + error_summary(
                    (result or {}).get('error') or '安全检查未通过'))
        self._run_domain('gpu_switch', gpu_power.reassert_after_resume, done)

    def restore_nvidia_services(self):
        if self.gpu_backend is None:
            return
        import gpu_switch
        def done(result, error):
            if error is not None:
                self.set_toast('服务恢复未完成：' + error_summary(error))
                messagebox.showerror('恢复 NVIDIA 服务', error_summary(error), parent=self.window)
            else:
                self.set_toast((result or {}).get('summary', 'NVIDIA 服务已恢复。'))
        self._run_domain('gpu_switch', lambda: gpu_switch.restore_services(self.gpu_backend),
                         done, message='正在恢复 NVIDIA 服务 / FrameView…')

    # ---- Tray & Desktop helpers ----------------------------------------
    def save_ui_preferences(self):
        if self.window.state() == 'normal':
            self.ui_preferences.update(width=self.window.winfo_width(), height=self.window.winfo_height())
        self.ui_preferences['close_to_tray'] = self.close_to_tray.get()
        self.ui_preferences['auto_reassert_gpio'] = self.auto_reassert_gpio.get()
        self.ui_preferences['appearance'] = self.appearance_var.get()
        try:
            temporary = self.ui_path.with_suffix('.json.tmp')
            temporary.write_text(json.dumps(self.ui_preferences, indent=2) + '\n', encoding='utf-8')
            temporary.replace(self.ui_path)
        except OSError:
            pass

    def show_main(self):
        if self.presence is not None:
            self.presence.show_main()
        else:
            self.window.deiconify()
            self.window.lift()

    def toggle_float(self):
        if self.presence is not None:
            self.presence.toggle_float()
            self.float_var.set(self.presence.float_visible)
            self.presence.render(self.battery_reader.latest)

    def request_close(self):
        if self.presence is not None and self.close_to_tray.get() and self.presence.available:
            if self.restore_display():
                self.save_ui_preferences()
                if self.presence.hide_main():
                    return
        self.close()

    def restart_app(self):
        if self.busy or 'gpu_switch' in self.domain_busy:
            messagebox.showinfo('正在处理', '请等待硬件操作完成后再重启。', parent=self.window)
            return
        if Path(sys.executable).name.lower() == 'vagus.exe':
            cmd = [sys.executable, '--restart']
        else:
            cmd = [sys.executable, str(ROOT / 'eco_boot_panel.py'), '--restart']
        self.close(charge_checked=True)
        try:
            subprocess.Popen(cmd, cwd=str(ROOT), close_fds=True)
        except OSError:
            pass

    def tray_preset(self, name):
        if self.closing or self.busy or self.quick_power_backend is None:
            return
        def work():
            return self.quick_power_backend.apply_preset(name, scope=None)
        def done(result, error):
            if error is not None:
                self.set_toast('预设未应用：' + error_summary(error))
            else:
                rb = (result or {}).get('readback') or {}
                if 'overlay_guid' in rb:
                    self.power_mode_guid = rb['overlay_guid']
                self.set_toast((result or {}).get('summary', '方案已应用。'))
        self._run_domain('power_mode', work, done, message='正在应用电源方案…')

    def tray_device_mode(self, mode):
        if self.closing or self.busy or mode not in ALL_MODE_LABELS:
            return
        self.set_device_mode(mode)

    def start_autostart_job(self, enabled=None):
        if self.closing or self.autostart_busy:
            return
        self.autostart_busy = True
        backend, pending = self.autostart, self.desktop_pending
        def work():
            result, error = None, None
            try:
                result = backend.snapshot() if enabled is None else backend.set_enabled(enabled)
            except Exception as exc:
                error = str(exc)
            pending.put((enabled, result, error))
        threading.Thread(target=work, name='SO6110Autostart', daemon=True).start()

    def toggle_autostart(self, enabled=None):
        if self.autostart_busy:
            self.autostart_var.set(bool(self.autostart_record.get('enabled')))
            return
        enabled = self.autostart_var.get() if enabled is None else bool(enabled)
        self.start_autostart_job(enabled)

    def poll_desktop_jobs(self):
        try:
            requested, result, error = self.desktop_pending.get_nowait()
        except queue.Empty:
            return
        self.autostart_busy = False
        if result is not None:
            self.autostart_record = result
        self.autostart_var.set(bool(self.autostart_record.get('enabled')))
        if error and requested is not None:
            self.show_main()
            messagebox.showerror('开机启动未完成', error, parent=self.window)
        self.controls()

    def start_in_tray(self):
        if self.presence is None or not self.presence.hide_main():
            self.window.deiconify()

    # ---- Battery & Sensor polling --------------------------------------
    def _monitor_visible(self):
        state = self.window.state()
        return state not in ('iconic', 'withdrawn') or bool(self.presence and self.presence.float_visible) or (
            self.presence is None and state == 'withdrawn')

    def _pad_backend(self):
        hardware = self.panels.get('hardware')
        return getattr(getattr(hardware, 'pad_panel', None), 'backend', None)

    def consume_pad_monitor(self, record):
        if self.closing or self.busy:
            return
        backend = self._pad_backend()
        consume = getattr(backend, 'consume_monitor', None)
        if consume is not None and getattr(backend, 'auto_active', False):
            consume(record.get('monitor') or {})

    def _sync_sampling(self):
        visible = self._monitor_visible()
        pad = self._pad_backend()
        auto_active = bool(getattr(pad, 'auto_active', False))
        self._pad_auto_sampling_active = auto_active
        set_auto_blocked = getattr(pad, 'set_auto_blocked', None)
        if set_auto_blocked is not None:
            set_auto_blocked(self.busy)
        token = self.charge_record.get('token') or {}
        bg_charge = token.get('status') in ('pending', 'active', 'restoring')
        monitor_needed = visible or auto_active
        setter = getattr(self.battery_reader, 'set_interval', None)
        if setter is not None:
            setter(.5 if visible else 2.0)
        blocker = getattr(self.battery_reader, 'set_monitor_blocked', None)
        if blocker is not None:
            blocker(self.busy or not monitor_needed)
        paused = not monitor_needed and not bg_charge
        if paused != self.battery_paused:
            self.battery_paused = paused
            method = getattr(self.battery_reader, 'pause' if paused else 'resume', None)
            if method:
                method()

    def sampling_visibility_changed(self):
        if self.closing:
            return
        self.float_var.set(bool(self.presence and self.presence.float_visible))
        self._sync_sampling()
        if self.battery_timer is None:
            self.update_battery()
        if not self._monitor_visible() and not self.busy:
            hardware = self.panels.get('hardware')
            if hardware is not None and not hardware.busy:
                hardware.release_channel()

    def update_battery(self):
        if self.battery_updating or self.closing:
            return
        self.battery_updating = True
        try:
            self._update_battery()
        finally:
            self.battery_updating = False

    def _update_battery(self):
        self.battery_timer = None
        if self.closing:
            return
        if self.presence is not None:
            self.presence.pump()
            if self.closing:
                return
        self.poll_desktop_jobs()
        auto_active = bool(getattr(self._pad_backend(), 'auto_active', False))
        if auto_active != self._pad_auto_sampling_active:
            self._sync_sampling()
        if self.battery_paused and self.presence is None:
            return
        record = self.battery_reader.latest
        if record is not None:
            self.last_battery = record
            hardware = self.panels.get('hardware')
            refresh_auto = getattr(getattr(hardware, 'pad_panel', None), 'refresh_auto_status', None)
            if refresh_auto is not None:
                refresh_auto()
            mon = record.get('monitor') or {}
            if self._monitor_visible():
                self.monitor_view.render(mon)
            if self.presence is not None:
                self.presence.render(record)
            text = battery_text(record)
            if self.power.get() != text:
                self.power.set(text)
            pct = _battery_pct(record)
            sub = f'{pct}%' if pct is not None else ('AC' if record.get('ac_online') else '整机')
            if self.power_sub.get() != sub:
                self.power_sub.set(sub)
            health = record.get('health_percent')
            cycles = record.get('cycle_count')
            h_parts = []
            if isinstance(health, (int, float)):
                h_parts.append(f'健康度 {health:.1f}%')
            if cycles is not None:
                h_parts.append(f'循环 {cycles}')
            if h_parts:
                ht = ' · '.join(h_parts)
                if self.battery_health_text.get() != ht:
                    self.battery_health_text.set(ht)
            ram = mon.get('ram') or {}
            if isinstance(ram.get('percent'), int):
                rt = f"内存 {ram['percent']}%（{ram['used_gb']:.1f}/{ram['total_gb']:.1f} GB）"
                if self.ram_summary.get() != rt:
                    self.ram_summary.set(rt)
            # Check temporary charge expiry safely.
            token = self.charge_record.get('token') or {}
            if (self.charge_backend is not None and 'charge' not in self.domain_busy
                    and not self.busy and token.get('id') != self.auto_charge_attempted):
                import temporary_charge
                if temporary_charge.due(token, record):
                    self.auto_charge_attempted = token.get('id')
                    self.toggle_temp_charge()
        self.battery_timer = self.window.after(BATTERY_INTERVAL_MS, self.update_battery)

    def reset_monitor(self):
        sensors = getattr(self.battery_reader, 'sensors', None)
        if sensors is not None:
            sensors.reset()

    def visibility_changed(self, event):
        if event.widget is not self.window:
            return
        try:
            state = self.window.state()
        except tk.TclError:
            return
        if state in ('iconic', 'withdrawn') and (state == 'iconic' or self.presence is not None):
            self._sync_sampling()
            if self.presence is not None:
                return
            if self.battery_paused and self.battery_timer is not None:
                self.window.after_cancel(self.battery_timer)
                self.battery_timer = None
        elif event.type == tk.EventType.Map and state in ('normal', 'zoomed'):
            self._sync_sampling()
            if self.battery_timer is None:
                self.update_battery()

    # ---- Display refresh rate (capsules for single display) -------------
    def read_displays(self):
        selected = (self.displays.get(self.display_choice.get()) or {}).get('device')
        try:
            data = self.display.snapshot()
            self.display_status_note = data.get('note') or ''
            self.displays = {
                f"{i + 1} · " + (item['kind'] + ' · ' if item.get('kind') else '') + item['name']: item
                for i, item in enumerate(data['displays'])}
            self.display_box.configure(values=list(self.displays))
            self._single_display = len(self.displays) <= 1
            if self._single_display:
                self.display_box.pack_forget()
            else:
                self.display_box.pack(fill='x', pady=(0, 4), before=self.rate_container)
            choice = next((label for label, item in self.displays.items()
                           if item['device'] == (selected or data.get('primary'))), '')
            self.display_choice.set(choice or next(iter(self.displays), ''))
            self.choose_display()
        except Exception as exc:
            self.displays = {}
            self._rebuild_rate_pills([], None, unsupported_reason='刷新率读取失败：' + error_summary(exc))

    def _rebuild_rate_pills(self, rates, current_hz, unsupported_reason=None):
        for child in self.rate_pills_frame.winfo_children():
            child.destroy()
        self.rate_buttons = {}
        self.rate_pills_frame.pack_forget()
        self.rate_box_row.pack_forget()
        self.display_note_label.pack_forget()
        rates = list(rates or [])
        if len(rates) <= 3 and rates:
            for col, hz in enumerate(rates):
                self.rate_pills_frame.columnconfigure(col, weight=1, uniform='hz')
                btn = ttk.Button(
                    self.rate_pills_frame, text=f'{hz} Hz',
                    style='Selected.Pill.TButton' if hz == current_hz else 'Pill.TButton',
                    command=lambda target=hz: self.apply_display(target))
                btn.grid(row=0, column=col, sticky='ew', padx=(0 if col == 0 else 4, 0))
                self.rate_buttons[hz] = btn
            self.display_note.set('')
            self.rate_pills_frame.pack(fill='x')
        elif rates:
            self.rate_box.configure(values=[f'{hz} Hz' for hz in rates])
            self.rate_choice.set(f'{current_hz} Hz' if current_hz else '')
            self.display_note.set('')
            self.rate_box_row.pack(fill='x')
        else:
            self.rate_box.configure(values=[])
            self.rate_choice.set('')
            self.display_note.set(unsupported_reason or '当前显示器无可选刷新率。')
            self.display_note_label.pack(fill='x')

    def choose_display(self):
        item = self.displays.get(self.display_choice.get()) or {}
        self._rebuild_rate_pills(
            item.get('rates', []), item.get('current_hz'),
            unsupported_reason=item.get('unsupported_reason'))
        if hasattr(self, 'quick_gpu_off'):
            self.controls()

    def apply_display(self, target_hz=None):
        if self.busy or not self.restore_display():
            return
        item = self.displays.get(self.display_choice.get())
        if not item:
            return
        try:
            hz = int(target_hz) if target_hz is not None else int(self.rate_choice.get().split()[0])
            if hz == item['current_hz']:
                return
            result = self.display.apply(item['device'], hz)
            self.pending_display = result['previous']
            self.display_deadline = time.monotonic() + 15
            self.confirm_row.pack(fill='x', pady=(4, 0), after=self.rate_container)
            self.controls()
            self.display_tick()
        except Exception as exc:
            if item.get('current_hz'):
                self.rate_choice.set(f"{item['current_hz']} Hz")
            self.set_toast('刷新率未切换：' + error_summary(exc))

    def display_tick(self):
        self.display_timer = None
        seconds = max(0, int(self.display_deadline - time.monotonic() + 0.999))
        if not seconds:
            self.restore_display()
            return
        self.countdown.set(f'{seconds}s 后恢复')
        self.display_timer = self.window.after(1000, self.display_tick)

    def clear_display_confirmation(self):
        if self.display_timer is not None:
            self.window.after_cancel(self.display_timer)
            self.display_timer = None
        self.pending_display = None
        self.confirm_row.pack_forget()
        self.read_displays()
        self.controls()

    def restore_display(self):
        if self.pending_display is None:
            return True
        try:
            self.display.revert(self.pending_display)
        except Exception as exc:
            if getattr(exc, 'transaction_closed', False):
                self.clear_display_confirmation()
                return True
            if self.display_timer is not None:
                self.window.after_cancel(self.display_timer)
                self.display_timer = None
            self.countdown.set('恢复失败')
            return False
        self.clear_display_confirmation()
        return True

    def keep_display(self):
        if self.pending_display is None:
            return
        try:
            self.display.keep(self.pending_display)
        except Exception as exc:
            self.set_toast('未能保存：' + error_summary(exc))
            self.restore_display()
            return
        self.clear_display_confirmation()
        self.set_toast('刷新率已保存。')

    # ---- Control state sync (per-domain locks) -------------------------
    def controls(self):
        if self.closing:
            return
        firmware_locked = self.busy or self.pending_display is not None
        hw_busy = 'hardware' in self.domain_busy or 'device_mode' in self.domain_busy
        gpu_busy = 'gpu_switch' in self.domain_busy
        self.operation_locked = firmware_locked or gpu_busy

        self._sync_sampling()

        # Performance buttons
        cur_mode = self.blade_overview.get('mode')
        hb_ok = bool(self.blade_overview.get('hyperboost_available') or cur_mode == 7)
        for mode, btn in self.perf_buttons.items():
            enabled = not firmware_locked and not hw_busy and (mode != 7 or hb_ok)
            btn.configure(state='normal' if enabled else 'disabled',
                          style='Selected.Pill.TButton' if mode == cur_mode else 'Pill.TButton')
        self.extra_mode_box.configure(state='disabled' if (firmware_locked or hw_busy) else 'readonly')
        self.hb_link_check.configure(state='disabled' if (firmware_locked or hw_busy) else 'normal')

        # Windows power mode pills (independent local lock!)
        win_ready = self.quick_power_backend is not None and not self.busy and 'power_mode' not in self.domain_busy
        for guid, btn in self.win_mode_buttons.items():
            btn.configure(state='normal' if win_ready else 'disabled',
                          style='Selected.Pill.TButton' if guid == self.power_mode_guid else 'Pill.TButton')

        # GPU runtime buttons (GPIO power-cut scheme)
        runtime_ready = (not firmware_locked and not gpu_busy
                         and self.runtime_gpu_allowed() and self.gpu_backend is not None)
        phase = self._gpu_phase()
        cut_supported = self.gpu_record.get('cut_supported') is True
        action = self.gpu_record.get('action')
        self.quick_gpu_on.configure(
            state='normal' if runtime_ready and self.gpu_record.get('can_restore') else 'disabled',
            style='Selected.Pill.TButton' if phase == 'on' else 'Pill.TButton')
        self.quick_gpu_off.configure(
            text={'cut': '关闭独显（GPIO 关电）', 'release': '释放占用'}.get(action, '停用独显'),
            state='normal' if runtime_ready and action in ('cut', 'disable', 'release') and phase != 'off_low' else 'disabled',
            style='Selected.Pill.TButton' if phase == 'off_low' else 'Pill.TButton')
        self.gpu_gpio_btn.configure(
            state='normal' if (runtime_ready and cut_supported and phase == 'off_high'
                               and (self.gpu_record.get('gpio_state') or {}).get('can_reassert')) else 'disabled',
            style='Selected.Pill.TButton' if phase == 'off_high' else 'Quiet.TButton')
        self.auto_reassert_check.configure(state='normal' if cut_supported and not gpu_busy else 'disabled')
        self.gpu_svc_btn.configure(state='normal' if runtime_ready else 'disabled')
        self.gpu_refresh_btn.configure(state='normal' if not gpu_busy and 'gpu_read' not in self.domain_busy else 'disabled')

        # Display & brightness (independent!)
        self.display_box.configure(state='disabled' if self.busy else 'readonly')
        self.rate_box.configure(state='disabled' if (self.busy or not self.rate_box.cget('values')) else 'readonly')
        for hz, btn in self.rate_buttons.items():
            btn.configure(state='disabled' if self.busy else 'normal')
        b_ok = bool(self.brightness_state.get('available')) and 'brightness' not in self.domain_busy
        self.bright_scale.configure(state='normal' if b_ok else 'disabled')

        # Battery charge (independent!)
        chg_busy = 'charge' in self.domain_busy or firmware_locked
        cur_cap = self.charge_record.get('percent')
        for pct, btn in self.charge_buttons.items():
            btn.configure(state='disabled' if chg_busy else 'normal',
                          style='Selected.Pill.TButton' if pct == cur_cap else 'Pill.TButton')
        self.charge_more_box.configure(state='disabled' if chg_busy else 'readonly')
        token = self.charge_record.get('token') or {}
        active_full = token.get('status') in ('pending', 'active', 'restoring')
        self.temp_full_btn.configure(
            text='结束临时充满' if active_full else '临时充满 (12h)',
            style='Selected.Pill.TButton' if active_full else 'Pill.TButton',
            state='normal' if (self.charge_backend is not None and not chg_busy) else 'disabled')

        # RAM boost (completely independent!)
        boost_busy = 'boost' in self.domain_busy
        self.quick_boost_btn.configure(state='disabled' if boost_busy else 'normal')

        # Only block tab switching during exclusive boot-mode firmware ops.
        for button in self.nav_buttons.values():
            button.configure(state='disabled' if self.busy else 'normal')
        self.refresh_button.configure(state='disabled' if firmware_locked else 'normal')
        self.exit_button.configure(state='disabled' if (self.busy or gpu_busy) else 'normal')

        # Child panels stay unblocked by unrelated local jobs (brightness/RAM/power!).
        if 'hardware' in self.panels:
            self.panels['hardware'].set_blocked(firmware_locked or gpu_busy or 'device_mode' in self.domain_busy)
            self.panels['hardware'].set_eco_locked(self.eco_power_locked())
        if 'cpu' in self.panels:
            self.panels['cpu'].set_blocked(self.busy or 'power_mode' in self.domain_busy)
        if 'boost' in self.panels:
            self.panels['boost'].set_blocked(self.busy or 'boost' in self.domain_busy)

        # Sync tray state.
        if self.presence is not None:
            p_ready = self.power_plan_ok and not self.busy and 'power_mode' not in self.domain_busy
            self.presence.set_enabled({
                'battery': p_ready, 'daily': p_ready, 'performance': p_ready,
                'boost_memory': not boost_busy,
                'gpu_on': runtime_ready and phase != 'on',
                'gpu_off': runtime_ready and phase != 'off_low',
                **{key: not (firmware_locked or hw_busy) for key in (
                    'device_balanced', 'device_performance', 'device_quiet',
                    'device_battery_balanced', 'device_battery_saver', 'device_custom')},
                'device_hyperboost': not (firmware_locked or hw_busy) and hb_ok,
                'autostart': not self.autostart_busy, 'restart': not (self.busy or gpu_busy),
                'exit': not (self.busy or gpu_busy),
            })
            self.presence.set_checked({
                'autostart': bool(self.autostart_record.get('enabled')),
                'gpu_on': phase == 'on',
                'gpu_off': phase == 'off_low',
                **{key: cur_mode == value for key, value in (
                    ('device_balanced', 0), ('device_performance', 2), ('device_hyperboost', 7),
                    ('device_quiet', 5), ('device_battery_balanced', 6),
                    ('device_battery_saver', 3), ('device_custom', 4))},
            })

    def runtime_gpu_allowed(self):
        return bool(self.status_valid and (self.snapshot.get('gpu_modes') or {}).get('runtime_allowed'))

    def eco_power_locked(self):
        return self.eco_firmware_locked() or bool(self.gpu_record and self.gpu_record.get('nvidia_state') != 'enabled')

    def eco_firmware_locked(self):
        normal = self.status_valid and (self.snapshot.get('port_settings') or {}).get('disabled_requested') is False
        return (not normal or bool((self.snapshot.get('gpu_modes') or {}).get('pending')) or
                bool(self.snapshot.get('pending_request')) or
                bool(self.snapshot.get('boot_next_is_ours')))

    # ---- Runtime status / refresh --------------------------------------
    def refresh(self):
        if self.busy:
            return
        if self.restore_display():
            self.read_displays()
            if self.active_page == 'daily':
                self._kick_overview_reads()
            elif self.active_page in self.panels:
                panel = self.panels[self.active_page]
                if not getattr(panel, 'busy', False):
                    reader = getattr(panel, 'read', None) or getattr(panel, 'refresh', None)
                    if reader:
                        reader()
            self.start('status', self._status_fn)

    def show_status(self, status):
        self.snapshot = status
        self.status_valid = True
        state = summarize(status)
        self.mode.set(state['mode'])
        self.security.set(state['security'])
        if state['message']:
            self.set_toast(state['message'])
        self._render_gpu_drawer()
        if 'hardware' in self.panels:
            self.panels['hardware'].set_eco_locked(self.eco_power_locked())

    def start(self, action, function):
        if self.busy or not self.restore_display():
            return
        self.busy = True
        if action != 'status':
            self.set_toast('正在处理，请稍候…', auto_clear=False)
        self.controls()

        def work():
            report = {'action': action}
            try:
                report['result'] = function()
            except Exception as exc:
                report['error'] = str(exc)
            if action == 'status' and 'result' in report:
                report['status_after'] = report['result']
            elif action != 'status':
                try:
                    report['status_after'] = self.eco.status()
                except Exception as exc:
                    report['status_error'] = str(exc)
            try:
                directory = ROOT / 'panel_runs'
                directory.mkdir(exist_ok=True)
                path = directory / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '.json')
                path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                report['panel_log'] = str(path)
            except OSError as exc:
                report['log_error'] = str(exc)
            self.pending.put(report)

        threading.Thread(target=work, daemon=True).start()
        self.poll_timer = self.window.after(80, self.poll)

    def poll(self):
        self.poll_timer = None
        try:
            report = self.pending.get_nowait()
        except queue.Empty:
            self.poll_timer = self.window.after(80, self.poll)
            return
        self.busy = False
        self.latest_log = report.get('panel_log', self.latest_log)
        result = report.get('result') or {}
        if 'status_after' in report:
            self.show_status(report['status_after'])
        else:
            self.status_valid = False
            self.mode.set('状态待确认')
            self.security.set('安全启动：未确认')
        if report.get('error'):
            self.set_toast('操作未完成：' + error_summary(report['error']), auto_clear=False)
        elif report['action'] == 'install':
            self.set_toast('启动文件已安装。')
        self.controls()
        if (report['action'] == 'status' and self.status_valid
                and not self._resume_checked_startup):
            self._resume_checked_startup = True
            self.schedule_resume_check(delay_ms=100, reason='startup')

    def open_logs(self):
        try:
            directory = ROOT / 'panel_runs'
            directory.mkdir(exist_ok=True)
            os.startfile(str(directory))
        except OSError as exc:
            messagebox.showerror('无法打开诊断记录', str(exc), parent=self.window)

    def close(self, charge_checked=False):
        if self.busy or 'gpu_switch' in self.domain_busy:
            messagebox.showinfo('正在处理', '请等待硬件操作完成后关闭。', parent=self.window)
            return
        if not self.restore_display():
            return
        token = self.charge_record.get('token') or {}
        if not charge_checked and self.charge_backend is not None and token.get('status') in ('pending', 'active', 'restoring'):
            self.close_after_charge = True
            self.toggle_temp_charge()
            self.window.after(100, self.finish_close_charge)
            return
        self.closing = True
        detach = getattr(self.battery_reader, 'set_consumer', None)
        if detach is not None:
            detach(None)
        stop_auto = getattr(self._pad_backend(), 'stop_auto', None)
        if stop_auto is not None:
            stop_auto()
        self.save_ui_preferences()
        if self.presence is not None:
            self.presence.close()
        for child in self.panels.values():
            if not getattr(child, 'busy', False):
                child.close()
        self.battery_reader.close()
        for timer in (self.battery_timer, self.display_timer, self.poll_timer,
                      self.job_timer, self.expiry_timer, self._toast_timer,
                      self._resume_timer):
            if timer is not None:
                try:
                    self.window.after_cancel(timer)
                except tk.TclError:
                    pass
        self.window.destroy()

    def finish_close_charge(self):
        if 'charge' in self.domain_busy:
            self.window.after(100, self.finish_close_charge)
            return
        self.close_after_charge = False
        self.close(charge_checked=True)


def main(controller=None):
    if '--legacy-tk' not in sys.argv[1:]:
        try:
            import webview_app
            webview_app.main(controller)
            return
        except ImportError:
            pass
    import apple_theme
    apple_theme.enable_dpi_awareness()
    window = tk.Tk()
    auto_started = '--autostart' in sys.argv[1:]
    if auto_started:
        window.withdraw()
    panel = EcoPanel(window, controller, enable_shortcuts=True, enable_extensions=True, enable_presence=True)
    if auto_started:
        window.after_idle(panel.start_in_tray)
    window.mainloop()


if __name__ == '__main__':
    if '--ui-client' in sys.argv[1:]:
        import webview_app
        webview_app.run_ui_client()
    else:
        from app_instance import run
        run(main)

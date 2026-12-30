"""Lightweight HX 370 Windows power console: common options, instant apply.

Ryzen AI 9 HX 370 on Windows: efficiency class 1 = 4x Zen 5 (8 threads),
class 0 = 8x Zen 5c (16 threads); CPPC v2 autonomous control is active, so only
the settings below materially change behaviour. Every change is written to the
selected supply (AC/DC) of the effective layer, activated and read back
immediately. Backups and "restore original" stay in cpu_power/power_effective.
"""
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from panel_layout import flow_widgets, wrap_labels
from responsive_ui import ScrollPage


SCHEDULING_LABELS = {
    2: '优先高性能核（游戏推荐：先用 4 大核，满载溢出小核）',
    5: '自动（日常推荐）',
    4: '优先高效核（续航：先用 8 个 Zen 5c）',
    0: '所有处理器（不区分）',
    1: '仅高性能核（只用 4 大核，多线程游戏勿选）',
    3: '仅高效核（只用 Zen 5c）',
}
SHORT_LABELS = {
    5: '自动（推荐：短任务分流到小核，稳 1% Low）',
    2: '优先高性能核',
    4: '优先高效核',
    0: '所有处理器（不区分）',
    1: '仅高性能核',
    3: '仅高效核',
}
BOOST_LABELS = {
    2: '积极增强（游戏推荐）',
    5: '达到保证性能后积极增强（日常推荐）',
    1: '启用增强',
    4: '偏节能的积极增强',
    3: '偏节能的增强',
    6: '达到保证性能后偏节能的积极增强',
    0: '关闭增强（最凉最省电）',
}
ASPM_LABELS = {0: '关闭（插电/独显游戏推荐）', 1: '中等', 2: '最大节能（仅电池）'}

# key, label, kind, choices, hint
FIELDS = [
    ('boost', '处理器睿频增强', 'enum', BOOST_LABELS, '超过基础频率的加速方式；关闭会明显降低单核性能。'),
    ('epp', '能效偏好 EPP', 'scale', None, '同时作用于大核与小核。0–15 偏性能，45 日常，80+ 省电。'),
    ('scheduling_long', '长线程调度（游戏 / 重负载）', 'enum', SCHEDULING_LABELS,
     '“仅高性能核”会把游戏困在 4 个大核上，多线程游戏容易掉帧。'),
    ('scheduling_short', '短线程调度（后台 / 突发）', 'enum', SHORT_LABELS, ''),
    ('frequency1', '大核 Zen 5 最高频率 MHz', 'number', (0, 5000, 4500, 4000, 3500, 3000),
     '0 = 不限频；限频可降温，但会降低游戏帧率。'),
    ('frequency0', '小核 Zen 5c 最高频率 MHz', 'number', (0, 3300, 3000, 2500, 2000), '0 = 不限频。'),
    ('max', '最高处理器状态 %', 'number', (100, 99, 90, 80, 60), '99% 在部分机型上会关闭睿频。'),
    ('min', '最低处理器状态 %', 'number', (5, 0, 30, 50, 80), '不能高于最高状态；拉高会增加待机发热。'),
    ('parking', '核心不停车比例 %', 'number', (100, 50, 0), '100 = 禁止核心停车（防卡顿）；0 = 允许停车省电。'),
    ('pcie_aspm', 'PCIe 链路节能', 'enum', ASPM_LABELS, '影响独显/NVMe 链路唤醒延迟。'),
]
PRESET_BUTTONS = [('游戏 / 性能', 'performance'), ('日常均衡', 'daily'),
                  ('离电续航', 'battery'), ('轻载省电', 'light')]
SCOPE_TEXT = {'ac': '插电', 'dc': '电池'}


def _input_lag_warning(scope, values):
    if scope != 'dc':
        return ''
    frequencies = [values.get('frequency0'), values.get('frequency1')]
    if any(isinstance(value, int) and 0 < value < 2500 for value in frequencies):
        return ' 电池频率上限过低，可能造成触控板/输入延迟；优先选日常或恢复。'
    if values.get('boost') == 0 and (values.get('epp') or 0) >= 80:
        return ' 电池高节能/关闭增强可能造成输入延迟；触控板异常时选日常。'
    if values.get('parking') == 0:
        return ' 电池核心停车可能造成输入延迟；触控板异常时选日常。'
    return ''


def _parse_number(text):
    text = str(text).strip()
    digits = ''
    for char in text:
        if char.isdigit():
            digits += char
        elif digits:
            break
    if not digits:
        raise ValueError('请输入整数。')
    return int(digits)


class CpuPanel:
    def __init__(self, parent, backend, embedded=False, on_busy=None, on_affinity=None,
                 quick_backend=None):
        if quick_backend is None:
            import quick_power
            quick_backend = quick_power
        self.backend, self.quick = backend, quick_backend
        self.embedded, self.on_busy = embedded, on_busy
        self.window = ttk.Frame(parent) if embedded else tk.Toplevel(parent)
        if not embedded:
            self.window.title('Windows 处理器设置')
            self.window.geometry('680x640')
            self.window.minsize(480, 440)
            self.window.transient(parent)
            self.window.grab_set()
            self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.busy = self.blocked = False
        self.record, self.timer = None, None
        self.pending = queue.Queue()
        self.queued = {}            # (scope, key) -> value typed while busy
        self.fields, self.inputs, self.hints = {}, {}, {}
        self.curve_panel = None
        if embedded:
            frame = ttk.Frame(self.window, padding=12)
        else:
            self.scroll_page = ScrollPage(self.window, padding=0)
            self.scroll_page.pack(fill='both', expand=True)
            frame = ttk.Frame(self.scroll_page.content, padding=14)
        frame.pack(fill='both', expand=True)

        source = ttk.Frame(frame)
        source.pack(fill='x', pady=(0, 6))
        ttk.Label(source, text='调整的供电').pack(side='left')
        live = None
        try:
            live = quick_backend.current_scope()
        except Exception:
            live = None
        self.live_scope = live
        self.scope = tk.StringVar(value=SCOPE_TEXT.get(live, '插电'))
        self.scope_box = ttk.Combobox(source, textvariable=self.scope, values=['插电', '电池'],
                                      state='readonly', width=8)
        self.scope_box.pack(side='left', padx=(8, 0))
        self.scope_box.bind('<<ComboboxSelected>>', lambda _: self.render())
        self.topology_text = tk.StringVar(value='')
        ttk.Label(frame, textvariable=self.topology_text, style='Muted.TLabel').pack(anchor='w', pady=(0, 6))

        mode_card = ttk.LabelFrame(frame, text='Windows 电源模式（当前供电，立即生效）', padding=10)
        mode_card.pack(fill='x', pady=(0, 8))
        mode_row = ttk.Frame(mode_card)
        mode_row.pack(fill='x')
        self.mode_buttons = {}
        for item in getattr(quick_backend, 'POWER_MODES', ()):
            self.mode_buttons[item['guid']] = ttk.Button(
                mode_row, text=item['label'], command=lambda guid=item['guid']: self.power_mode(guid))
        flow_widgets(mode_row, list(self.mode_buttons.values()), minimum=100, max_columns=3)
        self.mode_text = tk.StringVar(value='')
        ttk.Label(mode_card, textvariable=self.mode_text, style='Muted.TLabel').pack(anchor='w', pady=(6, 0))

        preset_card = ttk.LabelFrame(frame, text='HX 370 快捷方案（应用到所选供电）', padding=10)
        preset_card.pack(fill='x', pady=(0, 8))
        preset_row = ttk.Frame(preset_card)
        preset_row.pack(fill='x')
        self.preset_buttons = [ttk.Button(preset_row, text=label, command=lambda key=name: self.preset(key))
                               for label, name in PRESET_BUTTONS]
        flow_widgets(preset_row, self.preset_buttons, minimum=100, max_columns=4)
        ttk.Label(preset_card, style='Muted.TLabel', text=(
            '游戏：最佳性能 + 积极增强 + EPP 10 + 大核优先可溢出 + 短任务自动 + 不停车 + 关 PCIe 节能。'
            '方案对应的 Windows 电源模式只在所选供电=当前供电时切换。')).pack(fill='x', pady=(6, 0))

        actions = ttk.Frame(frame)
        actions.pack(side='bottom', fill='x', pady=(8, 0))
        self.apply_button = ttk.Button(actions, text='应用输入', command=self.apply)
        self.restore_button = ttk.Button(actions, text='恢复原值', command=self.restore)
        self.refresh_button = ttk.Button(actions, text='重新读取', command=self.read)
        self.close_button = ttk.Button(actions, text='关闭', command=self.close)
        buttons = (self.apply_button, self.restore_button, self.refresh_button) + (
            () if embedded else (self.close_button,))
        flow_widgets(actions, buttons, max_columns=4)
        self.note = tk.StringVar(value='正在读取…')
        ttk.Label(frame, textvariable=self.note, wraplength=610, justify='left').pack(
            side='bottom', fill='x', pady=(7, 0))

        common = ttk.LabelFrame(frame, text='常用核心策略（选择 / 松手 / 回车即生效）', padding=10)
        common.pack(fill='both', expand=True)
        common.columnconfigure(1, weight=1)
        for row, (key, label, kind, choices, hint) in enumerate(FIELDS):
            ttk.Label(common, text=label).grid(row=row * 2, column=0, sticky='w', padx=(0, 10), pady=(4, 0))
            variable = tk.StringVar()
            cell = ttk.Frame(common)
            cell.grid(row=row * 2, column=1, sticky='ew', pady=(4, 0))
            if kind == 'enum':
                widget = ttk.Combobox(cell, textvariable=variable, state='readonly',
                                      values=list(choices.values()), width=40)
                widget.pack(fill='x')
                widget.bind('<<ComboboxSelected>>', lambda _, k=key: self.commit(k))
            elif kind == 'scale':
                self.epp_value = tk.DoubleVar(value=0)
                spin = ttk.Spinbox(cell, textvariable=variable, from_=0, to=100, increment=5, width=5,
                                   command=lambda k=key: self.commit(k))
                spin.pack(side='right', padx=(8, 0))
                scale = ttk.Scale(cell, from_=0, to=100, variable=self.epp_value,
                                  command=lambda value: variable.set(str(int(round(float(value) / 5) * 5))))
                scale.pack(side='left', fill='x', expand=True)
                scale.bind('<ButtonRelease-1>', lambda _, k=key: self.commit(k))
                for name in ('Left', 'Right', 'Home', 'End'):
                    scale.bind('<KeyRelease-' + name + '>', lambda _, k=key: self.commit(k))
                spin.bind('<Return>', lambda _, k=key: self.commit(k))
                spin.bind('<FocusOut>', lambda _, k=key: self.commit(k, quiet=True))
                widget = (scale, spin)
            else:
                widget = ttk.Combobox(cell, textvariable=variable, width=12,
                                      values=[str(value) for value in choices])
                widget.pack(side='left')
                widget.bind('<<ComboboxSelected>>', lambda _, k=key: self.commit(k))
                widget.bind('<Return>', lambda _, k=key: self.commit(k))
                widget.bind('<FocusOut>', lambda _, k=key: self.commit(k, quiet=True))
            self.fields[key], self.inputs[key] = variable, widget
            hint_var = tk.StringVar(value=hint)
            self.hints[key] = (hint, hint_var)
            ttk.Label(common, textvariable=hint_var, style='Muted.TLabel').grid(
                row=row * 2 + 1, column=1, sticky='w')
        self.rewrap = wrap_labels(frame)
        # Lazy collapsible CPU Curve Optimizer (CO) drawer — keeps the standalone
        # hidden Curve tab out of the main navigation.
        from responsive_ui import Disclosure
        self.curve_drawer = Disclosure(frame, 'CPU 电压曲线（Curve Optimizer · 高级）',
                                       on_open=self._mount_curve)
        self.curve_drawer.pack(fill='x', pady=(8, 0))
        self.controls()
        self.read()

    def _mount_curve(self, body):
        import curve_panel
        self.curve_panel = curve_panel.CurvePanel(body, on_busy=self._curve_busy_changed)
        self.curve_panel.window.pack(fill='x')

    def _curve_busy_changed(self, value):
        self.busy = bool(value)
        self.controls()
        if self.on_busy:
            self.on_busy(self.busy)

    # ---- helpers -------------------------------------------------------
    def current_scope(self):
        return 'ac' if self.scope.get() == '插电' else 'dc'

    def _values(self, scope=None):
        return ((self.record or {}).get('values') or {}).get(scope or self.current_scope(), {})

    def _supported(self, key, scope=None):
        return bool(((self.record or {}).get('capabilities') or {}).get(scope or self.current_scope(), {}).get(key))

    def _widget_value(self, key):
        kind = next(item[2] for item in FIELDS if item[0] == key)
        text = self.fields[key].get()
        if kind == 'enum':
            choices = next(item[3] for item in FIELDS if item[0] == key)
            return next((value for value, label in choices.items() if label == text), None)
        return _parse_number(text)

    def _display(self, key, value):
        kind, choices = next((item[2], item[3]) for item in FIELDS if item[0] == key)
        if value is None:
            return '不支持'
        if kind == 'enum':
            return choices.get(value, f'当前值 {value}')
        if key.startswith('frequency') and value == 0:
            return '0（不限频）'
        return str(value)

    # ---- state ---------------------------------------------------------
    def controls(self):
        locked = self.busy or self.blocked
        ready = self.record is not None and not locked
        self.scope_box.configure(state='disabled' if locked else 'readonly')
        active = (self.record or {}).get('overlay_guid', 'unknown')
        for guid, button in self.mode_buttons.items():
            button.configure(state='normal' if ready else 'disabled',
                             style='Accent.TButton' if guid == active else 'TButton')
        for button in self.preset_buttons:
            button.configure(state='normal' if ready else 'disabled')
        for key, widget in self.inputs.items():
            enabled = ready and self._supported(key)
            for item in (widget if isinstance(widget, tuple) else (widget,)):
                if isinstance(item, ttk.Combobox) and next(f[2] for f in FIELDS if f[0] == key) == 'enum':
                    item.configure(state='readonly' if enabled else 'disabled')
                else:
                    item.configure(state='normal' if enabled else 'disabled')
        self.apply_button.configure(state='normal' if ready else 'disabled')
        available = (self.record or {}).get('restore_available', {}).get(self.current_scope(), False)
        self.restore_button.configure(state='normal' if available and ready else 'disabled')
        self.refresh_button.configure(state='disabled' if locked else 'normal')
        self.close_button.configure(state='disabled' if self.busy else 'normal')

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()
        if self.curve_panel is not None:
            self.curve_panel.set_blocked(value)

    def render(self):
        scope = self.current_scope()
        values = self._values(scope)
        for key, variable in self.fields.items():
            if (scope, key) in self.queued:
                continue
            variable.set(self._display(key, values.get(key)))
            if key == 'epp' and isinstance(values.get('epp'), int):
                self.epp_value.set(values['epp'])
            hint, hint_var = self.hints[key]
            extra = ''
            pair = {'epp': 'epp1', 'max': 'max1', 'min': 'min1', 'parking': 'parking1'}.get(key)
            if pair and values.get(pair) is not None and values.get(pair) != values.get(key):
                extra = f'（大核当前 {values[pair]}，修改后两类核心同步）'
            hint_var.set(hint + extra)
        record = self.record or {}
        mode = record.get('mode_label', '未知')
        live = SCOPE_TEXT.get(self.live_scope, '未知')
        self.mode_text.set(f'当前：{mode} · 当前供电：{live}。最佳性能会同时通知 NVIDIA Dynamic Boost。')
        self.controls()

    # ---- actions -------------------------------------------------------
    def read(self, preserve_edits=False):
        if self.busy or self.blocked:
            return
        self.run('read', self.backend.snapshot)

    def commit(self, key, quiet=False):
        """Instant apply of a single setting on the selected supply."""
        if self.blocked or self.record is None or not self._supported(key):
            return
        scope = self.current_scope()
        try:
            value = self._widget_value(key)
        except ValueError as exc:
            if not quiet:
                self.note.set(f'{next(f[1] for f in FIELDS if f[0] == key)}：{exc}')
            return
        if value is None:
            return
        if key == 'epp':
            value = max(0, min(100, value))
        if value == self._values(scope).get(key):
            self.queued.pop((scope, key), None)
            return
        self.queued[(scope, key)] = value
        if not self.busy:
            self.flush()

    def flush(self):
        if self.busy or self.blocked or not self.queued or self.record is None:
            return
        scope = next(iter(self.queued))[0]
        values = {key: value for (side, key), value in self.queued.items() if side == scope}
        for key in values:
            self.queued.pop((scope, key), None)
        values = {key: value for key, value in values.items()
                  if value != self._values(scope).get(key)}
        if not values:
            return
        plan = self.record['plan_guid']
        extra = {'overlay_guid': self.record['overlay_guid']} if 'overlay_guid' in self.record else {}
        labels = '、'.join(next(f[1] for f in FIELDS if f[0] == key) for key in values)
        self.run('apply', lambda: self.backend.apply(scope, values, plan_guid=plan, **extra),
                 scope=scope, label=f'{SCOPE_TEXT[scope]} · {labels} 已写入并生效（已读回）。')

    def apply(self):
        """Commit any typed-but-not-entered values."""
        if self.busy or self.blocked or self.record is None:
            return
        for key in self.fields:
            self.commit(key, quiet=True)
        if not self.busy:
            self.note.set('没有需要应用的改动。')

    def power_mode(self, guid):
        if self.busy or self.blocked:
            return
        self.run('mode', lambda: self.quick.set_power_mode(guid))

    def preset(self, name):
        if self.busy or self.blocked:
            return
        scope = self.current_scope()
        self.run('preset', lambda: self.quick.apply_preset(name, scope=scope), scope=scope)

    def restore(self):
        if self.busy or self.blocked or self.record is None:
            return
        scope, plan = self.current_scope(), self.record['plan_guid']
        self.run('restore', lambda: self.backend.restore(scope, plan_guid=plan), scope=scope)

    # ---- worker --------------------------------------------------------
    def run(self, action, function, scope=None, label=None):
        if self.busy or self.blocked:
            return
        scope = scope or self.current_scope()
        self.busy = True
        if self.on_busy:
            self.on_busy(True)
        self.note.set('正在读取…' if action == 'read' else '正在写入并读回…')
        self.controls()

        def work():
            result, record, error, refresh_error = {}, None, None, None
            try:
                result = function()
            except Exception as exc:
                error = str(exc) or '操作未完成'
            if action == 'read':
                record = result if error is None else None
            else:
                try:
                    record = self.backend.snapshot()
                except Exception as exc:
                    refresh_error = str(exc)
            live = None
            try:
                live = self.quick.current_scope()
            except Exception:
                pass
            self.pending.put((action, scope, label, result, record, error, refresh_error, live))

        threading.Thread(target=work, daemon=True).start()
        self.timer = self.window.after(80, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, scope, label, result, record, error, refresh_error, live = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self.poll)
            return
        self.busy = False
        if live:
            self.live_scope = live
        if record is not None:
            if self.record is not None and (record.get('plan_guid') != self.record.get('plan_guid')):
                self.queued.clear()
            self.record = record
            self.topology_text.set('；'.join(
                ('Zen 5 大核' if item['efficiency_class'] else 'Zen 5c 小核') +
                f"（第 {item['efficiency_class']} 类）{item['physical_cores']} 核 / {item['logical_processors']} 线程"
                for item in record.get('core_classes', [])))
        if error:
            # A failed write must not leave the user's attempted value on screen.
            self.queued = {item: value for item, value in self.queued.items() if item[0] != scope}
        self.render()
        result = result if isinstance(result, dict) else {}
        if error:
            self.note.set('未完成：' + error.splitlines()[0][:200] +
                          ('；状态刷新失败，请重新读取。' if refresh_error else ''))
        elif refresh_error:
            self.note.set('已写入，但状态刷新失败，请重新读取：' + refresh_error[:140])
        elif action == 'read':
            self.note.set('已读取当前生效配置。修改任意选项会立即写入所选供电并激活。'
                          + _input_lag_warning(self.current_scope(), self._values()))
        elif action == 'apply':
            self.note.set(label or '已写入并生效。')
        elif action in ('mode', 'preset'):
            self.note.set(result.get('summary') or '已应用。')
        elif action == 'restore':
            self.note.set('已恢复可确认的首次原值；被其他程序修改过的项目保留现值。'
                          if result.get('conflicts') else '已恢复首次原值。')
        self.controls()
        if self.on_busy:
            self.on_busy(False)
        if not error and self.queued:
            self.flush()

    def close(self):
        if self.busy:
            messagebox.showinfo('正在处理', '请等待操作完成后关闭。', parent=self.window)
            return
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        if self.curve_panel is not None:
            self.curve_panel.close()
        if not self.embedded:
            self.window.grab_release()
        self.window.destroy()


def show(parent, backend=None):
    if backend is None:
        import cpu_power
        backend = cpu_power
    return CpuPanel(parent, backend)


def embed(parent, on_busy=None, backend=None, on_affinity=None):
    if backend is None:
        import cpu_power
        backend = cpu_power
    return CpuPanel(parent, backend, embedded=True, on_busy=on_busy, on_affinity=on_affinity)

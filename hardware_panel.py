"""Flat, on-demand cooling & lighting console for Blade 16 + HyperBoost pad.

Embedded mode removes nested tabs:
  • Card 1: 机身风扇 (Blade 16 auto/manual dual sliders, live RPM, quiet, takeover)
  • Card 2: HyperBoost 散热底座 (PadPanel fan + interactive temperature curve)
  • Drawer 1: 自定义 CPU/GPU 档位 (auto-opens when Custom mode=4 is active)
  • Drawer 2: 灯效 (merges keyboard brightness/effect + cooling-pad lighting)
Performance mode & charge limit stay on Overview in embedded mode (kept here
when standalone via show()).
"""
import queue
import threading
import tkinter as tk
from tkinter import colorchooser, ttk

from panel_layout import bind_width
from responsive_ui import Disclosure, ScrollPage


PERFORMANCE = {'平衡': 0, '性能': 2, '静音': 5, '电池平衡': 6,
               '电池省电': 3, '自定义（Custom）': 4, 'HyperBoost': 7}
CURRENT_PERFORMANCE = {7: 'HyperBoost（当前）'}
LEVELS = {'低': 0, '中': 1, '高': 2}
FAN_MODES = {'自动': 0, '固定转速': 1}
CHARGE_LIMITS = (50, 55, 60, 65, 70, 75, 80, 100)
FEATURE_NAMES = {'performance': '性能模式', 'levels': 'CPU / GPU 档位',
                 'fans': '风扇', 'charge_limit': '充电上限',
                 'keyboard_brightness': '键盘亮度', 'keyboard_effect': '键盘灯效',
                 'logo_lighting': '后盖 Logo 灯光', 'logo_brightness': '后盖 Logo 亮度'}
ECO_SAFE_FEATURES = tuple(FEATURE_NAMES)
LIGHT_MODES = {'关闭': 'off', '静态': 'static', '呼吸': 'breathing', '光谱': 'spectrum', '波浪': 'wave'}
LIGHT_DIRECTIONS = {'向左': 1, '向右': 2}
ECO_NOTE = 'Eco / 独显停用期间仍可调节风扇与灯效；GPU 档位在恢复独显后使用。'


def short_error(error):
    return (str(error).strip().splitlines() or ['读取未完成'])[0][:180]


def label_for(options, value):
    return next((label for label, number in options.items() if number == value), '未知')


def performance_label(value, supported=()):
    return (label_for(PERFORMANCE, value) if value in supported else
            CURRENT_PERFORMANCE.get(value, label_for(PERFORMANCE, value)))


class HardwarePanel:
    def __init__(self, parent, backend, eco_locked=False, embedded=False, on_busy=None):
        self.backend = backend
        self.embedded, self.on_busy = embedded, on_busy
        self.eco_locked = bool(eco_locked)
        self.window = ttk.Frame(parent) if embedded else tk.Toplevel(parent)
        if not embedded:
            self.window.title('散热与灯效')
            self.window.geometry('580x640')
            self.window.minsize(460, 420)
            self.window.transient(parent)
            self.window.grab_set()
            self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.busy, self.timer, self.record = False, None, None
        self.blocked = False
        self.pending = queue.Queue()
        self.inputs, self.apply_buttons, self.status = {}, {}, {}
        self.fields, self.groups, self.status_labels = {}, {}, {}
        self.status_text = {}
        self.concurrent_changes = set()
        self.rendered_values = {}
        self.preserve_read_drafts = False
        self.sliders, self.slider_vars = {}, {}
        self._rendering = self._syncing = False
        self.live_timer = None
        self.live_pending = {}
        self._live_action = None
        self.wrap_labels = []
        self.pad_panel = None
        self._pad_loaded = False

        frame_parent = self.window
        if not embedded:
            self.scroll_page = ScrollPage(self.window, padding=0)
            self.scroll_page.pack(fill='both', expand=True)
            frame_parent = self.scroll_page.content
        frame = ttk.Frame(frame_parent, padding=6 if embedded else 12)
        self.layout_frame = frame
        frame.pack(fill='both', expand=True)

        self.device = tk.StringVar(value='正在连接内置雷蛇设备…')
        self.eco_note = tk.StringVar(value=ECO_NOTE if self.eco_locked else '')
        self.eco_label = self.wrapped_label(frame, textvariable=self.eco_note, style='Muted.TLabel')
        if self.eco_locked:
            self.eco_label.pack(fill='x', pady=(0, 4))

        # Hidden-compatible vars for embedded mode (standalone renders controls).
        self.hyperboost_link = tk.BooleanVar(value=True)
        self.fields['performance'] = tk.StringVar(value='')
        self.fields['charge_limit'] = tk.StringVar(value='')
        self.perf_combo = None
        self.charge_combo = None

        # Standalone mode shows performance & charge controls on top.
        if not embedded:
            self._build_performance_card(frame)
            self._build_charge_card(frame)

        # ---- Card 1: Laptop Fans (Blade 16) ----
        self._build_fans_card(frame)

        # ---- Card 2: HyperBoost Cooling Pad (flat, no nested tab) ----
        self.pad_card = ttk.LabelFrame(frame, text='HyperBoost 散热底座', padding=(8, 6))
        self.pad_card.pack(fill='x', pady=(8, 0))

        # ---- Drawer 1: Custom CPU/GPU levels ----
        self.levels_drawer = Disclosure(frame, '自定义 CPU / GPU 档位（Custom 模式专用）')
        self.levels_drawer.pack(fill='x', pady=(6, 0))
        self._build_levels_controls(self.levels_drawer.body)

        # ---- Drawer 2: Merged Lighting (Keyboard + Cooling Pad) ----
        self.lighting_drawer = Disclosure(frame, '灯效（键盘灯效 + 散热底座灯光）')
        self.lighting_drawer.pack(fill='x', pady=(4, 0))
        self._build_keyboard_controls(self.lighting_drawer.body)

        # Mount PadPanel with lighting tucked directly into lighting_drawer!
        from cooling_pad_panel import PadPanel
        self.pad_panel = PadPanel(self.pad_card, on_busy=self.pad_busy_changed,
                                  lighting_parent=self.lighting_drawer.body)
        self.pad_panel.window.pack(fill='x')

        # Footer
        self.note = tk.StringVar(value='选择即应用；滑条松手生效。')
        self.note_label = self.wrapped_label(frame, textvariable=self.note, style='Muted.TLabel')
        footer = ttk.Frame(frame)
        self.footer = footer
        footer.pack(fill='x', pady=(8, 0))
        self.note_label.pack(fill='x', pady=(6, 0), before=footer)
        self.apply_all_button = ttk.Button(footer, text='应用修改', command=self.apply_all)
        self.restore_button = ttk.Button(footer, text='恢复原设置', command=self.restore)
        self.refresh_button = ttk.Button(footer, text='重新读取', command=lambda: self.read(preserve_edits=True))
        self.refresh_button.pack(side='left', padx=(0, 6))
        self.restore_button.pack(side='left', padx=(0, 6))
        self.actions_button = ttk.Menubutton(footer, text='底座选项')
        self.actions_button.pack(side='right')
        self.actions_menu = tk.Menu(self.actions_button, tearoff=False)
        self.actions_menu.add_command(label='重新读取底座', command=lambda: self.pad_panel.read())
        self.actions_menu.add_command(label='恢复底座原设置', command=lambda: self.pad_panel.run('restore'))
        self.actions_button.configure(menu=self.actions_menu)
        self.close_button = ttk.Button(footer, text='关闭', command=self.close)
        if not embedded:
            self.close_button.pack(side='right', padx=(0, 6))

        for key, variable in self.fields.items():
            variable.trace_add('write', lambda *_, key=key: self.field_changed(key))
        bind_width(self.layout_frame, self.adapt_layout)
        self.adapt_layout()
        self.read()

    # ---- builders ------------------------------------------------------
    def _group(self, parent, key, *, packed=True, title=None):
        box = ttk.LabelFrame(parent, text=title or FEATURE_NAMES[key], padding=(10, 7))
        if packed:
            box.pack(fill='x', pady=(0, 6))
        self.groups[key] = box
        row = ttk.Frame(box)
        row.pack(fill='x')
        status = tk.StringVar(value='读取中…')
        status_label = self.wrapped_label(box, textvariable=status, style='Muted.TLabel')
        status_label.pack(fill='x', pady=(4, 0))
        self.status_labels[key] = status_label
        self.status[key] = status
        self.inputs[key] = []
        return row

    def _build_performance_card(self, parent):
        row = self._group(parent, 'performance')
        box = ttk.Combobox(row, textvariable=self.fields['performance'],
                           values=list(PERFORMANCE), state='readonly', width=20)
        box.pack(side='left', padx=(0, 6))
        box.bind('<<ComboboxSelected>>', lambda _: self.apply_performance())
        self.perf_combo = box
        self.inputs['performance'].append(('performance', box, 'readonly'))
        self.apply_button(row, 'performance', self.apply_performance)
        hb_row = ttk.Frame(self.groups['performance'])
        hb_row.pack(fill='x', pady=(4, 0), before=self.status_labels['performance'])
        self.hyperboost_link_check = ttk.Checkbutton(
            hb_row, text='HyperBoost 自动切自动风扇并联动底座高档', variable=self.hyperboost_link)
        self.hyperboost_link_check.pack(side='left')

    def _build_charge_card(self, parent):
        row = self._group(parent, 'charge_limit')
        box = ttk.Combobox(row, textvariable=self.fields['charge_limit'],
                           values=[f'{v}%' for v in CHARGE_LIMITS], state='readonly', width=10)
        box.pack(side='left')
        box.bind('<<ComboboxSelected>>', lambda _: self.apply_charge())
        self.charge_combo = box
        self.inputs['charge_limit'].append(('charge_limit', box, 'readonly'))
        self.apply_button(row, 'charge_limit', self.apply_charge)

    def _build_fans_card(self, parent):
        row = self._group(parent, 'fans', title='机身风扇（Blade 16）')
        mode = self.combo(row, 'fans', 'fan_mode', FAN_MODES, width=10)
        mode.bind('<<ComboboxSelected>>', lambda _: self.fan_mode_changed())
        self.quiet_button = ttk.Button(row, text='静音自动', command=self.apply_quiet, style='Pill.TButton')
        self.quiet_button.pack(side='left', padx=(6, 0))
        self.fan_managed = tk.BooleanVar(value=False)
        self.fan_owner_check = ttk.Checkbutton(row, text='接管原厂控制', variable=self.fan_managed,
                                               command=self.toggle_fan_owner)
        self.fan_owner_check.pack(side='right')
        self.apply_button(row, 'fans', self.apply_fans)
        sliders = ttk.Frame(self.groups['fans'])
        sliders.pack(fill='x', pady=(6, 0), before=self.status_labels['fans'])
        for idx, (key, label) in enumerate((('cpu_rpm', '风扇 1 (CPU)'), ('gpu_rpm', '风扇 2 (GPU)'))):
            slot = ttk.Frame(sliders)
            slot.pack(side='left', fill='x', expand=True, padx=(0, 8) if idx == 0 else 0)
            self.slider(slot, 'fans', key, label, 0, 5100, 100, 'RPM')
        self.fan_range_note = tk.StringVar(value='请求 0–5100 RPM，步进 100；以实时转速读数为准。')
        self.wrapped_label(self.groups['fans'], textvariable=self.fan_range_note, style='Muted.TLabel').pack(
            fill='x', pady=(2, 0))

    def _build_levels_controls(self, parent):
        row = self._group(parent, 'levels', packed=True, title='CPU / GPU 原厂档位')
        ttk.Label(row, text='CPU').pack(side='left')
        self.combo(row, 'levels', 'cpu', LEVELS, width=7).bind('<<ComboboxSelected>>', lambda _: self.apply_levels())
        ttk.Label(row, text='GPU').pack(side='left', padx=(12, 0))
        self.combo(row, 'levels', 'gpu', LEVELS, width=7).bind('<<ComboboxSelected>>', lambda _: self.apply_levels())
        self.apply_button(row, 'levels', self.apply_levels)

    def _build_keyboard_controls(self, parent):
        row = self._group(parent, 'keyboard_brightness', packed=True, title='键盘背光亮度')
        self.slider(row, 'keyboard_brightness', 'keyboard_brightness', '亮度', 0, 100, 1, '%')
        self.apply_button(row, 'keyboard_brightness', self.apply_keyboard)

        row = self._group(parent, 'keyboard_effect', packed=True, title='键盘灯效')
        effects = self.combo(row, 'keyboard_effect', 'keyboard_effect', LIGHT_MODES, width=9)
        effects.bind('<<ComboboxSelected>>', lambda _: self.apply_one('keyboard_effect'))
        self.fields['color'] = tk.StringVar(value='#00aaff')
        self.fields['color2'] = tk.StringVar(value='#ff5500')
        self.effect_row = ttk.Frame(self.groups['keyboard_effect'])
        self.effect_row.pack(fill='x', pady=(4, 0), before=self.status_labels['keyboard_effect'])
        for key, label in (('color', '主色'), ('color2', '副色')):
            button = ttk.Button(self.effect_row, text=label, width=6, command=lambda k=key: self.choose_color(k))
            button.pack(side='left', padx=(0, 6))
            self.inputs['keyboard_effect'].append((key, button, 'normal'))
        self.combo(self.effect_row, 'keyboard_effect', 'direction', LIGHT_DIRECTIONS, width=7).bind(
            '<<ComboboxSelected>>', lambda _: self.apply_one('keyboard_effect'))
        self.apply_button(row, 'keyboard_effect', lambda: self.apply_one('keyboard_effect'))

    def wrapped_label(self, parent, **kwargs):
        label = ttk.Label(parent, wraplength=480, justify='left', **kwargs)
        self.wrap_labels.append(label)
        return label

    def adapt_layout(self, event=None):
        width = event.width if event is not None else self.layout_frame.winfo_width()
        if width <= 1:
            return
        target = max(180, width - 36)
        for label in self.wrap_labels:
            if label.winfo_exists():
                cur = int(label.cget('wraplength') or 0)
                if abs(cur - target) >= 8:
                    label.configure(wraplength=target)

    def combo(self, parent, group, key, options, width):
        variable = tk.StringVar()
        box = ttk.Combobox(parent, textvariable=variable, values=list(options),
                           state='readonly', width=width)
        box.pack(side='left', padx=(4, 0))
        self.fields[key] = variable
        self.inputs[group].append((key, box, 'readonly'))
        return box

    def slider(self, parent, group, key, label, low, high, step, unit):
        holder = ttk.Frame(parent)
        holder.pack(fill='x', expand=True)
        line = ttk.Frame(holder)
        line.pack(fill='x')
        ttk.Label(line, text=label, style='Muted.TLabel').pack(side='left')
        variable = tk.StringVar(value=str(low))
        ttk.Label(line, textvariable=variable, width=5, anchor='e').pack(side='right')
        ttk.Label(line, text=unit, style='Muted.TLabel').pack(side='right', padx=(2, 0))
        number = tk.DoubleVar(value=low)
        scale = ttk.Scale(holder, from_=low, to=high, variable=number,
                          command=lambda value: self.slider_changed(group, key, value, low, high, step))
        scale.pack(fill='x', expand=True)
        scale.bind('<ButtonRelease-1>', lambda _: self.queue_live(group, immediate=True))
        for name in ('Left', 'Right', 'Home', 'End', 'Prior', 'Next'):
            scale.bind('<KeyPress-' + name + '>', lambda _, name=name:
                       self.slider_key(group, key, name, low, high, step))
            scale.bind('<KeyRelease-' + name + '>', lambda _, g=group: self.queue_live(g, immediate=True))
        self.fields[key] = variable
        self.sliders[key], self.slider_vars[key] = scale, number
        self.inputs[group].append((key, scale, 'normal'))

    def field_changed(self, key):
        if key in self.slider_vars and not self._syncing:
            try:
                value = float(self.fields[key].get())
                self._syncing = True
                self.slider_vars[key].set(value)
            except (ValueError, tk.TclError):
                pass
            finally:
                self._syncing = False
        self.controls()

    def slider_changed(self, group, key, value, low, high, step):
        if self._rendering or self._syncing:
            return
        value = min(high, max(low, float(value)))
        value = low + int((value - low) / step + 0.5) * step
        self.fields[key].set(str(value))
        if group == 'fans':
            self.queue_live(group)

    def slider_key(self, group, key, name, low, high, step):
        try:
            current = float(self.fields[key].get())
        except ValueError:
            current = low
        value = (low if name == 'Home' else high if name == 'End' else
                 current + step * (10 if name == 'Prior' else -10 if name == 'Next' else
                                   1 if name == 'Right' else -1))
        self.slider_changed(group, key, value, low, high, step)
        return 'break'

    def fan_mode_changed(self):
        self.controls()
        self.queue_live('fans', immediate=True)

    def queue_live(self, group, immediate=False):
        if self._rendering or self.blocked or not self.feature(group).get('available'):
            return
        try:
            values = self.requested(group)
        except ValueError as exc:
            self.note.set(str(exc))
            return
        if values is None:
            return
        self.live_pending[group] = values
        if self.busy:
            return
        if immediate and self.live_timer is not None:
            self.window.after_cancel(self.live_timer)
            self.live_timer = None
        if immediate:
            self.flush_live()
        elif self.live_timer is None:
            self.live_timer = self.window.after(70, self.flush_live)

    def flush_live(self):
        self.live_timer = None
        if self.busy or self.blocked or not self.live_pending:
            return
        group = next(iter(self.live_pending))
        values = self.live_pending.pop(group)
        if not self.feature(group).get('available'):
            return
        if (all(self.feature(group).get(key) == value for key, value in values.items())
                and not (group == 'performance' and self.feature(group).get('needs_reconcile'))):
            if self.live_pending:
                self.live_timer = self.window.after(0, self.flush_live)
            return
        self._live_action = group
        self.run(group, lambda: self.write_feature(group, values))

    def choose_color(self, key):
        if self.busy or self.blocked:
            return
        selected = colorchooser.askcolor(initialcolor=self.fields[key].get(), parent=self.window)
        if selected and selected[1]:
            self.fields[key].set(selected[1].lower())
            self.apply_one('keyboard_effect')

    def effect_options(self):
        supported = self.feature('keyboard_effect').get('supported_modes', ())
        return {label: mode for label, mode in LIGHT_MODES.items() if mode in supported}

    def apply_button(self, parent, key, command):
        button = ttk.Button(parent, text='应用', command=command, width=6)
        self.apply_buttons[key] = button

    def feature(self, key):
        return (self.record or {}).get('features', {}).get(key, {})

    def mode_options(self):
        supported = self.feature('performance').get('supported_modes', (0, 2, 3, 4, 5, 6))
        return {label: value for label, value in PERFORMANCE.items() if value in supported}

    def controls(self):
        locked = self.busy or self.blocked
        if self.pad_panel is not None:
            self.pad_panel.set_blocked(self.blocked or (self.busy and not self.pad_panel.busy))
        selected = PERFORMANCE.get(self.fields['performance'].get())
        custom = (bool(self.feature('performance').get('available')) and
                  (selected if selected is not None else self.feature('performance').get('mode')) == 4)
        changed = self.drafts()
        self.concurrent_changes.intersection_update(changed)
        actionable = 0
        for group, widgets in self.inputs.items():
            enabled = bool(self.feature(group).get('available')) and not locked
            if group == 'levels':
                enabled = enabled and custom
            for key, widget, state in widgets:
                usable = enabled
                if key in ('cpu_rpm', 'gpu_rpm'):
                    usable = bool(self.feature(group).get('available')) and not self.blocked and (
                        not self.busy or self._live_action == group) and self.fields['fan_mode'].get() == '固定转速'
                if key in ('color', 'color2', 'direction'):
                    effect = self.effect_options().get(self.fields['keyboard_effect'].get())
                    relevant = (effect in ('static', 'breathing') if key == 'color' else
                                effect == 'breathing' if key == 'color2' else effect == 'wave')
                    usable = usable and relevant
                    if relevant:
                        widget.pack(side='left', padx=(0, 6))
                    else:
                        widget.pack_forget()
                widget.configure(state=state if usable else 'disabled')
            if group in self.apply_buttons:
                self.apply_buttons[group].configure(state='normal' if enabled else 'disabled')
            actionable += int(enabled and group in changed)
            text = self.status_text.get(group, '读取中…')
            if self.feature(group).get('available'):
                if group == 'levels' and not custom:
                    text = '切换到“自定义”模式后可调节。'
                if group in changed:
                    text += ' · 有未应用改动'
            if group in self.status:
                self.status[group].set(text)
        restore = bool((self.record or {}).get('can_restore'))
        quiet_supported = 5 in self.feature('performance').get('supported_modes', (0, 2, 3, 4, 5, 6))
        quiet_enabled = (not locked and quiet_supported and
                         bool(self.feature('performance').get('available')) and
                         bool(self.feature('fans').get('available')))
        self.quiet_button.configure(state='normal' if quiet_enabled else 'disabled')
        if hasattr(self, 'hyperboost_link_check'):
            self.hyperboost_link_check.configure(state='disabled' if locked else 'normal')
        self.fan_owner_check.configure(state='normal' if not locked and
            callable(getattr(self.backend, 'set_fan_control_owner', None)) else 'disabled')
        self.restore_button.configure(state='normal' if restore and not locked else 'disabled')
        self.apply_all_button.configure(state='normal' if actionable else 'disabled',
                                        text=f'应用 {actionable} 项修改' if actionable else '应用修改')
        if actionable:
            self.apply_all_button.pack(side='left', padx=(0, 6), before=self.refresh_button)
        else:
            self.apply_all_button.pack_forget()
        self.refresh_button.configure(state='disabled' if locked else 'normal')
        self.actions_button.configure(state='disabled' if locked else 'normal')
        self.close_button.configure(state='disabled' if self.busy else 'normal')

    def pad_busy_changed(self, value):
        self.busy = bool(value)
        self.controls()
        if self.on_busy is not None:
            self.on_busy(value)

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()
        if not self.blocked and not self.busy and self.live_pending and self.live_timer is None:
            self.live_timer = self.window.after(0, self.flush_live)

    def set_eco_locked(self, value):
        self.eco_locked = bool(value)
        self.eco_note.set(ECO_NOTE if self.eco_locked else '')
        if self.eco_locked:
            if not self.eco_label.winfo_manager():
                first = next((w for w in self.layout_frame.winfo_children()
                              if w is not self.eco_label and w.winfo_manager() == 'pack'), None)
                if first is not None:
                    self.eco_label.pack(fill='x', pady=(0, 4), before=first)
                else:
                    self.eco_label.pack(fill='x', pady=(0, 4))
        elif self.eco_label.winfo_manager():
            self.eco_label.pack_forget()
        self.controls()

    def render(self):
        self._rendering = True
        try:
            self.render_record()
        finally:
            self._rendering = False

    def render_record(self):
        self.concurrent_changes.clear()
        record = self.record or {}
        self.device.set(record.get('device') or '内置雷蛇设备')
        performance = self.feature('performance')
        options = self.mode_options()
        if self.perf_combo is not None:
            self.perf_combo.configure(values=list(options))
        self.fields['performance'].set(performance_label(performance.get('mode'), options.values()))
        if performance.get('mode') == 4:
            self.levels_drawer.set_open(True)
        levels = self.feature('levels')
        for key in ('cpu', 'gpu'):
            self.fields[key].set(label_for(LEVELS, levels.get(key)))
        fans = self.feature('fans')
        owner = fans.get('control_owner') or {}
        self.fan_managed.set(bool(owner.get('managed')))
        limits = fans.get('firmware_limits') or {}
        self.fan_range_note.set(
            f'手动范围 {limits["min_rpm"]}–{limits["max_rpm"]} RPM（步进 100）；实际转速以传感器为准。'
            if limits else '请求 0–5100 RPM，步进 100；以实时转速为准。')
        self.fields['fan_mode'].set(label_for(FAN_MODES, fans.get('mode')))
        for key in ('cpu_rpm', 'gpu_rpm'):
            value = fans.get(key)
            self.fields[key].set(str(value) if value is not None else '2000')
        for key in ('charge_limit', 'keyboard_brightness'):
            value = self.feature(key).get('percent')
            self.fields[key].set(f'{value}%' if key == 'charge_limit' and value is not None
                                 else str(value) if value is not None else '未知')
        effect = self.feature('keyboard_effect')
        self.inputs['keyboard_effect'][0][1].configure(values=list(self.effect_options()))
        self.fields['keyboard_effect'].set(label_for(self.effect_options(), effect.get('mode'))
            if effect.get('mode') is not None else '原厂灯效')
        for key, fallback in (('color', '#00aaff'), ('color2', '#ff5500')):
            color = effect.get(key)
            self.fields[key].set('#' + ''.join(f'{value:02x}' for value in color)
                if isinstance(color, (tuple, list)) and len(color) == 3 else fallback)
        self.fields['direction'].set(label_for(LIGHT_DIRECTIONS, effect.get('direction', 1)))
        for key, variable in self.status.items():
            item = self.feature(key)
            if not item.get('available'):
                text = '不可用：' + short_error(item.get('error') or '请重新读取')
            elif key == 'performance':
                text = '当前：' + performance_label(item.get('mode'), options.values())
            elif key == 'levels':
                text = ('CPU / GPU 原厂档位' if performance.get('mode') == 4 else '仅“自定义”模式可用')
            elif key == 'fans':
                rpm = [item.get('cpu_current_rpm'), item.get('gpu_current_rpm')]
                text = '实时转速：' + ' / '.join(f'{v} RPM' if v is not None else '未知' for v in rpm)
                if owner.get('running'):
                    text += ' · 原厂后台运行中'
            elif key == 'charge_limit':
                text = f"当前：{item.get('percent')}%"
            elif key == 'keyboard_effect':
                text = ('已应用：' + label_for(self.effect_options(), item.get('mode'))
                        if item.get('active') else '原厂灯效（设备无模式读回）')
            else:
                text = f"当前：{item.get('percent')}%"
            self.status_text[key] = text
            variable.set(text)
        self.rendered_values = {key: variable.get() for key, variable in self.fields.items()}
        self.controls()

    def drafts(self):
        result = {}
        for group, widgets in self.inputs.items():
            values = {key: self.fields[key].get() for key, _, _ in widgets}
            if any(value != self.rendered_values.get(key) for key, value in values.items()):
                result[group] = values
        return result

    def preserve_drafts(self, action, drafts, previous_values, applied=None):
        updated = set(applied) if applied is not None else (
            {'performance', 'levels', 'fans'} if action in ('performance', 'fans') else {action})
        preserved = []
        for group, values in drafts.items():
            changed = any(previous_values.get(key) != self.rendered_values.get(key) for key in values)
            if group == action or (group in updated and (applied is not None or changed)):
                continue
            for key, value in values.items():
                self.fields[key].set(value)
            if changed:
                self.concurrent_changes.add(group)
            preserved.append(group)
        return '其他未应用改动已保留。' if preserved else ''

    def read(self, preserve_edits=False):
        if self.busy or self.blocked:
            return
        self.preserve_read_drafts = preserve_edits
        self.run('read', self.backend.snapshot)

    def apply_performance(self):
        self.apply_one('performance')

    def apply_levels(self):
        self.apply_one('levels')

    def apply_fans(self):
        self.apply_one('fans')

    def toggle_fan_owner(self):
        if self.busy or self.blocked:
            return
        acquire = bool(self.fan_managed.get())
        function = getattr(self.backend, 'set_fan_control_owner', None)
        if callable(function):
            self.preserve_read_drafts = True
            self.run('fan_owner', lambda: function(acquire))

    def apply_quiet(self):
        if self.busy or self.blocked:
            return
        if not (self.feature('performance').get('available') and self.feature('fans').get('available')):
            self.note.set('当前设备不支持静音风扇控制。')
            return
        if (self.feature('performance').get('mode') == 5 and
                self.feature('fans').get('mode') == 0 and
                not self.feature('performance').get('needs_reconcile')):
            self.note.set('已处于静音/自动温控。')
            return
        self.run('quiet', self.write_quiet)

    def apply_charge(self):
        self.apply_one('charge_limit')

    def apply_keyboard(self):
        self.apply_one('keyboard_brightness')

    def requested(self, feature):
        if feature == 'performance':
            value = self.mode_options().get(self.fields['performance'].get())
            return {'mode': value} if value is not None else None
        if feature == 'levels':
            values = {key: LEVELS.get(self.fields[key].get()) for key in ('cpu', 'gpu')}
            return values if None not in values.values() else None
        if feature == 'fans':
            mode = FAN_MODES.get(self.fields['fan_mode'].get())
            if mode is None:
                return None
            if mode == 0:
                return {'mode': 0}
            try:
                cpu, gpu = (int(self.fields[key].get()) for key in ('cpu_rpm', 'gpu_rpm'))
                if any(value < 0 or value > 5100 or value % 100 for value in (cpu, gpu)):
                    raise ValueError()
            except ValueError:
                raise ValueError('风扇转速需为 0–5100 的整数，步进 100 RPM。') from None
            return {'mode': 1, 'cpu_rpm': cpu, 'gpu_rpm': gpu}
        if feature == 'keyboard_effect':
            mode = self.effect_options().get(self.fields['keyboard_effect'].get())
            if mode is None:
                return None
            result = {'mode': mode}
            for key in (('color', 'color2') if mode == 'breathing' else ('color',) if mode == 'static' else ()):
                text = self.fields[key].get()
                if len(text) != 7 or not text.startswith('#'):
                    raise ValueError('请选择有效的灯光颜色。')
                try:
                    result[key] = [int(text[index:index + 2], 16) for index in (1, 3, 5)]
                except ValueError:
                    raise ValueError('请选择有效的灯光颜色。') from None
            if mode == 'wave':
                result['direction'] = LIGHT_DIRECTIONS.get(self.fields['direction'].get(), 1)
            return result
        if feature == 'charge_limit':
            try:
                percent = int(self.fields[feature].get().rstrip('%'))
                if percent not in CHARGE_LIMITS:
                    raise ValueError()
            except ValueError:
                raise ValueError('请选择列表中的充电上限。') from None
        else:
            try:
                percent = int(self.fields[feature].get())
                if not 0 <= percent <= 100:
                    raise ValueError()
            except ValueError:
                raise ValueError('键盘亮度需为 0–100 的整数。') from None
        return {'percent': percent}

    def write_feature(self, feature, values, *, batch_features=()):
        if feature == 'performance':
            link = bool(self.hyperboost_link.get())
            auto_fan = link and 'fans' not in batch_features
            pad_ctrl = getattr(self.pad_panel, 'backend', None)
            try:
                return self.backend.set_performance(
                    values['mode'], auto_fan_on_hyperboost=auto_fan,
                    link_cooling_pad=link, pad_controller=pad_ctrl)
            except TypeError:
                return self.backend.set_performance(values['mode'])
        if feature == 'levels':
            return self.backend.set_levels(values['cpu'], values['gpu'])
        if feature == 'fans':
            return (self.backend.set_fans(0) if values['mode'] == 0 else
                    self.backend.set_fans(1, values['cpu_rpm'], values['gpu_rpm']))
        if feature == 'charge_limit':
            return self.backend.set_charge_limit(values['percent'])
        if feature == 'keyboard_effect':
            return self.backend.set_keyboard_effect(**values)
        return self.backend.set_keyboard_brightness(values['percent'])

    def write_quiet(self):
        quiet = getattr(self.backend, 'set_quiet', None)
        if callable(quiet):
            return quiet()
        self.backend.set_performance(5)
        return self.backend.set_fans(0)

    def apply_one(self, feature):
        if self.busy or self.blocked:
            return
        try:
            values = self.requested(feature)
        except ValueError as exc:
            self.note.set(str(exc))
            return
        if values is None:
            self.note.set('没有改动，无需保存。')
            return
        self.apply_feature(feature, values, lambda: self.write_feature(feature, values))

    def apply_all(self):
        if self.busy or self.blocked or not self.record:
            return
        operations, skipped = [], []
        drafts = self.drafts()
        selected_mode = PERFORMANCE.get(self.fields['performance'].get(), self.feature('performance').get('mode'))
        try:
            for feature in FEATURE_NAMES:
                if feature not in drafts:
                    continue
                if (not self.feature(feature).get('available')
                        or (feature == 'levels' and (selected_mode != 4 or not self.feature('performance').get('available')))):
                    skipped.append(feature)
                    continue
                values = self.requested(feature)
                if values is not None and any(self.feature(feature).get(key) != value for key, value in values.items()):
                    operations.append((feature, values))
        except ValueError as exc:
            self.note.set(str(exc))
            return
        if not operations:
            self.note.set('当前改动暂不可用，未写入。' if skipped else '没有改动，无需保存。')
            return

        def apply():
            result = {'applied': [], 'errors': {}, 'not_attempted': [], 'skipped': skipped}
            batch_keys = {key for key, _ in operations}
            for index, (feature, values) in enumerate(operations):
                try:
                    self.write_feature(feature, values, batch_features=batch_keys)
                except Exception as exc:
                    result['errors'][feature] = short_error(exc)
                    result['not_attempted'] = [key for key, _ in operations[index + 1:]]
                    break
                result['applied'].append(feature)
            return result

        self.run('apply_all', apply)

    def apply_feature(self, feature, values, function):
        if self.busy or self.blocked or not self.feature(feature).get('available'):
            return
        if feature == 'levels' and self.feature('performance').get('mode') != 4:
            return
        if (all(self.feature(feature).get(key) == value for key, value in values.items())
                and not (feature == 'performance' and self.feature('performance').get('needs_reconcile'))):
            self.note.set('没有改动，无需保存。')
            return
        self.run(feature, function)

    def restore(self):
        if self.busy or self.blocked or not (self.record or {}).get('can_restore'):
            return
        self.run('restore', self.backend.restore)

    def run(self, action, function):
        if self.busy or self.blocked:
            return
        self.busy = True
        self.note.set('正在读取…' if action == 'read' else '正在应用并读回…')
        self.controls()
        if self.on_busy is not None:
            self.on_busy(True)

        def work():
            result, record, error, refresh_error = None, None, None, None
            try:
                result = function()
            except Exception as exc:
                error = short_error(exc)
            if action == 'read':
                record = result if error is None else None
            else:
                try:
                    partial = getattr(self.backend, 'snapshot_features', None)
                    if (action in FEATURE_NAMES or action == 'fan_owner') and callable(partial):
                        groups = ('fans',) if action == 'fan_owner' else \
                                 ('performance', 'levels', 'fans') if action == 'performance' else (action,)
                        update = partial(groups)
                        record = {**(self.record or {}), **update,
                                  'features': {**(self.record or {}).get('features', {}), **update.get('features', {})}}
                    else:
                        record = self.backend.snapshot()
                except Exception as exc:
                    refresh_error = short_error(exc)
            self.pending.put((action, result, record, error, refresh_error))

        threading.Thread(target=work, daemon=True).start()
        self.timer = self.window.after(80, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, result, record, error, refresh_error = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self.poll)
            return
        self.busy = False
        draft_note = ''
        if record is not None:
            drafts = self.drafts() if action in FEATURE_NAMES or action == 'apply_all' or self.preserve_read_drafts else {}
            previous_values = self.rendered_values
            self.record = record
            self.render()
            applied = (result or {}).get('applied', []) if action == 'apply_all' else None
            draft_note = self.preserve_drafts(action, drafts, previous_values, applied)
        for group, values in self.live_pending.items():
            self._rendering = True
            try:
                if group == 'fans':
                    self.fields['fan_mode'].set(label_for(FAN_MODES, values['mode']))
                    for key in ('cpu_rpm', 'gpu_rpm'):
                        if key in values:
                            self.fields[key].set(str(values[key]))
                elif group == 'keyboard_brightness':
                    self.fields[group].set(str(values['percent']))
            finally:
                self._rendering = False
        if error:
            self.note.set('操作未完成：' + error)
        elif action == 'fan_owner':
            self.note.set((result or {}).get('summary', '接管状态已更新。'))
        elif action == 'apply_all':
            result = result or {}
            applied = result.get('applied', [])
            text = '已应用：' + '、'.join(FEATURE_NAMES[k] for k in applied) + '。' if applied else '没有项目应用。'
            if result.get('errors'):
                text += ' 未完成：' + '；'.join(f'{FEATURE_NAMES[k]}：{v}' for k, v in result['errors'].items())
            self.note.set(text)
        elif refresh_error:
            self.note.set('已写入，但状态刷新失败：' + refresh_error)
        elif action == 'read':
            self.note.set('已读取散热与灯效状态。')
        elif action == 'restore':
            errors = (result or {}).get('errors', {})
            self.note.set('部分未恢复。' if errors else '原设置已恢复并读回。')
        elif action == 'quiet':
            self.note.set('已切换为静音/自动温控。')
        elif action == 'performance':
            extra = []
            if (result or {}).get('auto_fan_switched'):
                extra.append('风扇已切自动温控')
            pad_sync = ((result or {}).get('cooling_pad_sync') or {}).get('summary')
            if pad_sync:
                extra.append(pad_sync.rstrip('。'))
            self.note.set('性能模式已读回' + (('；' + '，'.join(extra) + '。') if extra else '。'))
        else:
            self.note.set(FEATURE_NAMES.get(action, '设置') + '已写入并读回。')
        if draft_note:
            self.note.set(self.note.get() + ' ' + draft_note)
        self.controls()
        self.preserve_read_drafts = False
        if self.on_busy is not None:
            self.on_busy(False)
        self._live_action = None
        if self.live_pending and not self.blocked and self.live_timer is None:
            self.live_timer = self.window.after(0, self.flush_live)
        elif self.pad_panel is not None and not self._pad_loaded and not self.blocked:
            self._pad_loaded = True
            self.pad_panel.read()

    def release_channel(self):
        if not self.busy:
            if self.pad_panel is not None:
                self.pad_panel.release_channel()
            if self.live_timer is not None:
                self.window.after_cancel(self.live_timer)
                self.live_timer = None
            self.live_pending.clear()
            release = getattr(self.backend, 'release_channel', None) or getattr(self.backend, 'close', None)
            if release:
                release()

    def close(self):
        if self.busy:
            return
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        if self.live_timer is not None:
            self.window.after_cancel(self.live_timer)
            self.live_timer = None
        self.live_pending.clear()
        if self.pad_panel is not None:
            self.pad_panel.close()
        release = getattr(self.backend, 'close', None)
        if release is not None:
            try:
                release()
            except Exception as exc:
                self.close_error = short_error(exc)
        if not self.embedded:
            self.window.grab_release()
        self.window.destroy()


def show(parent, backend=None, eco_locked=False):
    if backend is None:
        import blade_control
        backend = blade_control
    return HardwarePanel(parent, backend, eco_locked)


def embed(parent, backend=None, eco_locked=False, on_busy=None):
    if backend is None:
        import blade_control
        backend = blade_control
    return HardwarePanel(parent, backend, eco_locked, embedded=True, on_busy=on_busy)

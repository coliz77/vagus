"""Daily shortcuts: on-demand CPU presets and built-in screen brightness."""
import queue
import threading
import tkinter as tk
from tkinter import ttk
from panel_layout import bind_width


class QuickPanel:
    def __init__(self, parent, on_busy=None, power_backend=None, brightness_backend=None):
        if power_backend is None:
            import quick_power
            power_backend = quick_power
        if brightness_backend is None:
            import display_brightness
            brightness_backend = display_brightness
        self.power, self.brightness = power_backend, brightness_backend
        self.on_busy = on_busy
        self.window = ttk.Frame(parent)
        self.window.columnconfigure((0, 1), weight=1, uniform='quick')
        self.busy = self.blocked = False
        self.timer = None
        self.pending = queue.Queue()
        self.record = {}
        self.buttons = []
        power = ttk.LabelFrame(self.window, text='Windows 电源方案', padding=10)
        power.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 8))
        source_row = ttk.Frame(power)
        source_row.pack(fill='x')
        ttk.Label(source_row, text='选择调整范围，再点方案', style='Muted.TLabel').pack(side='left')
        self.scope = tk.StringVar(value='当前供电')
        self.scope_box = ttk.Combobox(source_row, textvariable=self.scope,
                                     values=['当前供电', '电池设置', '插电设置'], width=12, state='readonly')
        self.scope_box.pack(side='right')
        self.scope_box.bind('<<ComboboxSelected>>', lambda _: self.controls())
        modes = ttk.Frame(power)
        modes.pack(fill='x', pady=(8, 0))
        ttk.Label(modes, text='Windows 电源模式', style='Muted.TLabel').pack(side='left', padx=(0, 6))
        self.mode_buttons = {}
        for item in getattr(self.power, 'POWER_MODES', ()):
            button = ttk.Button(modes, text=item['label'], width=8,
                                command=lambda guid=item['guid']: self.power_mode(guid))
            button.pack(side='left', expand=True, fill='x', padx=(0, 4))
            self.mode_buttons[item['guid']] = button
        presets = ttk.Frame(power)
        presets.pack(fill='x', pady=(8, 6))
        for label, name in [('游戏/性能', 'performance'), ('日常', 'daily'), ('续航', 'battery'), ('轻载省电', 'light')]:
            button = ttk.Button(presets, text=label, width=8, command=lambda key=name: self.preset(key))
            button.pack(side='left', expand=True, fill='x', padx=(0, 4))
            self.buttons.append(button)
        from responsive_ui import Disclosure
        explanation = Disclosure(power, '方案说明与恢复')
        explanation.pack(fill='x')
        ttk.Label(explanation.body, text='针对 HX 370（4×Zen 5 + 8×Zen 5c）：游戏方案切最佳性能、长线程优先大核但可溢出到小核、'
                  '短任务自动分流、关闭 PCIe 链路节能；日常自动调度；续航偏小核。电源模式只作用于当前供电。细调在“处理器”。',
                  style='Muted.TLabel', wraplength=350).pack(fill='x')
        self.power_status = tk.StringVar(value='正在读取电源计划…')
        ttk.Label(power, textvariable=self.power_status, style='Muted.TLabel', wraplength=355).pack(anchor='w', pady=(5, 0))
        self.restore_button = ttk.Button(explanation.body, text='撤回处理器调整', command=self.restore)
        self.restore_button.pack(anchor='w', pady=(6, 0))
        self.display_slot = ttk.Frame(self.window)
        self.display_slot.grid(row=1, column=0, sticky='nsew', padx=(0, 5))
        self.brightness_card = brightness = ttk.LabelFrame(self.window, text='内屏亮度', padding=10)
        brightness.grid(row=1, column=1, sticky='nsew', padx=(5, 0))
        self.percent = tk.DoubleVar(value=50)
        self.percent_text = tk.StringVar(value='读取中')
        self.percent.trace_add('write', self.show_brightness_value)
        ttk.Label(brightness, textvariable=self.percent_text, style='Value.TLabel').pack(anchor='w')
        self.scale = ttk.Scale(brightness, from_=0, to=100, variable=self.percent)
        self.scale.pack(fill='x', pady=(6, 5))
        self.scale.bind('<ButtonRelease-1>', lambda _: self.apply_brightness())
        for key in ('Left', 'Right', 'Home', 'End', 'Prior', 'Next'):
            self.scale.bind('<KeyRelease-' + key + '>', lambda _: self.apply_brightness())
        self.brightness_status = tk.StringVar(value='拖动后松开即可生效')
        ttk.Label(brightness, textvariable=self.brightness_status,
                  style='Muted.TLabel', wraplength=350).pack(anchor='w')
        self.note = tk.StringVar(value='')
        footer = ttk.Frame(self.window)
        footer.grid(row=3, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        self.refresh_button = ttk.Button(footer, text='刷新快捷状态', command=self.read)
        ttk.Label(footer, textvariable=self.note, wraplength=660,
                  style='Muted.TLabel').pack(side='left', fill='x', expand=True)
        self._wide = None
        self._layout_width = None
        bind_width(self.window, self._layout)
        self.controls()

    def _layout(self, event):
        if event.widget is not self.window:
            return
        if event.width < 40 or event.width == self._layout_width:
            return
        self._layout_width = event.width
        wide = event.width >= 640
        if wide != self._wide:
            self._wide = wide
            if wide:
                self.display_slot.grid(row=1, column=0, columnspan=1, padx=(0, 5), pady=0)
                self.brightness_card.grid(row=1, column=1, columnspan=1, padx=(5, 0), pady=0)
            else:
                self.display_slot.grid(row=1, column=0, columnspan=2, padx=0, pady=0)
                self.brightness_card.grid(row=2, column=0, columnspan=2, padx=0, pady=(8, 0))
            # Footer follows the cards; never overlaps the narrow brightness row.
            self.refresh_button.master.grid(row=3, column=0, columnspan=2)
        for child in self.window.winfo_children():
            for label in self._labels(child):
                if int(label.cget('wraplength') or 0):
                    half = wide and any(str(label).startswith(str(card) + '.')
                                        for card in (self.display_slot, self.brightness_card))
                    target = max(120, (event.width - 10) // 2 - 28 if half else event.width - 44)
                    if int(label.cget('wraplength')) != target:
                        label.configure(wraplength=target)

    @staticmethod
    def _labels(parent):
        for child in parent.winfo_children():
            if isinstance(child, ttk.Label):
                yield child
            else:
                yield from QuickPanel._labels(child)

    def selected_scope(self):
        return {'电池设置': 'dc', '插电设置': 'ac'}.get(self.scope.get())

    def show_brightness_value(self, *_):
        self.percent_text.set(f'{round(self.percent.get())}%')

    def controls(self):
        locked = self.busy or self.blocked
        power = self.record.get('power') or {}
        enabled = bool(power.get('plan_guid')) and not locked
        self.scope_box.configure(state='disabled' if locked else 'readonly')
        for button in self.buttons:
            button.configure(state='normal' if enabled else 'disabled')
        active = power.get('overlay_guid', 'unknown')
        for guid, button in self.mode_buttons.items():
            button.configure(state='normal' if enabled else 'disabled',
                             style='Accent.TButton' if guid == active else 'TButton')
        scope = self.selected_scope() or power.get('scope')
        restorable = power.get('restore_available', {}).get(scope, False)
        self.restore_button.configure(state='normal' if enabled and restorable else 'disabled')
        self.scale.configure(state='normal' if (self.record.get('brightness') or {}).get('available')
                             and not locked else 'disabled')
        self.refresh_button.configure(state='disabled' if locked else 'normal')

    def set_blocked(self, blocked):
        self.blocked = bool(blocked)
        self.controls()

    def render(self):
        power = self.record.get('power') or {}
        from quick_power import settings_text
        scope = power.get('scope')
        self.power_status.set(settings_text(scope, power.get('mode_label'), power.get('values', {}).get(scope, {}))
                              if power.get('plan_guid') else str(power.get('error') or '电源设置暂不可用'))
        brightness = self.record.get('brightness') or {}
        if brightness.get('available'):
            self.percent.set(brightness['percent'])
            self.percent_text.set(f"{brightness['percent']}%")
            self.brightness_status.set('拖动后松开即可生效')
        else:
            self.percent_text.set('暂不可用')
            self.brightness_status.set(str(brightness.get('reason') or '未取得内屏亮度接口'))
        self.controls()

    def read(self):
        def read():
            states = {}
            for key, backend in (('power', self.power), ('brightness', self.brightness)):
                try:
                    states[key] = backend.snapshot()
                except Exception as exc:
                    states[key] = {'available': False, 'error': str(exc), 'reason': str(exc)}
            return states
        self.run('read', read)

    def power_mode(self, guid):
        label = next((item['label'] for item in self.power.POWER_MODES if item['guid'] == guid), '')
        self.last_power_note = f'Windows 电源模式已切换为{label}（当前供电）。'
        self.run('power', lambda: self.power.set_power_mode(guid))

    def preset(self, name, scope_current=False):
        self.last_preset = {'battery': '续航', 'daily': '日常', 'performance': '游戏/性能', 'light': '轻载省电'}.get(name, name)
        scope = None if scope_current else self.selected_scope()
        target = {'ac': '插电设置', 'dc': '电池设置'}.get(scope, '当前供电')
        self.last_power_note = f'{self.last_preset}已应用到{target}，可在“方案说明与恢复”撤回。'
        self.run('power', lambda: self.power.apply_preset(name, scope=scope))

    def restore(self):
        scope = self.selected_scope()
        target = {'ac': '插电设置', 'dc': '电池设置'}.get(scope, '当前供电')
        self.last_power_note = f'已撤回{target}的处理器调整。'
        self.run('power', lambda: self.power.restore(scope=scope))

    def apply_brightness(self):
        state = self.record.get('brightness') or {}
        if not state.get('available') or self.busy or self.blocked:
            return
        percent = round(self.percent.get())
        levels = state.get('levels') or list(range(101))
        percent = min(levels, key=lambda value: abs(value - percent))
        self.percent.set(percent)
        if percent == state.get('percent'):
            return
        self.run('brightness', lambda: self.brightness.set_brightness(percent, instance=state.get('instance')))

    def run(self, action, function):
        if self.busy or self.blocked:
            return
        self.busy = True
        self.controls()
        if self.on_busy:
            self.on_busy(True)
        self.note.set('正在读取…' if action == 'read' else '正在应用…')

        def work():
            result, states, error, refresh_error = None, {}, None, None
            try:
                result = function()
                if action == 'read':
                    states = result
                elif action == 'brightness':
                    states = {'brightness': result}
            except Exception as exc:
                error = str(exc) or '操作未完成'
                if action == 'brightness':
                    # A failed confirmation must not leave the old label on
                    # screen after the physical panel has already changed.
                    try:
                        states['brightness'] = getattr(exc, 'readback', None) or self.brightness.snapshot()
                    except Exception as read_error:
                        states['brightness'] = {'available': False, 'reason': str(read_error)}
            if action == 'power':
                if result is not None and result.get('readback') is not None:
                    states['power'] = result['readback']
                else:
                    try:
                        states['power'] = self.power.snapshot()
                    except Exception as exc:
                        refresh_error = str(exc) or '状态读取失败'
            self.pending.put((action, result, states, error, refresh_error))

        threading.Thread(target=work, daemon=True).start()
        self.timer = self.window.after(80, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, result, states, error, refresh_error = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self.poll)
            return
        self.busy = False
        self.record.update(states)
        self.render()
        if error is not None:
            self.note.set('未完成：' + error.splitlines()[0][:180])
        elif action == 'power':
            summary = (result or {}).get('summary') if isinstance(result, dict) else None
            self.note.set(summary or getattr(self, 'last_power_note', '处理器设置已应用。'))
        elif action == 'brightness':
            self.note.set('内屏亮度已调整。')
        else:
            self.note.set('')
        if refresh_error:
            self.note.set(self.note.get() + ' 状态读取失败，请刷新。')
        if self.on_busy:
            self.on_busy(False)

    def close(self):
        if not self.busy:
            if self.timer is not None:
                self.window.after_cancel(self.timer)
            self.window.destroy()

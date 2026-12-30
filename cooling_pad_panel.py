"""Lightweight HyperBoost cooling-pad controls, read only on entry/actions."""
import queue
import threading
import tkinter as tk
from tkinter import colorchooser, ttk
from panel_layout import bind_width

import cooling_pad

FAN_MODES = {'自动': 'auto', '自定义曲线': 'curve', '手动': 'manual', '低档 · 1600': 'low', '中档 · 2200': 'mid',
             '高档 · 2700': 'high', '关闭风扇': 'off'}


def fan_mode_label(fan, current='手动'):
    if fan.get('control_mode') == 'curve':
        return '自定义曲线'
    if fan.get('control_mode') == 'auto' or (fan.get('source') == 0 and fan.get('mode') in (3, 4, 5)):
        return '自动'
    if fan.get('mode') == 6:
        return '关闭风扇'
    # Manual 1600 and the low preset share exactly the same device bytes.
    # Preserve the user's choice instead of disabling their manual slider.
    selected = FAN_MODES.get(current)
    if selected == 'manual' and fan.get('source') == 1 and fan.get('mode') == 0:
        return '手动'
    if selected in cooling_pad.PRESETS and cooling_pad.PRESETS[selected] == (fan.get('mode'), fan.get('units')):
        return current
    return next((name for name, value in FAN_MODES.items()
        if value in cooling_pad.PRESETS and cooling_pad.PRESETS[value] == (fan.get('mode'), fan.get('units'))), '手动')


class PadPanel:
    def __init__(self, parent, on_busy=None, backend=None, lighting_parent=None):
        self.backend, self.on_busy = backend or cooling_pad.Controller(), on_busy
        self.window = ttk.Frame(parent, padding=6)
        self.busy = self.blocked = self.loaded = self.rendering = False
        self.active_action = None
        self._compact = None
        self.wrap_labels = []
        self.timer = self.live_timer = None
        self.pending, self.live = queue.Queue(), set()
        self.record = {}
        self.widgets = []
        panels = ttk.Frame(self.window)
        self.panels = panels
        panels.pack(fill='x')
        panels.columnconfigure(0, weight=1)
        panels.columnconfigure(1, weight=0 if lighting_parent is not None else 2)
        fan = ttk.LabelFrame(panels, text='底座风扇', padding=8)
        self.fan_card = fan
        fan.grid(row=0, column=0, sticky='nsew', padx=0 if lighting_parent is not None else (0, 6))
        self.mode = tk.StringVar(value='手动')
        combo = ttk.Combobox(fan, textvariable=self.mode, values=list(FAN_MODES), state='readonly', width=18)
        combo.pack(anchor='w', fill='x')
        combo.bind('<<ComboboxSelected>>', lambda *_: self.mode_changed())
        self.widgets.append((combo, 'readonly', 'fan'))
        self.rpm = tk.DoubleVar(value=1300)
        self.rpm_text = tk.StringVar(value='1300 RPM')
        speed_row = ttk.Frame(fan)
        speed_row.pack(fill='x', pady=4)
        self.fan_scale = self.scale(speed_row, self.rpm, cooling_pad.MIN_RPM, cooling_pad.MAX_RPM,
                                    'fan', cooling_pad.RPM_STEP, self.rpm_text, ' RPM')
        apply_fan = ttk.Button(fan, text='应用风扇', command=lambda: self.run('fan'))
        self.widgets.append((apply_fan, 'normal', 'fan'))
        self._external_lighting = lighting_parent is not None
        light_host = lighting_parent if lighting_parent is not None else panels
        light = ttk.LabelFrame(light_host, text='底座灯光', padding=8)
        self.light_card = light
        if lighting_parent is not None:
            light.pack(fill='x', pady=(6, 0))
        else:
            light.grid(row=0, column=1, sticky='nsew')
        row = ttk.Frame(light)
        row.pack(fill='x')
        self.brightness = tk.DoubleVar(value=100)
        self.bright_text = tk.StringVar(value='100%')
        self.brightness_scale = self.scale(row, self.brightness, 0, 100, 'brightness', 1, self.bright_text, '%')
        row = ttk.Frame(light)
        row.pack(fill='x', pady=(4, 0))
        self.effect = tk.StringVar(value='呼吸')
        self.effects = {label: key for key, label in cooling_pad.EFFECTS.items()}
        self.effect_box = ttk.Combobox(row, textvariable=self.effect, values=list(self.effects), state='readonly', width=9)
        self.effect_box.pack(side='left')
        self.effect_box.bind('<<ComboboxSelected>>', lambda *_: self.effect_changed())
        self.color = (0, 255, 0)
        color = ttk.Button(row, text='选择颜色', command=self.choose_color)
        self.color_button = color
        color.pack(side='left', padx=8)
        row = ttk.Frame(light)
        row.pack(fill='x', pady=(4, 0))
        self.direction = tk.StringVar(value='向右')
        direction = ttk.Combobox(row, textvariable=self.direction, values=['向左', '向右'], state='readonly', width=7)
        self.direction_box = direction
        direction.pack(side='left')
        direction.bind('<<ComboboxSelected>>', lambda *_: self.run('lighting'))
        apply_light = ttk.Button(row, text='应用灯效', command=lambda: self.run('lighting'))
        for widget, state in ((self.effect_box, 'readonly'), (color, 'normal'),
                              (direction, 'readonly'), (apply_light, 'normal')):
            self.widgets.append((widget, state, 'lighting'))
        self.build_curve_editor()
        self.fan_status = tk.StringVar(value='选择此页时读取底座参数。')
        self.fan_status_label = self.wrapped_label(self.window, textvariable=self.fan_status)
        self.fan_status_label.pack(fill='x', pady=(4, 2))
        self.light_status = tk.StringVar(value='灯效由底座固件执行。')
        self.wrapped_label(light, textvariable=self.light_status, style='Muted.TLabel').pack(fill='x', pady=(4, 0))
        buttons = ttk.Frame(self.window)
        buttons.pack(fill='x')
        self.read_button = ttk.Button(buttons, text='重新读取底座', command=self.read)
        self.restore_button = ttk.Button(buttons, text='恢复底座原设置', command=lambda: self.run('restore'))
        self.actions_button = ttk.Menubutton(buttons, text='重读 / 恢复')
        self.actions_button.pack(side='right')
        self.actions_menu = tk.Menu(self.actions_button, tearoff=False)
        self.actions_menu.add_command(label='重新读取底座', command=self.read)
        self.actions_menu.add_command(label='恢复底座原设置', command=lambda: self.run('restore'))
        self.actions_button.configure(menu=self.actions_menu)
        self.note = tk.StringVar(value='自动 / 自定义曲线按 CPU/GPU 较高温度调速，托盘继续运行；退出后保留最后风速。')
        self.wrapped_label(self.window, textvariable=self.note).pack(fill='x', pady=(6, 0))
        bind_width(self.window, self.adapt_layout)
        self.controls()

    def build_curve_editor(self):
        self.curve_frame = ttk.LabelFrame(self.window, text='自定义温度曲线', padding=8)
        self.wrapped_label(self.curve_frame,
            text='按 CPU/GPU 较高温度调速，节点之间平滑过渡；编辑后点击“保存并应用曲线”。').pack(fill='x')
        header = ttk.Frame(self.curve_frame)
        header.pack(fill='x', pady=(6, 2))
        ttk.Label(header, text='节点', width=4).pack(side='left')
        ttk.Label(header, text='温度 °C', width=12).pack(side='left')
        ttk.Label(header, text='风速 RPM').pack(side='left')
        self.curve_body = ttk.Frame(self.curve_frame)
        self.curve_body.pack(fill='x')
        self.curve_rows = []
        self.curve_dirty = self._curve_rendering = False
        self._curve_saved = None
        self._submitted_curve = None
        self.curve_preview = tk.Canvas(self.curve_frame, height=126, highlightthickness=0)
        self.curve_preview.pack(fill='x', pady=(6, 2))
        self.curve_preview.bind('<Configure>', lambda *_: self.draw_curve())
        self.curve_hint = tk.StringVar()
        self.wrapped_label(self.curve_frame, textvariable=self.curve_hint).pack(fill='x')
        actions = ttk.Frame(self.curve_frame)
        actions.pack(fill='x', pady=(6, 0))
        self.curve_add_button = ttk.Button(actions, text='添加节点', command=self.add_curve_point)
        self.curve_default_button = ttk.Button(actions, text='恢复默认草稿', command=self.default_curve)
        self.curve_apply_button = ttk.Button(actions, text='保存并应用曲线', command=lambda: self.run('curve'))
        for button in (self.curve_add_button, self.curve_default_button, self.curve_apply_button):
            button.pack(side='left', padx=(0, 6))
        getter = getattr(self.backend, 'curve_config', None)
        load_error = None
        try:
            points = getter() if getter is not None else cooling_pad.AUTO_CURVE
        except Exception as exc:
            points = cooling_pad.AUTO_CURVE
            load_error = str(exc)
        self.set_curve_draft(points, dirty=bool(load_error))
        if load_error:
            self.curve_hint.set('原曲线读取失败，已载入默认草稿：' + load_error)

    def append_curve_row(self, temperature, rpm):
        frame = ttk.Frame(self.curve_body)
        frame.pack(fill='x', pady=2)
        frame.columnconfigure(1, weight=1)
        frame.columnconfigure(2, weight=1)
        row = dict(frame=frame, temperature=tk.StringVar(value=str(temperature)),
                   rpm=tk.StringVar(value=str(rpm)))
        row['number'] = ttk.Label(frame, text=str(len(self.curve_rows) + 1), width=4)
        row['number'].grid(row=0, column=0, sticky='w')
        row['temperature_entry'] = ttk.Spinbox(frame, textvariable=row['temperature'],
            from_=20, to=100, increment=1, width=8)
        row['rpm_entry'] = ttk.Spinbox(frame, textvariable=row['rpm'],
            from_=cooling_pad.MIN_RPM, to=cooling_pad.MAX_RPM, increment=cooling_pad.RPM_STEP, width=9)
        row['temperature_entry'].grid(row=0, column=1, sticky='ew', padx=(0, 6))
        row['rpm_entry'].grid(row=0, column=2, sticky='ew', padx=(0, 6))
        row['delete_button'] = ttk.Button(frame, text='删除', width=5,
                                         command=lambda: self.remove_curve_point(row))
        row['delete_button'].grid(row=0, column=3)
        self.curve_rows.append(row)
        for variable in (row['temperature'], row['rpm']):
            variable.trace_add('write', self.curve_edited)

    def set_curve_draft(self, points, dirty=False):
        self._curve_rendering = True
        try:
            for row in self.curve_rows:
                row['frame'].destroy()
            self.curve_rows.clear()
            for temperature, rpm in points:
                self.append_curve_row(temperature, rpm)
            self.curve_dirty = bool(dirty)
            if not dirty:
                self._curve_saved = tuple(tuple(point) for point in points)
        finally:
            self._curve_rendering = False
        self.draw_curve()
        if hasattr(self, 'actions_menu'):
            self.controls()

    def draft_curve(self):
        try:
            points = [(int(row['temperature'].get().strip()), int(row['rpm'].get().strip()))
                      for row in self.curve_rows]
        except (ValueError, tk.TclError) as exc:
            raise ValueError('曲线温度和风速需填写整数。') from exc
        return cooling_pad.validate_curve(points)

    def curve_edited(self, *_):
        if not self._curve_rendering:
            self.curve_dirty = True
            self.draw_curve()

    def add_curve_point(self):
        if self.busy or self.blocked or len(self.curve_rows) >= 12:
            return
        try:
            points = list(self.draft_curve())
        except ValueError:
            self.append_curve_row('', '')
            self.curve_dirty = True
            self.draw_curve()
            self.controls()
            return
        if points[-1][0] < 100:
            points.append((min(100, points[-1][0] + 5), points[-1][1]))
        elif points[0][0] > 20:
            points.insert(0, (max(20, points[0][0] - 5), points[0][1]))
        else:
            index = max(range(len(points) - 1), key=lambda i: points[i + 1][0] - points[i][0])
            low, high = points[index:index + 2]
            temperature = (low[0] + high[0]) // 2
            rpm = round((low[1] + (temperature - low[0]) / (high[0] - low[0])
                         * (high[1] - low[1])) / cooling_pad.RPM_STEP) * cooling_pad.RPM_STEP
            points.insert(index + 1, (temperature, rpm))
        self.set_curve_draft(points, dirty=True)

    def remove_curve_point(self, row):
        if self.busy or self.blocked or len(self.curve_rows) <= 2:
            return
        self.curve_rows.remove(row)
        row['frame'].destroy()
        for index, item in enumerate(self.curve_rows, 1):
            item['number'].configure(text=str(index))
        self.curve_dirty = True
        self.draw_curve()
        self.controls()

    def default_curve(self):
        if not self.busy and not self.blocked:
            self.set_curve_draft(cooling_pad.AUTO_CURVE, dirty=True)

    def draw_curve(self):
        canvas = self.curve_preview
        style = ttk.Style(self.window)
        bg = style.lookup('TFrame', 'background') or '#F5F5F7'
        muted = style.lookup('Muted.TLabel', 'foreground') or '#515154'
        accent = style.lookup('Selected.Nav.TButton', 'foreground') or '#0071E3'
        border = style.lookup('TLabelframe', 'bordercolor') or '#87919b'
        canvas.configure(background=bg)
        canvas.delete('all')
        width, height = max(250, canvas.winfo_width()), 126
        left, top, right, bottom = 42, 12, width - 12, height - 24
        canvas.create_line(left, top, left, bottom, right, bottom, fill=border)
        canvas.create_text(left - 5, top, text='3200', anchor='e', fill=muted)
        canvas.create_text(left - 5, bottom, text='500', anchor='e', fill=muted)
        canvas.create_text(left, bottom + 13, text='20°C', anchor='w', fill=muted)
        canvas.create_text(right, bottom + 13, text='100°C', anchor='e', fill=muted)
        try:
            points = self.draft_curve()
        except ValueError as exc:
            self.curve_hint.set(str(exc))
            return
        coordinates = [(left + (temperature - 20) / 80 * (right - left),
                        bottom - (rpm - cooling_pad.MIN_RPM) /
                        (cooling_pad.MAX_RPM - cooling_pad.MIN_RPM) * (bottom - top))
                       for temperature, rpm in points]
        canvas.create_line(*[value for point in coordinates for value in point], fill=accent, width=2)
        for x, y in coordinates:
            canvas.create_oval(x - 3.5, y - 3.5, x + 3.5, y + 3.5, fill=accent, outline='')
        prefix = '未保存草稿' if self.curve_dirty else '已保存曲线'
        self.curve_hint.set(f'{prefix} · {len(points)} 个节点 · 温度 20–100°C，风速 500–3200 RPM，步进 50。')

    def wrapped_label(self, parent, **kwargs):
        label = ttk.Label(parent, wraplength=520, justify='left', **kwargs)
        self.wrap_labels.append(label)
        return label

    def adapt_layout(self, event=None):
        width = event.width if event is not None else self.window.winfo_width()
        if width <= 1:
            return
        if not self._external_lighting:
            compact = width < 620
            if compact != self._compact:
                self._compact = compact
                self.panels.columnconfigure(0, weight=1)
                self.panels.columnconfigure(1, weight=0 if compact else 2)
                self.fan_card.grid_configure(row=0, column=0, padx=0 if compact else (0, 6))
                self.light_card.grid_configure(row=1 if compact else 0, column=0 if compact else 1,
                                               pady=(6, 0) if compact else 0)
        for label in self.wrap_labels:
            label.configure(wraplength=max(160, width - 32))

    def scale(self, parent, variable, low, high, action, step, text, suffix):
        slot = ttk.Frame(parent)
        slot.pack(side='left', fill='x', expand=True)
        ttk.Label(slot, textvariable=text, width=9).pack(side='right')
        def changed(value):
            value = max(low, min(high, round(float(value) / step) * step))
            text.set(str(value) + suffix)
            feature = 'fan' if action == 'fan' else 'lighting'
            if not self.rendering and (self.record.get('features', {}).get(feature) or {}).get('available'):
                self.live.add(action)
                self.schedule_live()
        scale = ttk.Scale(slot, variable=variable, from_=low, to=high, command=changed)
        scale.pack(side='left', fill='x', expand=True)
        scale.bind('<ButtonRelease-1>', lambda *_: self.schedule_live(immediate=True))
        def key(event):
            current = round(variable.get() / step) * step
            value = low if event.keysym == 'Home' else high if event.keysym == 'End' else \
                    current + (step if event.keysym in ('Right', 'Up') else -step)
            value = max(low, min(high, value))
            variable.set(value)
            changed(value)
            return 'break'
        for name in ('Left', 'Right', 'Up', 'Down', 'Home', 'End'):
            scale.bind('<KeyPress-' + name + '>', key)
            scale.bind('<KeyRelease-' + name + '>', lambda *_: self.schedule_live(immediate=True))
        self.widgets.append((scale, 'normal', 'fan' if action == 'fan' else 'lighting'))
        return scale

    def schedule_live(self, immediate=False):
        if self.live_timer is not None:
            self.window.after_cancel(self.live_timer)
            self.live_timer = None
        if not self.busy and not self.blocked and self.live:
            self.live_timer = self.window.after(0 if immediate else 100, self.flush_live)

    def flush_live(self):
        self.live_timer = None
        if not self.busy and not self.blocked and self.live:
            self.run(self.live.pop())

    def mode_changed(self):
        self.live.discard('fan')
        if not self.live and self.live_timer is not None:
            self.window.after_cancel(self.live_timer)
            self.live_timer = None
        self.controls()
        if self.mode.get() == '手动':
            self.rpm_text.set(str(round(self.rpm.get() / 50) * 50) + ' RPM')
        self.run('fan')

    def effect_changed(self):
        self.controls()
        self.run('lighting')

    def choose_color(self):
        if self.busy or self.blocked:
            return
        rgb, _ = colorchooser.askcolor(color='#%02x%02x%02x' % self.color, parent=self.window)
        if rgb is not None:
            self.color = tuple(round(v) for v in rgb)
            self.run('lighting')

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()
        self.schedule_live()

    def controls(self):
        locked = self.busy or self.blocked
        for widget, state, feature in self.widgets:
            allowed = (self.record.get('features', {}).get(feature) or {}).get('available')
            if widget is self.fan_scale:
                allowed = allowed and self.mode.get() == '手动'
            live_drag = ((widget is self.fan_scale and self.active_action == 'fan') or
                         (widget is self.brightness_scale and self.active_action == 'brightness'))
            widget.configure(state=state if allowed and not self.blocked and (not self.busy or live_drag) else 'disabled')
        custom = self.mode.get() == '自定义曲线'
        if custom and not self.curve_frame.winfo_manager():
            self.curve_frame.pack(fill='x', pady=(8, 4), before=self.fan_status_label)
        elif not custom and self.curve_frame.winfo_manager():
            self.curve_frame.pack_forget()
        for row in self.curve_rows:
            for key in ('temperature_entry', 'rpm_entry'):
                row[key].configure(state='disabled' if locked else 'normal')
            row['delete_button'].configure(state='disabled' if locked or len(self.curve_rows) <= 2 else 'normal')
        self.curve_add_button.configure(state='disabled' if locked or len(self.curve_rows) >= 12 else 'normal')
        self.curve_default_button.configure(state='disabled' if locked else 'normal')
        fan_available = (self.record.get('features', {}).get('fan') or {}).get('available')
        self.curve_apply_button.configure(state='normal' if not locked and fan_available else 'disabled')
        effect = self.effects.get(self.effect.get())
        if effect in (1, 2):
            self.color_button.pack(side='left', padx=8)
        else:
            self.color_button.pack_forget()
        if effect == 4:
            self.direction_box.pack(side='left')
        else:
            self.direction_box.pack_forget()
        self.read_button.configure(state='disabled' if locked else 'normal')
        self.restore_button.configure(state='normal' if self.record.get('can_restore') and not locked else 'disabled')
        self.actions_button.configure(state='disabled' if locked else 'normal')
        self.actions_menu.entryconfigure(0, state='disabled' if locked else 'normal')
        self.actions_menu.entryconfigure(1, state='normal' if self.record.get('can_restore') and not locked else 'disabled')

    def read(self):
        self.run('read')

    def refresh_auto_status(self):
        """Render the worker's cached policy state; never read a device here."""
        getter = getattr(self.backend, 'auto_status', None)
        if getter is None or self.busy or self.mode.get() not in ('自动', '自定义曲线'):
            return
        status = getter()
        label = '自定义曲线' if status.get('profile') == 'curve' else '自动'
        if status.get('active'):
            target = status.get('target_rpm')
            feedback = status.get('feedback_rpm')
            text = f'{label}目标 {target if target is not None else "—"} RPM'
            if status.get('temperature_c') is not None:
                text += f' · 温度 {status["temperature_c"]:.1f}°C'
            text += f' · 设备反馈 {feedback if feedback is not None else "—"} RPM'
            if status.get('reason'):
                text += '；' + status['reason']
            self.fan_status.set(text)
        elif status.get('reason'):
            self.fan_status.set(label + '调速已暂停：' + status['reason'])

    def run(self, action):
        if self.busy or self.blocked:
            return
        try:
            if action == 'fan':
                mode = FAN_MODES[self.mode.get()]
                rpm = max(cooling_pad.MIN_RPM, min(cooling_pad.MAX_RPM,
                    round(self.rpm.get() / cooling_pad.RPM_STEP) * cooling_pad.RPM_STEP))
                function = lambda: self.backend.set_fan(mode, rpm)
            elif action == 'curve':
                points = self.draft_curve()
                self.live.discard('fan')
                self._submitted_curve = tuple(tuple(point) for point in points)
                function = lambda: self.backend.set_curve(points, apply=True)
            elif action == 'brightness':
                percent = max(0, min(100, round(self.brightness.get())))
                function = lambda: self.backend.set_brightness(percent)
            elif action == 'lighting':
                percent, effect = round(self.brightness.get()), self.effects[self.effect.get()]
                color, direction = self.color, 1 if self.direction.get() == '向左' else 2
                function = lambda: self.backend.set_lighting(percent, effect, color, direction)
            else:
                function = self.backend.restore if action == 'restore' else lambda: None
        except (KeyError, ValueError) as exc:
            self.note.set(str(exc))
            return
        self.busy, self.loaded = True, True
        self.active_action = action
        self.controls()
        if self.on_busy:
            self.on_busy(True)
        self.note.set('正在读取…' if action == 'read' else '正在应用并读回…')
        def work():
            result, record, error = None, None, None
            try:
                result = function()
            except Exception as exc:
                error = str(exc)
            try:
                features = ('fan',) if action in ('fan', 'curve') else ('lighting',) if action in ('brightness', 'lighting') else None
                record = self.backend.snapshot(features=features)
            except Exception as exc:
                error = (error + '；' if error else '') + str(exc)
            self.pending.put((action, result, record, error))
        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception as exc:
            self.pending.put((action, None, None, str(exc)))
        self.timer = self.window.after(80, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, result, record, error = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self.poll)
            return
        self.busy = False
        self.active_action = None
        if record:
            old = self.record.get('features', {})
            self.record = dict(record, features={**old, **record.get('features', {})})
        else:
            self.record = {}
        fan, light = (self.record.get('features', {}).get(key) or {} for key in ('fan', 'lighting'))
        self.rendering = True
        try:
            saved_points = self.record.get('curve_points')
            if saved_points is not None:
                saved = tuple(tuple(point) for point in saved_points)
                confirmed_save = action == 'curve' and saved == self._submitted_curve
                if self.record.get('curve_error'):
                    if not self.curve_dirty:
                        self.set_curve_draft(saved_points, dirty=True)
                    self.curve_hint.set('原曲线读取失败，请检查草稿后保存：' + self.record['curve_error'])
                elif not self.curve_dirty or confirmed_save:
                    self.set_curve_draft(saved_points)
            if fan.get('available'):
                smart = fan.get('source') == 0 and fan.get('mode') in (3, 4, 5)
                if fan.get('control_mode') == 'curve':
                    self.fan_status.set(f'自定义曲线调速 · 设备反馈 {fan.get("feedback_rpm", "—")} RPM')
                elif fan.get('control_mode') == 'auto':
                    self.fan_status.set(f'自动调速 · 设备反馈 {fan.get("feedback_rpm", "—")} RPM')
                elif smart:
                    self.fan_status.set('原厂智能档；选择“自动”后由 Vagus 按温度接管。')
                elif fan.get('mode') == 6:
                    self.fan_status.set('风扇已关闭')
                else:
                    self.fan_status.set(f'目标 {fan["rpm"]} RPM · 设备反馈 {fan.get("feedback_rpm", "—")} RPM；手动 {cooling_pad.MIN_RPM}–{cooling_pad.MAX_RPM}，步进 {cooling_pad.RPM_STEP}。')
            else:
                self.fan_status.set(fan.get('error', '风扇不可用'))
            self.light_status.set(f'当前亮度 {light["brightness"]}% · {cooling_pad.EFFECTS.get(light["effect_id"], "原厂灯效")}'
                                  if light.get('available') else light.get('error', '灯光不可用'))
            if fan.get('available') and action in ('read', 'restore', 'fan', 'curve') and 'fan' not in self.live:
                name = fan_mode_label(fan, self.mode.get())
                if name == '手动' and fan.get('rpm') is not None:
                    self.rpm.set(min(cooling_pad.MAX_RPM, max(cooling_pad.MIN_RPM, fan['rpm'])))
                    self.rpm_text.set(str(round(self.rpm.get())) + ' RPM')
                self.mode.set(name)
            if light.get('available'):
                if action in ('read', 'restore', 'brightness', 'lighting') and 'brightness' not in self.live:
                    self.brightness.set(light['brightness'])
                    self.bright_text.set(str(light['brightness']) + '%')
                if action in ('read', 'restore', 'lighting'):
                    options = {cooling_pad.EFFECTS[i]: i for i in light['supported_effects']}
                    self.effects = options
                    self.effect_box.configure(values=list(options))
                    self.effect.set(cooling_pad.EFFECTS.get(light['effect_id'], ''))
                    if len(light['colors']) >= 3:
                        self.color = tuple(light['colors'][:3])
                    self.direction.set('向左' if light['effect'][3] == 1 else '向右')
        finally:
            self.rendering = False
            if self.on_busy:
                self.on_busy(False)
            self.controls()
        self.refresh_auto_status()
        summary = (result or {}).get('summary', '底座参数已读取；未修改设置。')
        if not error and action == 'fan' and self.mode.get() == '自定义曲线' and self.curve_dirty:
            summary += ' 当前使用已保存曲线，编辑草稿后请保存并应用。'
        self.note.set('未完成：' + error if error else summary)
        self.schedule_live()

    def release_channel(self):
        if not self.busy:
            self.live.clear()
            if self.live_timer is not None:
                self.window.after_cancel(self.live_timer)
                self.live_timer = None
            self.backend.close()

    def close(self):
        if self.busy:
            return
        self.release_channel()
        if self.timer is not None:
            self.window.after_cancel(self.timer)

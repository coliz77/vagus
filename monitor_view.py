"""Compact single-row CPU/GPU/RAM/Power status strip; render only, no hardware I/O."""
import tkinter as tk
from tkinter import ttk


def number(value, unit, digits=1):
    return f'{value:.{digits}f}{unit}' if type(value) in (int, float) else '—'


def range_text(row):
    return '最低 ' + number(row.get('min_power_w'), 'W') + ' / 最高 ' + number(row.get('max_power_w'), 'W')


def sensor_short(label, row):
    states = {'disabled': '已停用', 'missing': '未枚举', 'sleeping': '休眠', 'unavailable': '—'}
    state = row.get('state', 'unavailable')
    if state != 'active':
        return f"{label} {states.get(state, '—')}"
    temp = number(row.get('temperature_c'), '°C', 0)
    watts = number(row.get('power_w'), 'W', 0 if (row.get('power_w') or 0) >= 10 else 1)
    return f'{label} {temp} · {watts}'


class MonitorView:
    def __init__(self, parent):
        self.window = ttk.Frame(parent, style='PillBar.TFrame', padding=(8, 4))
        self.cpu = tk.StringVar(value='CPU —')
        self.gpu = tk.StringVar(value='GPU —')
        self.ram = tk.StringVar(value='内存 —')
        self.detail_text = tk.StringVar(value='')
        row = ttk.Frame(self.window, style='PillBar.TFrame')
        row.pack(fill='x')
        for idx, var in enumerate((self.cpu, self.gpu, self.ram)):
            if idx:
                ttk.Label(row, text='│', style='Muted.TLabel',
                          background=self._bar_bg()).pack(side='left', padx=6)
            ttk.Label(row, textvariable=var, background=self._bar_bg(),
                      font=('Microsoft YaHei UI', 9)).pack(side='left')
        self.details = ttk.Button(row, text='详情', command=self.toggle_details,
                                  style='Quiet.TButton', width=4)
        self.details.pack(side='right')
        self.expanded = False
        self.error_label = ttk.Label(self.window, textvariable=self.detail_text,
                                     style='Muted.TLabel', background=self._bar_bg(),
                                     wraplength=460, justify='left')

    def _bar_bg(self):
        return ttk.Style(self.window).lookup('PillBar.TFrame', 'background') or '#EBEBF0'

    def sync_theme(self, palette):
        bg = palette['bg_subtle']
        for child in self.window.winfo_children():
            if isinstance(child, ttk.Label):
                child.configure(background=bg)
            elif isinstance(child, ttk.Frame):
                for item in child.winfo_children():
                    if isinstance(item, ttk.Label):
                        item.configure(background=bg)

    def toggle_details(self):
        self.expanded = not self.expanded
        if self.expanded:
            self.error_label.pack(fill='x', pady=(3, 0))
        else:
            self.error_label.pack_forget()

    def render(self, record):
        if not record:
            return
        cpu, gpu, system = (record.get(key) or {} for key in ('cpu', 'gpu', 'system'))
        ram = record.get('ram') or {}
        for var, text in (
            (self.cpu, sensor_short('CPU', cpu)),
            (self.gpu, sensor_short('GPU', gpu)),
            (self.ram, f"内存 {ram['percent']}%" if isinstance(ram.get('percent'), int) else '内存 —'),
        ):
            if var.get() != text:
                var.set(text)
        parts = [f'CPU {range_text(cpu)}', f'GPU {range_text(gpu)}', f'整机 {range_text(system)}']
        if isinstance(ram.get('used_gb'), (int, float)) and isinstance(ram.get('total_gb'), (int, float)):
            parts.append(f"内存 {ram['used_gb']:.1f}/{ram['total_gb']:.1f} GB")
        errors = [str(v) for v in (record.get('error'), cpu.get('error'), gpu.get('error')) if v]
        detail = ' · '.join(parts) + ((' | ' + '；'.join(errors)) if errors else '')
        detail = detail[:360]
        if self.detail_text.get() != detail:
            self.detail_text.set(detail)

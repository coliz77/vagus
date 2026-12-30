"""Manual CPU curve control; no startup application or hardware polling."""
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from panel_layout import flow_widgets, wrap_labels


class CurvePanel:
    def __init__(self, parent, backend=None, on_busy=None):
        if backend is None:
            import cpu_curve
            backend = cpu_curve
        self.backend, self.on_busy = backend, on_busy
        self.window = ttk.Frame(parent, padding=12)
        self.busy, self.timer = False, None
        self.blocked = False
        self.pending = queue.Queue()
        self.record = {}
        self.cpu_name = tk.StringVar(value='正在检测处理器…')
        ttk.Label(self.window, text='CPU 电压曲线', style='Mode.TLabel').pack(anchor='w')
        ttk.Label(self.window, textvariable=self.cpu_name, wraplength=790).pack(anchor='w', pady=(3, 6))
        component = ttk.LabelFrame(self.window, text='控制组件', padding=(12, 8))
        component.pack(fill='x', pady=(0, 8))
        self.component_text = tk.StringVar(value='正在检测…')
        ttk.Label(component, textvariable=self.component_text, wraplength=770).pack(anchor='w')
        row = ttk.Frame(component)
        row.pack(fill='x', pady=(8, 0))
        self.install_button = ttk.Button(row, text='安装 / 更新组件', command=self.install)
        self.install_button.pack(side='left')
        self.read_button = ttk.Button(row, text='重新检测', command=self.read)
        self.read_button.pack(side='left', padx=8)
        self.uninstall_button = ttk.Button(row, text='卸载 PawnIO', command=self.uninstall)
        self.uninstall_button.pack(side='left')
        flow_widgets(row, (self.install_button, self.read_button, self.uninstall_button), max_columns=3)
        tuning = ttk.LabelFrame(self.window, text='全核心曲线偏移', padding=(12, 8))
        tuning.pack(fill='x')
        ttk.Label(tuning, text='负值调整各频率下的电压倾向，0 为默认曲线；单位为 CO 档位，不是毫伏。',
                  wraplength=770).pack(anchor='w')
        self.value = tk.StringVar(value='0')
        self.scale_value = tk.DoubleVar(value=0)
        edit = ttk.Frame(tuning)
        edit.pack(fill='x', pady=(6, 8))
        self.scale = ttk.Scale(edit, from_=-30, to=0, variable=self.scale_value,
                               command=lambda number: self.value.set(str(round(float(number)))))
        self.scale.pack(side='left', fill='x', expand=True, padx=(0, 16))
        self.spin = ttk.Spinbox(edit, from_=-30, to=0, increment=1, width=8,
                                textvariable=self.value, command=self.sync_scale)
        self.spin.pack(side='right')
        self.spin.bind('<FocusOut>', lambda _: self.sync_scale())
        actions = ttk.Frame(tuning)
        actions.pack(fill='x')
        self.apply_button = ttk.Button(actions, text='应用曲线', style='Accent.TButton', command=self.apply)
        self.apply_button.pack(side='left')
        self.reset_button = ttk.Button(actions, text='恢复默认 0', command=self.reset)
        self.reset_button.pack(side='left', padx=8)
        flow_widgets(actions, (self.apply_button, self.reset_button), max_columns=2)
        ttk.Label(tuning, text='数值过低可能导致程序报错或死机；本程序不在开机、插拔电源或唤醒时自动套用。',
                  style='Muted.TLabel', wraplength=770).pack(anchor='w', pady=(6, 0))
        self.last_text = tk.StringVar(value='尚无本程序的曲线请求记录。')
        ttk.Label(self.window, textvariable=self.last_text, wraplength=790).pack(anchor='w', pady=(8, 3))
        self.note = tk.StringVar(value='')
        ttk.Label(self.window, textvariable=self.note, wraplength=790,
                  style='Muted.TLabel').pack(anchor='w', pady=(2, 0))
        self.read()
        wrap_labels(self.window)

    def sync_scale(self):
        try:
            value = int(self.value.get())
            if -30 <= value <= 0:
                self.scale_value.set(value)
        except ValueError:
            pass

    def controls(self):
        locked = self.busy or self.blocked
        ready = bool(self.record.get('ready')) and not locked
        for button in (self.apply_button, self.reset_button):
            button.configure(state='normal' if ready else 'disabled')
        for widget in (self.scale, self.spin):
            widget.configure(state='normal' if self.record.get('cpu_supported') and not locked else 'disabled')
        self.read_button.configure(state='disabled' if locked else 'normal')
        installable = bool(self.record.get('installer_path'))
        self.install_button.configure(state='normal' if installable and not locked else 'disabled')
        self.uninstall_button.configure(state='normal' if installable and not locked else 'disabled')

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()

    def render(self):
        self.cpu_name.set(self.record.get('cpu_name') or '处理器状态未确认')
        self.component_text.set(self.record.get('reason') or
                                ('组件已就绪，应用时检查处理器控制器的实际响应。' if self.record.get('ready')
                                 else '请安装控制组件后重新检测。'))
        last = self.record.get('last_request')
        if last:
            value = last.get('requested', last.get('value', '未知'))
            self.last_text.set(f'上次请求：全核 CO {value}；这是操作记录，不是当前硬件曲线读数。')
        self.controls()

    def read(self):
        self.run('read', self.backend.snapshot)

    def apply(self):
        if self.busy or self.blocked or not self.record.get('ready'):
            return
        try:
            value = int(self.value.get())
            if not -30 <= value <= 0:
                raise ValueError()
        except ValueError:
            self.note.set('请输入 -30～0 的整数；0 为默认曲线。')
            return
        self.run('apply', lambda: self.backend.apply_all_core(value))

    def reset(self):
        if not self.busy and not self.blocked and self.record.get('ready'):
            self.run('reset', self.backend.reset)

    def install(self):
        def launch():
            path = self.backend.verified_installer()
            subprocess.Popen([str(path)], shell=False)
            return {'installer_launched': True}
        self.run('install', launch)

    def uninstall(self):
        if self.busy or self.blocked:
            return
        if not messagebox.askyesno('卸载 PawnIO',
                '将调用已校验的官方安装包执行卸载。CPU 曲线功能及其他依赖 PawnIO 的软件将不可用。\n\n'
                '请先关闭其他硬件监控、风扇或调校工具；共享冲突时重启后先卸载。继续？', parent=self.window):
            return
        def launch():
            path = self.backend.verified_installer()
            process = subprocess.Popen([str(path), '-uninstall'], shell=False)
            code = process.wait()
            if code not in (0, 3010):
                raise RuntimeError(f'官方卸载器退出码 {code}；请查看卸载窗口中的具体错误。')
            return {'uninstaller_returned': True, 'restart_required': code == 3010}
        self.run('uninstall', launch)

    def run(self, action, function):
        if self.busy or self.blocked:
            return
        self.busy = True
        self.controls()
        if self.on_busy:
            self.on_busy(True)
        self.note.set('正在检测…' if action == 'read' else '正在执行…')

        def work():
            result, state, error, refresh_error = None, None, None, None
            try:
                result = function()
            except Exception as exc:
                error = str(exc) or '操作未完成'
            if action == 'read':
                state = result
            else:
                try:
                    state = self.backend.snapshot()
                except Exception as exc:
                    refresh_error = str(exc) or '状态读取失败'
            self.pending.put((action, result, state, error, refresh_error))

        threading.Thread(target=work, daemon=True).start()
        self.timer = self.window.after(100, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, result, state, error, refresh_error = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(100, self.poll)
            return
        self.busy = False
        if state is not None:
            self.record = state
        elif action == 'read' and error is not None:
            self.record = {**self.record, 'ready': False, 'reason': '组件状态读取失败，请重新检测。'}
        self.render()
        if error is not None:
            self.note.set('未完成：' + error.splitlines()[0][:230])
        elif action == 'install':
            self.note.set('安装器已打开；安装完成后点击“重新检测”。')
        elif action == 'uninstall':
            self.note.set('卸载器已返回；请按其提示重启。' if (result or {}).get('restart_required') else
                          '卸载器已返回，设备安装记录仍存在，请核对卸载结果或重启。' if self.record.get('driver_installed') else
                          '卸载器已返回，当前未检测到 PawnIO 驱动服务。')
        elif action in ('apply', 'reset'):
            if (result or {}).get('status') == 'request_accepted':
                self.note.set('固件已接受曲线请求。此接口不提供当前曲线读回；稳定性与实际收益需实测。')
            else:
                self.note.set('操作已返回，请查看请求记录。')
            if action == 'reset':
                self.value.set('0')
                self.scale_value.set(0)
        else:
            self.note.set('检测只读取处理器与组件状态，不套用曲线，不自动安装或加载驱动。')
        if refresh_error:
            self.note.set(self.note.get() + ' 状态更新失败，请重新检测。')
        if self.on_busy:
            self.on_busy(False)

    def close(self):
        if not self.busy:
            if self.timer is not None:
                self.window.after_cancel(self.timer)
            self.window.destroy()


def embed(parent, on_busy=None):
    return CurvePanel(parent, on_busy=on_busy)

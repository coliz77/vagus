"""On-demand GPU diagnostics and cached battery/temporary-charge controls."""
from datetime import datetime
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from panel_layout import flow_widgets, table_scrollbars, wrap_labels

import temporary_charge


def confirm_gpu_choices(plan, parent):
    """Collect per-app consent on the Tk thread before queuing the switch."""
    choices = plan.normal_choices()
    for item in plan.items:
        if (item.get('kind') != 'app' or item.get('can_force') is not True
                or item['id'] not in choices['close_ids']):
            continue
        if messagebox.askyesno(
                '确认强制退出应用',
                f'如果正常关闭后 {item["name"]}（PID {item["pid"]}）仍占用独显，是否允许本次强制退出该应用？'
                '\n\n强制退出可能导致未保存的数据丢失。选择“否”将只尝试正常关闭。',
                default=messagebox.NO, parent=parent):
            choices['force_ids'].append(item['id'])
    return choices


class GpuPanel:
    def __init__(self, parent, backend=None, charge=None, on_busy=None, on_notice=None):
        if backend is None:
            import gpu_runtime
            backend = gpu_runtime
        self.backend = backend
        self.charge = charge or temporary_charge.Controller()
        self.on_busy = on_busy
        self.on_notice = on_notice
        self.window = ttk.Frame(parent, padding=8)
        self.busy = self.blocked = self.eco_locked = False
        self.timer = self.expiry_timer = None
        self.pending = queue.Queue()
        self.record, self.charge_record = {}, {}
        self.last_battery = {}
        self.auto_attempted = None
        self.loaded = False
        gpu = ttk.LabelFrame(self.window, text='Windows 独显开关', padding=10)
        gpu.pack(fill='both', expand=True)
        self.state = tk.StringVar(value='正在等待设备状态…')
        ttk.Label(gpu, textvariable=self.state, wraplength=780).pack(anchor='w')
        self.routes = tk.StringVar(value='仅标准模式支持 Windows 独显开关；启动模式在常用页切换。')
        ttk.Label(gpu, textvariable=self.routes, wraplength=780, style='Muted.TLabel').pack(anchor='w', pady=(3, 5))
        process_table = ttk.Frame(gpu)
        process_table.pack(fill='x')
        self.processes = ttk.Treeview(process_table, columns=('pid', 'name', 'memory'), show='headings', height=4)
        for key, label, width in [('pid', 'PID', 58), ('name', '独显占用程序', 230), ('memory', '显存 + 共享', 120)]:
            self.processes.heading(key, text=label)
            self.processes.column(key, width=width, minwidth=60, stretch=key == 'name')
        table_scrollbars(process_table, self.processes)
        buttons = ttk.Frame(gpu)
        buttons.pack(fill='x', pady=(7, 3))
        self.read_button = ttk.Button(buttons, text='刷新状态', command=self.read)
        self.read_button.pack(side='left')
        self.off_button = ttk.Button(buttons, text='关闭独显', command=self.switch_off, style='Accent.TButton')
        self.off_button.pack(side='left', padx=6)
        self.restore_button = ttk.Button(buttons, text='恢复独显', command=self.restore_gpu)
        self.restore_button.pack(side='left')
        self.gpio_cut_button = ttk.Button(buttons, text='GPIO 关电', command=self.cut_gpio_only)
        self.gpio_cut_button.pack(side='left', padx=6)
        self.service_button = ttk.Button(buttons, text='恢复 NVIDIA 服务', command=self.restore_services)
        self.service_button.pack(side='left')
        flow_widgets(buttons, (self.off_button, self.restore_button, self.service_button, self.gpio_cut_button, self.read_button),
                     minimum=85, max_columns=4)
        ttk.Label(gpu, text='GPIO 关电：仅用于独显驱动已停用、睡眠或休眠唤醒后 GPIO 又上电的情况。',
                  wraplength=780, style='Muted.TLabel').pack(anchor='w', pady=(2, 4))
        self.gpu_note = tk.StringVar(value='占用按需读取，不自动结束程序。内屏由独显输出、状态未知或 Eco 期间禁止停用。')
        ttk.Label(gpu, textvariable=self.gpu_note, wraplength=780, style='Muted.TLabel').pack(anchor='w')
        battery = ttk.LabelFrame(self.window, text='电池与临时充满', padding=10)
        battery.pack(fill='x', pady=(8, 0))
        self.health = tk.StringVar(value='容量与健康度来自现有电池读数；健康度不等于续航实测。')
        ttk.Label(battery, textvariable=self.health, wraplength=780).pack(anchor='w')
        self.charge_status = tk.StringVar(value='临时充满会先备份原上限，结束后自动恢复。')
        ttk.Label(battery, textvariable=self.charge_status, wraplength=780).pack(anchor='w', pady=(4, 0))
        row = ttk.Frame(battery)
        row.pack(fill='x', pady=(7, 0))
        self.charge_read_button = ttk.Button(row, text='刷新上限', command=self.read_charge)
        self.charge_read_button.pack(side='left')
        self.full_button = ttk.Button(row, text='临时充满', command=self.begin_charge)
        self.full_button.pack(side='left', padx=6)
        self.finish_button = ttk.Button(row, text='结束并恢复原上限', command=self.finish_charge)
        self.finish_button.pack(side='left')
        flow_widgets(row, (self.full_button, self.finish_button, self.charge_read_button),
                     minimum=120, max_columns=3)
        ttk.Label(battery, text='充满停止充电、12 小时到期或退出时恢复原上限；托盘中继续有效。异常退出后下次打开继续恢复。',
                  wraplength=780, style='Muted.TLabel').pack(anchor='w', pady=(5, 0))
        self.note = tk.StringVar(value='进入页面只读取；所有控制均需主动操作。')
        ttk.Label(self.window, textvariable=self.note, wraplength=790, style='Muted.TLabel').pack(anchor='w', pady=(6, 0))
        try:
            self.charge_record['token'] = self.charge.token()
        except Exception as exc:
            self.charge_status.set(str(exc))
        self.render_charge()
        self.controls()
        wrap_labels(self.window)

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()

    def set_eco_locked(self, value):
        self.eco_locked = bool(value)
        self.controls()

    def controls(self):
        locked = self.busy or self.blocked
        for button in (self.off_button, self.restore_button, self.gpio_cut_button, self.service_button):
            button.configure(state='disabled' if locked or self.eco_locked else 'normal')
        if self.record.get('cut_supported') is not True:
            self.gpio_cut_button.configure(state='disabled')
        if not self.record.get('can_restore'):
            self.restore_button.configure(state='disabled')
        if self.record.get('action') not in ('cut', 'release', 'disable'):
            self.off_button.configure(state='disabled')
        self.off_button.configure(text={'cut': '关闭独显', 'release': '释放占用'}.get(
            self.record.get('action'), '停用独显'))
        for button in (self.read_button, self.charge_read_button):
            button.configure(state='disabled' if locked else 'normal')
        token = self.charge_record.get('token') or {}
        active = token.get('status') in ('pending', 'active', 'restoring')
        # begin() obtains and saves the real original limit before writing.
        # Unknown limits therefore need no separate "read" click first.
        percent = self.charge_record.get('percent')
        ready = percent is None or (type(percent) is int and percent < 100)
        self.full_button.configure(state='normal' if ready and not active and not locked else 'disabled')
        self.finish_button.configure(state='normal' if active and not locked else 'disabled')

    def render(self):
        state = {'enabled': '独显驱动已启用', 'disabled': '独显驱动已停用（错误码 22）',
                 'missing': '独显未枚举；若启用了启动 Eco，请在常用页切换到标准模式并重启',
                 'error': '独显驱动异常', 'unknown': '独显状态未确认'}
        self.state.set(state.get(self.record.get('nvidia_state'), '独显状态未确认'))
        paths = (self.record.get('display') or {}).get('paths') or []
        active = [p for p in paths if p.get('active')]
        routes = []
        for path in active:
            adapter = str(path.get('adapter_device_path') or '').upper()
            vendor = 'NVIDIA' if 'VEN_10DE&' in adapter else 'AMD' if 'VEN_1002&' in adapter else '未确认'
            label = path.get('name') or path.get('source') or '显示器'
            text = f'{label} → {vendor}'
            if text not in routes:
                routes.append(text)
        self.routes.set('当前输出：' + ('；'.join(routes) if routes else '未取得完整显示归属'))
        self.processes.delete(*self.processes.get_children())
        activity = self.record.get('activity') or {}
        system_display = {row['pid']: row for row in self.record.get('system_display_processes') or []
                          if isinstance(row, dict) and type(row.get('pid')) is int
                          and row.get('identity_confirmed') is True and row.get('system_display_context') is True}
        for row in activity.get('processes') or []:
            size = ((row.get('dedicated_bytes') or 0) + (row.get('shared_bytes') or 0)) / 1048576
            name = 'System（系统/驱动内存，不单独阻止停用）' if row.get('pid') == 4 else row.get('name') or '名称不可读'
            if row.get('pid') in system_display:
                name = str(system_display[row['pid']].get('name') or '系统显示进程') + '（由 Windows 处理）'
            self.processes.insert('', 'end', values=(row.get('pid'), name, f'{size:.1f} MiB'))
        reasons = (self.record.get('reasons') or {}).get('disable') or []
        if self.record.get('cut_driver_reason'):
            self.gpu_note.set((self.record.get('facts') or {}).get('recovery_reason')
                              or self.record['cut_driver_reason'])
        elif activity.get('known') is not True:
            self.gpu_note.set('GPU 占用未确认；不能据此停用独显。' + (' ' + '；'.join(reasons[:2]) if reasons else ''))
        elif reasons:
            self.gpu_note.set('暂不能停用：' + '；'.join(reasons[:3]))
        elif system_display or self.record.get('system_gpu_processes'):
            self.gpu_note.set('仅剩已确认的系统显示或驱动上下文；关闭独显时由 Windows 处理，不强制结束系统进程。')
        else:
            self.gpu_note.set('内存计数未见占用；这不证明没有 GPU 句柄。停用仅限本次 Windows 会话，不保证断电。')
        self.render_charge()
        self.controls()

    def render_charge(self):
        token = self.charge_record.get('token') or {}
        percent = self.charge_record.get('percent')
        prefix = f'当前充电上限 {percent}%。' if type(percent) is int else ''
        status = token.get('status')
        if status in ('pending', 'active', 'restoring'):
            until = datetime.fromtimestamp(token['expires_at']).strftime('%m-%d %H:%M')
            self.charge_status.set(prefix + f'临时任务：恢复到 {token["original"]}%，最晚 {until}。')
            self.schedule_expiry()
        elif status == 'conflict':
            self.charge_status.set(prefix + '检测到外部修改，已保留当前值并结束自动恢复。')
        elif status == 'restored':
            self.charge_status.set(prefix + f'临时任务已结束，恢复记录：{token["original"]}%。')
        elif prefix:
            self.charge_status.set(prefix)

    def schedule_expiry(self):
        import time
        if self.expiry_timer is not None:
            self.window.after_cancel(self.expiry_timer)
        token = self.charge_record.get('token') or {}
        remaining = max(0, token.get('expires_at', 0) - time.time())
        # One deadline timer, not an additional battery/hardware poll.
        self.expiry_timer = self.window.after(min(86400000, max(1, int(remaining * 1000))), self.expire)

    def expire(self):
        self.expiry_timer = None
        self.check_battery(self.last_battery)
        token = self.charge_record.get('token') or {}
        if not self.busy and token.get('id') != self.auto_attempted and self.blocked:
            self.expiry_timer = self.window.after(1000, self.expire)

    def check_battery(self, record):
        self.last_battery = record or {}
        battery = self.last_battery
        values = []
        for key, label in [('remaining_capacity_mwh', '剩余'), ('max_capacity_mwh', '满充'), ('design_capacity_mwh', '设计')]:
            value = battery.get(key)
            if type(value) in (int, float) and value > 0:
                values.append(f'{label} {value / 1000:.1f} Wh')
        if type(battery.get('health_percent')) in (int, float):
            values.append(f'健康度 {battery["health_percent"]:.1f}%')
        if battery.get('cycle_count') is not None:
            values.append(f'循环 {battery["cycle_count"]}')
        if values:
            text = ' · '.join(values)
            if self.health.get() != text:
                self.health.set(text)
        token = self.charge_record.get('token') or {}
        if (not self.busy and not self.blocked and token.get('id') != self.auto_attempted
                and temporary_charge.due(token, battery)):
            self.auto_attempted = token.get('id')
            self.run('finish', lambda: self.charge.finish(token.get('id')))

    def read(self, preserve_edits=False):
        self.loaded = True
        self.run('read', self.backend.snapshot)

    def read_charge(self):
        self.run('charge_read', self.charge.snapshot)

    def switch_off(self):
        if self.busy or self.blocked or self.eco_locked:
            return
        import gpu_switch
        self.run('gpu_prepare_off', lambda: gpu_switch.prepare_off(self.backend))

    def confirm_off(self, plan):
        import ntpath
        queued = False
        try:
            app_lines, service_lines = [], []
            for item in plan.targets:
                if item.get('kind') in ('unknown', 'protected', 'self_ui'):
                    messagebox.showwarning('暂时无法关闭独显', item['name'] + '：' + item['reason'],
                                           parent=self.window)
                    return
                raw = str(item.get('path') or item.get('name') or '应用')
                exe_part, bracket, tag = raw.partition(' [')
                short_name = ntpath.basename(exe_part.strip()) or raw
                entry = f'• {short_name}（PID {item["pid"]}）' + (f'  [{tag}' if bracket else '')
                if bracket:
                    service_lines.append(entry)
                else:
                    app_lines.append(entry)
            sections = list(getattr(plan, 'warnings', []))
            if app_lines:
                sections.append('将请求退出的应用（请先保存未保存内容）：\n' + '\n'.join(app_lines[:10])
                                + (f'\n…等共 {len(app_lines)} 项' if len(app_lines) > 10 else ''))
            if service_lines:
                sections.append('将自动暂停或刷新的后台组件（恢复独显时自动还原）：\n' + '\n'.join(service_lines[:8]))
            prompt = '\n\n'.join(sections)
            verb = {'disable': '停用独显驱动', 'release': '释放占用'}.get(plan.action, '关闭独显')
            accepted = not prompt or messagebox.askyesno(
                verb,
                prompt + f'\n\n确认继续{verb}？',
                parent=self.window)
            if accepted:
                choices = confirm_gpu_choices(plan, self.window)
                if not (self.busy or self.blocked or self.eco_locked):
                    self.switch_plan = plan
                    self.run('gpu_switch_off', lambda: plan.execute(acknowledged=True, choices=choices))
                    queued = True
        finally:
            if not queued:
                plan.close()

    def restore_gpu(self):
        if self.busy or self.blocked or self.eco_locked:
            return
        import gpu_switch
        self.run('gpu_switch_restore', lambda: gpu_switch.restore(self.backend))

    def cut_gpio_only(self):
        if self.busy or self.blocked or self.eco_locked or self.record.get('cut_supported') is not True:
            return
        import gpu_power
        self.run('gpu_gpio_cut', gpu_power.cut_gpio_only)

    def restore_services(self):
        if self.busy or self.blocked or self.eco_locked:
            return
        import gpu_switch
        self.run('gpu_services_restore', lambda: gpu_switch.restore_services(self.backend))

    def begin_charge(self):
        self.run('charge_begin', lambda: self.charge.begin(12))

    def finish_charge(self):
        token_id = (self.charge_record.get('token') or {}).get('id')
        self.run('finish', lambda: self.charge.finish(token_id))

    def run(self, action, function):
        if self.busy or self.blocked:
            return
        self.busy = True
        self.controls()
        if self.on_busy:
            self.on_busy(True)
        self.note.set('正在关闭独显…' if action == 'gpu_switch_off' else
                      '正在恢复独显及 NVIDIA 服务…' if action == 'gpu_switch_restore' else
                      '正在检查并恢复 NVIDIA 服务和 FrameView SDK…' if action == 'gpu_services_restore' else
                      '正在执行 GPIO 关电…' if action == 'gpu_gpio_cut' else '正在读取…')

        def work():
            result, error, readback = None, None, None
            try:
                result = function()
            except Exception as exc:
                error = str(exc).splitlines()[0][:240]
            try:
                if action == 'gpu_prepare_off':
                    readback = getattr(result, 'record', None) or self.backend.snapshot()
                elif action.startswith('gpu_'):
                    readback = self.backend.snapshot()
                elif action != 'read':
                    readback = self.charge.snapshot()
            except Exception:
                pass
            self.pending.put((action, result, error, readback))
        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception as exc:
            self.pending.put((action, None, str(exc), None))
        self.timer = self.window.after(80, self.poll)

    def poll(self):
        self.timer = None
        try:
            action, result, error, readback = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self.poll)
            return
        self.busy = False
        if action == 'gpu_switch_off':
            plan = getattr(self, 'switch_plan', None)
            if plan is not None:
                plan.close()
                self.switch_plan = None
        if action == 'read':
            self.record = result or {'nvidia_state': 'unknown'}
        elif action.startswith('gpu_'):
            self.record = readback or {}
        else:
            updated = readback if isinstance(readback, dict) else result
            if isinstance(updated, dict):
                self.charge_record = updated
        if action in ('gpu_switch_off', 'gpu_switch_restore', 'gpu_services_restore') and not error and (result or {}).get('success') is False:
            error = (result or {}).get('summary') or '独显状态尚未达到目标。'
        try:
            self.render()
            self.note.set('未完成：' + error if error else
                          {'release': '已释放所选占用。', 'disable': '独显驱动已停用，不保证物理断电。'}.get(
                              (result or {}).get('action'), '独显已关闭。') if action == 'gpu_switch_off' else
                          (result or {}).get('summary', '独显及 NVIDIA 服务已恢复。') if action in ('gpu_switch_restore', 'gpu_services_restore') else
                          'GPIO 关电完成，独显驱动保持停用。' if action == 'gpu_gpio_cut' else
                          '状态已更新。')
            if self.on_notice and action in ('gpu_switch_off', 'gpu_switch_restore', 'gpu_services_restore', 'gpu_gpio_cut'):
                self.on_notice(self.note.get())
        finally:
            if self.on_busy:
                self.on_busy(False)
        if action == 'gpu_prepare_off' and result is not None:
            if error:
                result.close()
            else:
                self.confirm_off(result)
        elif error and action in ('gpu_switch_off', 'gpu_switch_restore', 'gpu_services_restore', 'gpu_gpio_cut'):
            messagebox.showerror('独显操作未完成', error, parent=self.window)

    def close(self):
        if self.busy:
            return
        plan = getattr(self, 'switch_plan', None)
        if plan is not None:
            plan.close()
            self.switch_plan = None
        for timer in (self.timer, self.expiry_timer):
            if timer is not None:
                self.window.after_cancel(timer)
        self.window.destroy()

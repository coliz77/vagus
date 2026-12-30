"""Lightweight RAM release (booster) and user-session background process cleanup.

No heavy Windows service disabling table here — service recovery for NVIDIA /
FrameView stays as a single button on the GPU card.
"""
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import background_cleanup as processes
import memory_booster as booster
from panel_layout import table_scrollbars, wrap_labels


class CleanupPanel:
    def __init__(self, parent, embedded=False, on_busy=None, booster_backend=None, process_backend=None):
        self.embedded, self.on_busy = embedded, on_busy
        self.booster = booster_backend or booster
        self.processes = process_backend or processes
        self.window = ttk.Frame(parent) if embedded else tk.Toplevel(parent)
        if not embedded:
            self.window.title('加速与内存释放')
            self.window.geometry('580x560')
            self.window.minsize(460, 420)
            self.window.transient(parent)
            self.window.grab_set()
            self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.pending, self.busy, self.timer = queue.Queue(), False, None
        self.blocked = False
        self.process_rows = []
        self.process_selected = set()
        self.ram_state = {'available': False, 'total_mb': 0, 'used_mb': 0, 'available_mb': 0, 'percent': 0}

        frame = ttk.Frame(self.window, padding=8 if embedded else 12)
        frame.pack(fill='both', expand=True)

        # ---- Card 1: Memory release / boost ----
        mem_box = ttk.LabelFrame(frame, text='内存释放（无损整理）', padding=(10, 8))
        mem_box.pack(fill='x', pady=(0, 8))
        top_row = ttk.Frame(mem_box)
        top_row.pack(fill='x')
        self.ram_title = tk.StringVar(value='内存读取中…')
        ttk.Label(top_row, textvariable=self.ram_title, style='Mode.TLabel').pack(side='left')
        self.ram_sub = tk.StringVar(value='')
        ttk.Label(top_row, textvariable=self.ram_sub, style='Muted.TLabel').pack(side='right')
        self.ram_bar = tk.Canvas(mem_box, height=12, highlightthickness=0, borderwidth=0)
        self.ram_bar.pack(fill='x', pady=(6, 8))
        self.ram_bar.bind('<Configure>', lambda *_: self._draw_ram_bar())

        mode_row = ttk.Frame(mem_box)
        mode_row.pack(fill='x', pady=(0, 6))
        self.boost_mode = tk.StringVar(value='standard')
        self.std_radio = ttk.Radiobutton(mode_row, text='标准释放（保留前台，推荐）',
                                         variable=self.boost_mode, value='standard')
        self.std_radio.pack(side='left', padx=(0, 12))
        self.deep_radio = ttk.Radiobutton(mode_row, text='深度释放（含系统备用缓存）',
                                          variable=self.boost_mode, value='deep')
        self.deep_radio.pack(side='left')

        btn_row = ttk.Frame(mem_box)
        btn_row.pack(fill='x')
        self.boost_button = ttk.Button(btn_row, text='一键释放内存', style='Accent.TButton',
                                       command=self.release_memory)
        self.boost_button.pack(side='left', padx=(0, 6))
        self.refresh_mem_button = ttk.Button(btn_row, text='刷新内存', command=self.refresh_ram)
        self.refresh_mem_button.pack(side='left')
        self.boost_note = tk.StringVar(value='只整理闲置工作集与低优先级缓存，不杀前台游戏或软件。')
        ttk.Label(mem_box, textvariable=self.boost_note, style='Muted.TLabel').pack(anchor='w', pady=(6, 0))

        # ---- Card 2: User-session background process cleanup ----
        proc_box = ttk.LabelFrame(frame, text='后台进程清理（仅当前用户会话）', padding=(10, 8))
        proc_box.pack(fill='both', expand=True)
        table_wrap = ttk.Frame(proc_box)
        table_wrap.pack(fill='both', expand=True, pady=(0, 6))
        self.process_tree = ttk.Treeview(
            table_wrap, columns=('sel', 'category', 'name', 'pid', 'mem', 'note'),
            show='headings', height=8, selectmode='none')
        for key, label, width, anchor in (
            ('sel', '选', 30, 'center'),
            ('category', '类别', 66, 'w'),
            ('name', '进程', 155, 'w'),
            ('pid', 'PID', 52, 'center'),
            ('mem', '内存', 68, 'e'),
            ('note', '状态', 96, 'w'),
        ):
            self.process_tree.heading(key, text=label)
            self.process_tree.column(key, width=width, minwidth=28, anchor=anchor,
                                     stretch=key == 'name')
        table_scrollbars(table_wrap, self.process_tree)
        self.process_tree.bind('<Button-1>', self._toggle_process)
        self._apply_tree_tags()

        self.show_other = tk.BooleanVar(value=False)
        self.show_other_check = ttk.Checkbutton(
            proc_box, text='显示其它无窗口后台进程（仅手动选择）',
            variable=self.show_other, command=self._fill_processes)
        self.show_other_check.pack(anchor='w', pady=(0, 5))

        row = ttk.Frame(proc_box)
        row.pack(fill='x')
        self.process_buttons = []
        for label, command in (('扫描后台进程', self.refresh),
                               ('清理推荐项', lambda: self.clean_processes(True)),
                               ('结束选中', lambda: self.clean_processes(False))):
            button = ttk.Button(row, text=label, command=command)
            button.pack(side='left', padx=(0, 6))
            self.process_buttons.append(button)

        self.note = tk.StringVar(value='点击“一键释放内存”立即整理；后台进程按需扫描清理。')
        ttk.Label(frame, textvariable=self.note, style='Muted.TLabel').pack(anchor='w', pady=(6, 0))
        if not embedded:
            ttk.Button(frame, text='关闭', command=self.close).pack(anchor='e', pady=(6, 0))
        wrap_labels(frame)
        self._run('scan', lambda: None, '正在读取内存与扫描后台进程…')

    def _apply_tree_tags(self, palette=None):
        if palette is not None:
            accent, muted = palette['accent'], palette['text_muted']
        else:
            style = ttk.Style(self.window)
            accent = style.lookup('Selected.Nav.TButton', 'foreground') or '#0071E3'
            muted = style.lookup('Muted.TLabel', 'foreground') or '#515154'
        self.process_tree.tag_configure('recommended', foreground=accent)
        self.process_tree.tag_configure('muted', foreground=muted)

    def sync_theme(self, palette):
        self._apply_tree_tags(palette)
        self._draw_ram_bar(palette)

    def _draw_ram_bar(self, palette=None):
        if palette is None:
            style = ttk.Style(self.window)
            bg = style.lookup('TFrame', 'background') or '#F5F5F7'
            trough = style.lookup('PillBar.TFrame', 'background') or '#EBEBF0'
            accent = style.lookup('Selected.Nav.TButton', 'foreground') or '#0071E3'
            warn, danger = '#B25E09', '#C9190B'
        else:
            bg = palette['bg_window']
            trough = palette['bg_subtle']
            accent = palette['accent']
            warn, danger = palette['warn'], palette['danger']
        canvas = self.ram_bar
        canvas.configure(background=bg)
        canvas.delete('all')
        w = max(80, canvas.winfo_width())
        h = max(8, canvas.winfo_height())
        r = h // 2
        pct = max(0, min(100, int(self.ram_state.get('percent') or 0)))
        fill = danger if pct >= 85 else warn if pct >= 70 else accent
        canvas.create_rectangle(0, 0, w, h, fill=trough, outline='', width=0)
        fw = int(w * pct / 100)
        if fw > 0:
            canvas.create_rectangle(0, 0, max(r, fw), h, fill=fill, outline='', width=0)

    def _render_ram(self, state):
        if not state or not state.get('available'):
            self.ram_title.set('内存状态暂不可用')
            self.ram_sub.set('')
            return
        self.ram_state = state
        used_gb = state['used_mb'] / 1024
        total_gb = state['total_mb'] / 1024
        avail_gb = state['available_mb'] / 1024
        self.ram_title.set(f"已用 {state['percent']}% · {used_gb:.1f} / {total_gb:.1f} GB")
        self.ram_sub.set(f'可用 {avail_gb:.1f} GB')
        self._draw_ram_bar()

    def controls(self):
        locked = self.busy or self.blocked
        for widget in (self.boost_button, self.refresh_mem_button, self.std_radio,
                       self.deep_radio, self.show_other_check, *self.process_buttons):
            widget.configure(state='disabled' if locked else 'normal')

    def set_blocked(self, value):
        self.blocked = bool(value)
        self.controls()

    def set_busy(self, value):
        changed = self.busy != bool(value)
        self.busy = bool(value)
        self.controls()
        if changed and self.on_busy:
            self.on_busy(self.busy)

    def _run(self, action, task, message):
        if self.busy or self.blocked:
            return
        self.set_busy(True)
        self.note.set(message)

        def work():
            result, ram, proc_state, error = None, None, None, None
            try:
                result = task()
            except Exception as exc:
                error = str(exc)
            try:
                ram = self.booster.memory_status()
            except Exception:
                ram = None
            if action in ('scan', 'clean'):
                try:
                    proc_state = self.processes.scan()
                except Exception as exc:
                    error = (error + '；' if error else '') + '扫描失败：' + str(exc)
            self.pending.put((action, result, ram, proc_state, error))

        threading.Thread(target=work, name='SO6110Boost', daemon=True).start()
        self.timer = self.window.after(80, self._poll)

    def _poll(self):
        self.timer = None
        try:
            action, result, ram, proc_state, error = self.pending.get_nowait()
        except queue.Empty:
            self.timer = self.window.after(80, self._poll)
            return
        if ram:
            self._render_ram(ram)
        if proc_state is not None:
            self.process_rows = proc_state.get('processes') or []
            self.process_selected &= {row['pid'] for row in self.process_rows}
            self._fill_processes()
        self.set_busy(False)
        if error:
            self.note.set('未完成：' + error)
            if action == 'boost':
                self.boost_note.set('未完成：' + error)
        elif action == 'boost' and isinstance(result, dict):
            self.boost_note.set(result.get('summary') or '内存释放完成。')
            self.note.set(result.get('summary') or '内存释放完成。')
        elif action == 'clean' and isinstance(result, dict):
            self.note.set(result.get('summary') or '清理完成。')
        elif action == 'scan':
            rec = sum(1 for row in self.process_rows if row.get('recommended'))
            total = sum(1 for row in self.process_rows if row.get('category') != '其它')
            self.note.set(f'扫描完成：{total} 个可识别后台进程（推荐清理 {rec} 个）。'
                          if total or rec else '当前很干净，未发现推荐清理的后台进程。')
        else:
            self.note.set('')

    def _fill_processes(self):
        tree = self.process_tree
        tree.delete(*tree.get_children())
        for row in self.process_rows:
            if row.get('category') == '其它' and not self.show_other.get():
                continue
            pid = row['pid']
            mem = row.get('memory_mb')
            mem_text = f'{mem:.0f} MB' if isinstance(mem, (int, float)) else '—'
            tree.insert('', 'end', iid=str(pid), values=(
                '☑' if pid in self.process_selected else '☐',
                row.get('category', '其它'),
                row.get('name', ''),
                pid,
                mem_text,
                row.get('note', ''),
            ), tags=('recommended',) if row.get('recommended') else ('muted',) if row.get('visible') else ())

    def _toggle_process(self, event):
        if self.process_tree.identify_column(event.x) != '#1':
            return
        item = self.process_tree.identify_row(event.y)
        if not item:
            return
        key = int(item)
        self.process_selected.symmetric_difference_update({key})
        values = list(self.process_tree.item(item, 'values'))
        values[0] = '☑' if key in self.process_selected else '☐'
        self.process_tree.item(item, values=values)

    def refresh_ram(self):
        self._run('ram', lambda: None, '正在读取内存状态…')

    def read(self, preserve_edits=False):
        self.refresh_ram()

    def refresh(self):
        self._run('scan', lambda: None, '正在扫描后台进程…')

    def release_memory(self):
        mode = self.boost_mode.get()
        self._run('boost', lambda: self.booster.release_memory(mode=mode),
                  '正在释放内存并整理工作集…')

    def clean_processes(self, recommended):
        if self.busy or self.blocked:
            return
        rows = ([row for row in self.process_rows if row.get('recommended')] if recommended else
                [row for row in self.process_rows if row['pid'] in self.process_selected])
        if not rows:
            self.note.set('没有可清理的进程；可先点击“扫描后台进程”。')
            return
        names = '\n'.join(f'{row["name"]} (PID {row["pid"]}, {row.get("memory_mb", 0):.0f} MB)'
                          for row in rows[:12])
        if len(rows) > 12:
            names += f'\n…共 {len(rows)} 个'
        if not messagebox.askyesno(
                '清理后台进程', '将结束以下后台进程：\n' + names + '\n\n继续？',
                parent=self.window):
            return
        self._run('clean', lambda: self.processes.stop(rows), '正在结束选中进程…')

    def close(self):
        if self.busy:
            self.note.set('正在完成操作，请稍候。')
            return
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        if not self.embedded:
            self.window.grab_release()
        self.window.destroy()


def embed(parent, on_busy=None):
    return CleanupPanel(parent, embedded=True, on_busy=on_busy)


def show(parent):
    return CleanupPanel(parent)

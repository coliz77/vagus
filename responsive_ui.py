"""Smooth scrolling pages; coalesced resize updates and natural wheel routing."""
import tkinter as tk
from tkinter import ttk


class ScrollPage(ttk.Frame):
    def __init__(self, parent, padding=8):
        super().__init__(parent)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        bg = ttk.Style(self).lookup('TFrame', 'background') or '#F5F5F7'
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                background=bg, width=1, height=1)
        self.canvas.grid(row=0, column=0, sticky='nsew')
        self.scrollbar = ttk.Scrollbar(self, orient='vertical', command=self.canvas.yview)
        self.scrollbar.grid(row=0, column=1, sticky='ns')
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.content = ttk.Frame(self.canvas, padding=padding)
        self.item = self.canvas.create_window(0, 0, anchor='nw', window=self.content)
        self._item_width = None
        self._item_height = None
        self._region_size = None
        self._pending_width = None
        self._resize_timer = None
        self._region_timer = None
        self.canvas.bind('<Configure>', self._on_canvas_configure)
        self.content.bind('<Configure>', self._schedule_region)
        self._focus_timer = None
        top = self.winfo_toplevel()
        self._bindings = []
        for event, callback in (('<MouseWheel>', self._wheel), ('<FocusIn>', self._focus)):
            self._bindings.append((event, top.bind(event, callback, add='+')))
        self.bind('<Destroy>', self._destroy, add='+')

    def sync_background(self, color=None):
        bg = color or ttk.Style(self).lookup('TFrame', 'background') or '#F5F5F7'
        self.canvas.configure(background=bg)

    def _contains(self, widget):
        return str(widget).startswith(str(self.content) + '.') or widget is self.content

    def _on_canvas_configure(self, event):
        width = max(1, event.width)
        if width != self._item_width:
            self._pending_width = width
            if self._resize_timer is None:
                self._resize_timer = self.after(16, self._flush_width)
        self._schedule_region()

    def _flush_width(self):
        self._resize_timer = None
        if not self.winfo_exists() or self._pending_width is None:
            return
        width = self._pending_width
        if width != self._item_width:
            self._item_width = width
            self.canvas.itemconfigure(self.item, width=width)
        self._region()

    def _schedule_region(self, _event=None):
        if self._region_timer is None and self.winfo_exists():
            self._region_timer = self.after(20, self._region)

    def _region(self):
        self._region_timer = None
        if not self.winfo_exists():
            return
        view_h = self.canvas.winfo_height()
        req_h = self.content.winfo_reqheight()
        height = max(req_h, view_h)
        if height != self._item_height:
            self._item_height = height
            self.canvas.itemconfigure(self.item, height=height)
        region = (0, 0, max(1, self.canvas.winfo_width()), height)
        if region != self._region_size:
            self._region_size = region
            self.canvas.configure(scrollregion=region)
        if req_h <= view_h:
            if self.scrollbar.winfo_manager():
                self.scrollbar.grid_remove()
            if self.canvas.yview()[0] != 0:
                self.canvas.yview_moveto(0)
        elif not self.scrollbar.winfo_manager():
            self.scrollbar.grid()

    def _wheel(self, event):
        if not self._contains(event.widget) or not self.winfo_viewable():
            return
        if not isinstance(event.widget, tk.Misc):
            return
        # Nested tables/text retain their own wheel; closed comboboxes and
        # scales scroll the page instead of accidentally changing a setting.
        cls = event.widget.winfo_class()
        if cls in ('Treeview', 'Listbox', 'Text'):
            return
        if self.content.winfo_reqheight() <= self.canvas.winfo_height():
            return
        delta = int(event.delta / 120) if abs(event.delta) >= 120 else (1 if event.delta > 0 else -1)
        self.canvas.yview_scroll(-delta * 3, 'units')
        return 'break'

    def _focus(self, event):
        if not self._contains(event.widget) or not self.winfo_viewable():
            return
        if self._focus_timer is not None:
            self.after_cancel(self._focus_timer)
        self._focus_timer = self.after(100, self._reveal_focus, event.widget)

    def _reveal_focus(self, widget):
        self._focus_timer = None
        if self.winfo_viewable() and self.focus_get() is widget:
            self.reveal(widget)

    def reveal(self, widget):
        if not self.winfo_exists() or not widget.winfo_exists():
            return
        top = widget.winfo_rooty() - self.content.winfo_rooty()
        bottom = top + widget.winfo_height()
        view_top = self.canvas.canvasy(0)
        view_bottom = view_top + self.canvas.winfo_height()
        height = max(1, self.content.winfo_height())
        if top < view_top:
            self.canvas.yview_moveto(max(0, top - 8) / height)
        elif bottom > view_bottom:
            self.canvas.yview_moveto(max(0, bottom + 8 - self.canvas.winfo_height()) / height)

    def _destroy(self, event):
        if event.widget is self:
            for attr in ('_focus_timer', '_resize_timer', '_region_timer'):
                timer = getattr(self, attr, None)
                if timer is not None:
                    try:
                        self.after_cancel(timer)
                    except tk.TclError:
                        pass
                    setattr(self, attr, None)
            for sequence, binding in self._bindings:
                try:
                    self.winfo_toplevel().unbind(sequence, binding)
                except tk.TclError:
                    pass


class Disclosure(ttk.Frame):
    """A one-click collapsible drawer; optional lazy callback runs on first open."""
    def __init__(self, parent, text, *, opened=False, on_open=None):
        super().__init__(parent)
        self.text, self.opened = text, bool(opened)
        self.on_open = on_open
        self._did_open = bool(opened)
        self.button = ttk.Button(self, command=self.toggle, style='Quiet.TButton')
        self.button.pack(fill='x')
        self.body = ttk.Frame(self, padding=(6, 4))
        self._render()

    def set_open(self, opened):
        opened = bool(opened)
        if opened != self.opened:
            self.opened = opened
            if self.opened and not self._did_open:
                self._did_open = True
                if self.on_open:
                    self.on_open(self.body)
            self._render()

    def toggle(self):
        self.set_open(not self.opened)

    def set_text(self, text):
        if text != self.text:
            self.text = text
            self.button.configure(text=('▾  ' if self.opened else '▸  ') + self.text)

    def _render(self):
        self.button.configure(text=('▾  ' if self.opened else '▸  ') + self.text)
        if self.opened:
            self.body.pack(fill='x')
        else:
            self.body.pack_forget()

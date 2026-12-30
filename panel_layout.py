"""Event-driven layout helpers with strong debouncing to prevent resize jitter."""
from tkinter import ttk
from types import SimpleNamespace


def bind_width(container, callback, delay_ms=65):
    """Coalesce resize events; only fire when width actually changes."""
    state = {'timer': None, 'width': None, 'delivered': None}

    def flush():
        state['timer'] = None
        if not container.winfo_exists():
            return
        if state['width'] != state['delivered']:
            state['delivered'] = state['width']
            callback(SimpleNamespace(widget=container, width=state['width'], height=container.winfo_height()))

    def resize(event):
        if event.widget is not container or event.width < 40 or event.width == state['width']:
            return
        state['width'] = event.width
        if state['timer'] is not None:
            container.after_cancel(state['timer'])
        state['timer'] = container.after(delay_ms, flush)

    def destroy(event):
        if event.widget is container and state['timer'] is not None:
            container.after_cancel(state['timer'])
            state['timer'] = None

    container.bind('<Configure>', resize, add='+')
    container.bind('<Destroy>', destroy, add='+')
    return resize


def wrap_labels(container, minimum=140):
    """Wrap labels from viewport width with hysteresis to avoid height oscillation."""
    state = {'width': None, 'labels': []}

    def resize(event=None):
        width = event.width if event is not None else container.winfo_width()
        if event is None and width < 40:
            width = 480
        if width < 40:
            return
        # Hysteresis: ignore tiny < 8px width jitter during smooth dragging.
        if event is not None and state['width'] is not None and abs(state['width'] - width) < 8:
            return
        state['width'] = width
        if event is None:
            state['labels'].clear()
            stack = [(container, 0)]
            while stack:
                parent, depth = stack.pop()
                for widget in parent.winfo_children():
                    stack.append((widget, depth + 1))
                    if isinstance(widget, ttk.Label) and not hasattr(parent, '_field_layout'):
                        text = str(widget.cget('text'))
                        if int(widget.cget('wraplength') or 0) or len(text) > 22 or widget.cget('textvariable'):
                            state['labels'].append((widget, depth))
        for widget, depth in state['labels']:
            if not widget.winfo_exists():
                continue
            target = max(minimum, width - 20 * (depth + 1))
            cur = int(widget.cget('wraplength') or 0)
            if abs(cur - target) >= 8:
                widget.configure(wraplength=target)

    bind_width(container, resize, delay_ms=70)
    resize()
    return resize


def flow_widgets(container, widgets, *, minimum=96, max_columns=4, gap=6):
    """Grid a short row of controls, re-flowing only when column count changes."""
    widgets = tuple(widgets)
    state = {'columns': None}
    for widget in widgets:
        if widget.winfo_manager() == 'pack':
            widget.pack_forget()
    cached_cell = max((widget.winfo_reqwidth() for widget in widgets), default=minimum)

    def resize(event=None):
        width = event.width if event is not None else 480
        if width < 40:
            return
        cell = max(minimum, cached_cell)
        columns = max(1, min(max_columns, len(widgets), width // (cell + gap)))
        if state['columns'] == columns:
            return
        state['columns'] = columns
        for column in range(max_columns):
            container.columnconfigure(column, weight=1 if column < columns else 0,
                                      uniform='flow' if column < columns else '')
        for index, widget in enumerate(widgets):
            widget.grid(row=index // columns, column=index % columns, sticky='ew',
                        padx=(0, gap if index % columns < columns - 1 else 0),
                        pady=(0, gap if index // columns < (len(widgets) - 1) // columns else 0))

    bind_width(container, resize, delay_ms=60)
    resize()
    return resize


def table_scrollbars(container, table):
    """Keep every table column accessible at narrow window widths."""
    vertical = ttk.Scrollbar(container, orient='vertical', command=table.yview)
    horizontal = ttk.Scrollbar(container, orient='horizontal', command=table.xview)

    def xscroll(first, last):
        horizontal.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            horizontal.grid_remove()
        else:
            horizontal.grid(row=1, column=0, sticky='ew')

    table.configure(yscrollcommand=vertical.set, xscrollcommand=xscroll)
    container.columnconfigure(0, weight=1)
    container.rowconfigure(0, weight=1)
    table.grid(row=0, column=0, sticky='nsew')
    vertical.grid(row=0, column=1, sticky='ns')
    horizontal.grid(row=1, column=0, sticky='ew')
    return vertical, horizontal

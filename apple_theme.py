"""Compact Apple HIG-inspired semantic token, DPI v2 & DWM helper for Tk/ttk."""
import ctypes as C
from ctypes import wintypes as W
import os
import tkinter as tk
from tkinter import ttk


LIGHT = {
    'dark': False,
    'bg_window': '#F5F5F7',
    'bg_surface': '#FFFFFF',
    'bg_subtle': '#EBEBF0',
    'border': '#D2D2D7',
    'text': '#1D1D1F',          # 16.1:1 on #F5F5F7
    'text_muted': '#515154',    # 7.1:1 on #F5F5F7 (>= 4.5:1 AA)
    'accent': '#0071E3',        # Apple System Blue
    'accent_hover': '#005BB5',
    'accent_soft': '#E5F1FB',
    'danger': '#C9190B',
    'danger_soft': '#FDECEC',
    'ok': '#1E7E34',
    'warn': '#B25E09',
    'disabled_bg': '#E8E8ED',
    'disabled_fg': '#86868B',
    'hud_bg': '#18181B',
    'hud_surface': '#27272A',
    'hud_border': '#3F3F46',
    'hud_fg': '#F4F4F5',
    'hud_muted': '#A1A1AA',
    'hud_accent': '#0A84FF',
    'hud_ok': '#30D158',
    'hud_warn': '#FF9F0A',
    'hud_danger': '#FF453A',
}

DARK = {
    'dark': True,
    'bg_window': '#1C1C1E',
    'bg_surface': '#2C2C2E',
    'bg_subtle': '#3A3A3C',
    'border': '#48484A',
    'text': '#F5F5F7',          # 13.6:1 on #1C1C1E
    'text_muted': '#AEAEB2',    # 6.8:1 on #2C2C2E (>= 4.5:1 AA)
    'accent': '#0A84FF',        # Apple Dark System Blue
    'accent_hover': '#409CFF',
    'accent_soft': '#183452',
    'danger': '#FF453A',
    'danger_soft': '#3B1D1D',
    'ok': '#30D158',
    'warn': '#FF9F0A',
    'disabled_bg': '#252528',
    'disabled_fg': '#636366',
    'hud_bg': '#18181B',
    'hud_surface': '#27272A',
    'hud_border': '#3F3F46',
    'hud_fg': '#F4F4F5',
    'hud_muted': '#A1A1AA',
    'hud_accent': '#0A84FF',
    'hud_ok': '#30D158',
    'hud_warn': '#FF9F0A',
    'hud_danger': '#FF453A',
}

_dpi_initialized = False


def enable_dpi_awareness():
    """Enable Per-Monitor DPI v2 awareness before creating the Tk root window."""
    global _dpi_initialized
    if _dpi_initialized or os.name != 'nt':
        return
    _dpi_initialized = True
    try:
        user = C.WinDLL('user32', use_last_error=True)
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)(-4)
        user.SetProcessDpiAwarenessContext.argtypes = [C.c_void_p]
        user.SetProcessDpiAwarenessContext.restype = W.BOOL
        if user.SetProcessDpiAwarenessContext(C.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore = C.WinDLL('shcore', use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [C.c_int]
        shcore.SetProcessDpiAwareness.restype = C.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        C.WinDLL('user32').SetProcessDPIAware()
    except Exception:
        pass


def dpi_scale(window):
    """Return current monitor DPI scale factor relative to 96 DPI (clamped 1.0–2.5)."""
    try:
        if os.name == 'nt':
            user = C.WinDLL('user32', use_last_error=True)
            user.GetDpiForWindow.argtypes = [W.HWND]
            user.GetDpiForWindow.restype = W.UINT
            user.GetAncestor.argtypes = [W.HWND, W.UINT]
            user.GetAncestor.restype = W.HWND
            hwnd = user.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
            dpi = int(user.GetDpiForWindow(hwnd) or 0)
            if 72 <= dpi <= 384:
                return max(1.0, min(2.5, dpi / 96.0))
    except Exception:
        pass
    try:
        return max(1.0, min(2.5, float(window.winfo_fpixels('1i')) / 96.0))
    except Exception:
        return 1.0


def px(window, value):
    """Scale a 96-DPI logical pixel value to actual screen pixels."""
    return max(1, int(round(value * dpi_scale(window))))


def system_prefers_dark():
    if os.name != 'nt':
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
        ) as key:
            light, _ = winreg.QueryValueEx(key, 'AppsUseLightTheme')
            return int(light) == 0
    except Exception:
        return False


def system_transparency_enabled():
    if os.name != 'nt':
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, 'EnableTransparency')
            return bool(int(enabled))
    except Exception:
        return True


def palette(mode='system'):
    if mode == 'dark':
        return DARK
    if mode == 'light':
        return LIGHT
    return DARK if system_prefers_dark() else LIGHT


def apply_dwm_window(window, dark=False, rounded=True):
    """Apply Windows 11 rounded corners and matching DWM light/dark titlebar."""
    if os.name != 'nt':
        return
    try:
        window.update_idletasks()
        user = C.WinDLL('user32')
        dwm = C.WinDLL('dwmapi')
        user.GetAncestor.argtypes = [W.HWND, W.UINT]
        user.GetAncestor.restype = W.HWND
        dwm.DwmSetWindowAttribute.argtypes = [W.HWND, W.DWORD, C.c_void_p, W.DWORD]
        dwm.DwmSetWindowAttribute.restype = C.c_long
        hwnd = user.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
        dark_val = C.c_int(1 if dark else 0)
        dwm.DwmSetWindowAttribute(hwnd, 20, C.byref(dark_val), C.sizeof(dark_val))
        if rounded:
            corner_val = C.c_int(2)  # DWMWCP_ROUND
            dwm.DwmSetWindowAttribute(hwnd, 33, C.byref(corner_val), C.sizeof(corner_val))
    except Exception:
        pass


class Tooltip:
    """Tiny zero-dependency hover tooltip for icon/info hints."""
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        self.timer = None
        widget.bind('<Enter>', self._schedule, add='+')
        widget.bind('<Leave>', self._hide, add='+')
        widget.bind('<ButtonPress>', self._hide, add='+')
        widget.bind('<Destroy>', self._hide, add='+')

    def set_text(self, text):
        self.text = text

    def _schedule(self, _event=None):
        if not self.text or self.timer is not None:
            return
        self.timer = self.widget.after(380, self._show)

    def _show(self):
        self.timer = None
        if not self.text or self.tip is not None or not self.widget.winfo_exists():
            return
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_attributes('-topmost', True)
            tip.wm_geometry(f'+{x}+{y}')
            label = tk.Label(
                tip, text=self.text, justify='left', wraplength=px(self.widget, 320),
                background='#2C2C2E', foreground='#F5F5F7',
                relief='solid', borderwidth=1, padx=8, pady=5,
                font=('Microsoft YaHei UI', 9))
            label.pack()
            self.tip = tip
        except tk.TclError:
            self.tip = None

    def _hide(self, _event=None):
        if self.timer is not None:
            try:
                self.widget.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None


def apply_style(window, mode='system'):
    """Configure ttk styles using Apple HIG spacing, hierarchy, and AA contrast."""
    p = palette(mode)
    scale = dpi_scale(window)
    window.configure(background=p['bg_window'])
    # Ensure Tk point-based font scaling matches actual monitor DPI under V2.
    try:
        window.tk.call('tk', 'scaling', scale * 96.0 / 72.0)
    except tk.TclError:
        pass
    pad_h, pad_v = max(8, round(10 * scale)), max(4, round(5 * scale))
    style = ttk.Style(window)
    style.theme_use('clam')
    font_base = ('Microsoft YaHei UI', 10)
    style.configure('.', font=font_base, background=p['bg_window'], foreground=p['text'],
                    bordercolor=p['border'], focuscolor=p['accent'])
    style.configure('TFrame', background=p['bg_window'])
    style.configure('Card.TFrame', background=p['bg_surface'])
    style.configure('PillBar.TFrame', background=p['bg_subtle'])
    style.configure('TLabel', background=p['bg_window'], foreground=p['text'])
    style.configure('Card.TLabel', background=p['bg_surface'], foreground=p['text'])
    style.configure('CardMuted.TLabel', background=p['bg_surface'], foreground=p['text_muted'])
    style.configure('TSeparator', background=p['border'])
    style.configure('TCheckbutton', background=p['bg_window'], foreground=p['text'], padding=(3, 3))
    style.map('TCheckbutton',
              background=[('active', p['bg_window'])],
              foreground=[('disabled', p['disabled_fg'])])
    style.configure('Card.TCheckbutton', background=p['bg_surface'], foreground=p['text'], padding=(3, 3))
    style.map('Card.TCheckbutton',
              background=[('active', p['bg_surface'])],
              foreground=[('disabled', p['disabled_fg'])])
    style.configure('TRadiobutton', background=p['bg_window'], foreground=p['text'], padding=(3, 3))
    style.map('TRadiobutton',
              background=[('active', p['bg_window'])],
              foreground=[('disabled', p['disabled_fg'])])
    style.configure('TButton', padding=(pad_h, pad_v), background=p['bg_surface'],
                    foreground=p['text'], bordercolor=p['border'],
                    lightcolor=p['bg_surface'], darkcolor=p['bg_surface'], relief='solid', borderwidth=1)
    style.map('TButton',
              background=[('pressed', p['bg_subtle']), ('active', p['accent_soft']), ('disabled', p['disabled_bg'])],
              foreground=[('disabled', p['disabled_fg'])],
              bordercolor=[('focus', p['accent']), ('active', p['accent']), ('disabled', p['border'])])
    style.configure('Accent.TButton', padding=(pad_h, pad_v), background=p['accent'],
                    foreground='#FFFFFF', bordercolor=p['accent'],
                    lightcolor=p['accent'], darkcolor=p['accent'])
    style.map('Accent.TButton',
              background=[('pressed', p['accent_hover']), ('active', p['accent_hover']), ('disabled', p['disabled_bg'])],
              foreground=[('disabled', p['disabled_fg'])],
              bordercolor=[('disabled', p['border'])])
    style.configure('Pill.TButton', padding=(max(6, round(8 * scale)), max(3, round(4 * scale))),
                    background=p['bg_subtle'], foreground=p['text'],
                    bordercolor=p['border'], lightcolor=p['bg_subtle'], darkcolor=p['bg_subtle'],
                    relief='solid', borderwidth=1, font=('Microsoft YaHei UI', 9))
    style.map('Pill.TButton',
              background=[('pressed', p['accent_soft']), ('active', p['accent_soft']), ('disabled', p['disabled_bg'])],
              foreground=[('disabled', p['disabled_fg'])],
              bordercolor=[('active', p['accent']), ('disabled', p['border'])])
    style.configure('Selected.Pill.TButton', padding=(max(6, round(8 * scale)), max(3, round(4 * scale))),
                    background=p['accent'], foreground='#FFFFFF',
                    bordercolor=p['accent'], lightcolor=p['accent'], darkcolor=p['accent'],
                    relief='solid', borderwidth=1, font=('Microsoft YaHei UI', 9, 'bold'))
    style.map('Selected.Pill.TButton',
              background=[('pressed', p['accent_hover']), ('active', p['accent_hover']), ('disabled', p['accent'])],
              foreground=[('disabled', '#E5F1FB')],
              bordercolor=[('disabled', p['accent'])])
    style.configure('Quiet.TButton', padding=(max(5, round(6 * scale)), max(2, round(3 * scale))),
                    background=p['bg_window'], foreground=p['text_muted'], borderwidth=0, relief='flat')
    style.map('Quiet.TButton',
              background=[('pressed', p['bg_subtle']), ('active', p['bg_subtle'])],
              foreground=[('active', p['text']), ('disabled', p['disabled_fg'])])
    style.configure('DangerQuiet.TButton', padding=(max(7, round(8 * scale)), max(3, round(4 * scale))),
                    background=p['bg_window'], foreground=p['danger'], bordercolor=p['border'], borderwidth=1)
    style.map('DangerQuiet.TButton',
              background=[('pressed', p['danger_soft']), ('active', p['danger_soft']), ('disabled', p['disabled_bg'])],
              foreground=[('disabled', p['disabled_fg'])])
    style.configure('Nav.TButton', padding=(max(6, round(8 * scale)), max(4, round(5 * scale))),
                    background=p['bg_subtle'], foreground=p['text_muted'], borderwidth=0, relief='flat',
                    font=('Microsoft YaHei UI', 10))
    style.map('Nav.TButton',
              background=[('pressed', p['bg_surface']), ('active', p['bg_surface']), ('disabled', p['bg_subtle'])],
              foreground=[('active', p['text']), ('disabled', p['disabled_fg'])])
    style.configure('Selected.Nav.TButton', padding=(max(6, round(8 * scale)), max(4, round(5 * scale))),
                    background=p['bg_surface'], foreground=p['accent'], borderwidth=1, bordercolor=p['border'],
                    lightcolor=p['bg_surface'], darkcolor=p['bg_surface'],
                    font=('Microsoft YaHei UI', 10, 'bold'))
    style.map('Selected.Nav.TButton',
              background=[('active', p['bg_surface']), ('disabled', p['bg_surface'])],
              foreground=[('disabled', p['disabled_fg'])])
    style.configure('TEntry', fieldbackground=p['bg_surface'], foreground=p['text'],
                    bordercolor=p['border'], insertcolor=p['text'], padding=(6, 4))
    style.configure('TSpinbox', fieldbackground=p['bg_surface'], foreground=p['text'],
                    bordercolor=p['border'], arrowsize=max(11, round(12 * scale)), padding=(6, 4))
    style.configure('TCombobox', fieldbackground=p['bg_surface'], background=p['bg_surface'],
                    foreground=p['text'], bordercolor=p['border'], arrowsize=max(12, round(13 * scale)), padding=(5, 3))
    style.map('TCombobox',
              fieldbackground=[('readonly', p['bg_surface']), ('disabled', p['disabled_bg'])],
              foreground=[('readonly', p['text']), ('disabled', p['disabled_fg'])])
    style.configure('TNotebook', background=p['bg_window'], borderwidth=0)
    style.configure('TNotebook.Tab', padding=(12, 6), background=p['bg_subtle'],
                    foreground=p['text_muted'], bordercolor=p['border'])
    style.map('TNotebook.Tab',
              background=[('selected', p['bg_surface']), ('active', p['bg_surface'])],
              foreground=[('selected', p['accent']), ('active', p['text'])])
    style.layout('Pages.TNotebook.Tab', [])
    style.configure('TLabelframe', background=p['bg_window'], bordercolor=p['border'],
                    lightcolor=p['border'], darkcolor=p['border'], relief='solid', borderwidth=1)
    style.configure('TLabelframe.Label', background=p['bg_window'], foreground=p['text'],
                    font=('Microsoft YaHei UI', 10, 'bold'))
    style.configure('Treeview', background=p['bg_surface'], fieldbackground=p['bg_surface'],
                    foreground=p['text'], bordercolor=p['border'], rowheight=max(24, round(24 * scale)))
    style.configure('Treeview.Heading', background=p['bg_subtle'], foreground=p['text_muted'],
                    bordercolor=p['border'], padding=(6, 4), font=('Microsoft YaHei UI', 9, 'bold'))
    style.map('Treeview',
              background=[('selected', p['accent_soft'])],
              foreground=[('selected', p['accent'])])
    style.configure('TScale', background=p['bg_window'], troughcolor=p['bg_subtle'])
    style.configure('Vertical.TScrollbar', background=p['bg_subtle'], troughcolor=p['bg_window'],
                    bordercolor=p['bg_window'], arrowsize=max(10, round(11 * scale)))
    style.configure('Horizontal.TScrollbar', background=p['bg_subtle'], troughcolor=p['bg_window'],
                    bordercolor=p['bg_window'], arrowsize=max(10, round(11 * scale)))
    style.configure('Title.TLabel', font=('Microsoft YaHei UI', 14, 'bold'), foreground=p['text'])
    style.configure('Mode.TLabel', font=('Microsoft YaHei UI', 11, 'bold'), foreground=p['text'])
    style.configure('Power.TLabel', font=('Microsoft YaHei UI', 16, 'bold'), foreground=p['accent'])
    style.configure('Value.TLabel', font=('Microsoft YaHei UI', 13, 'bold'), foreground=p['accent'])
    style.configure('Muted.TLabel', foreground=p['text_muted'], font=('Microsoft YaHei UI', 9))
    style.configure('Ok.TLabel', foreground=p['ok'], font=('Microsoft YaHei UI', 9))
    style.configure('Warn.TLabel', foreground=p['warn'], font=('Microsoft YaHei UI', 9))
    style.configure('Badge.TLabel', background=p['accent_soft'], foreground=p['accent'],
                    padding=(7, 2), font=('Microsoft YaHei UI', 9, 'bold'))
    apply_dwm_window(window, dark=p['dark'], rounded=True)
    return p

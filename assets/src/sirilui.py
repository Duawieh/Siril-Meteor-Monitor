#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
sirilui.py — the dark, flat look shared by the Meteor Scan windows.

tksiril / ttkthemes are deliberately not used: both read theme files (or pip install)
while the window opens, and neither lands close to Siril's GTK dialogs. Hand-configuring
ttk's built-in "clam" costs nothing and makes every colour explicit.

The palette follows dark GTK (GraXpert's script dialog). Also hosts the widgets ttk
lacks: a flat one-line slider, a slider + spinbox row, and a 4 px progress bar.
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk, font as tkfont

# --------------------------------------------------------------------- palette

BG        = "#212121"   # window
SUNKEN    = "#181818"   # table / entry background
RAISED    = "#2d2d2d"   # button face
HEAD      = "#2b2b2b"   # table heading
LINE      = "#3a3a3a"   # 1 px borders
LINE_HI   = "#4c4c4c"
FG        = "#e4e4e4"
DIM       = "#9a9a9a"
ACCENT    = "#3584e4"   # GTK blue: primary button, slider fill, selection
ACCENT_HI = "#4a90e8"
ACCENT_LO = "#2a6cbd"
SEL       = "#2c5580"
TRACK     = "#3a3a3a"
REMOVED   = "#7a7a7a"   # rows the sequence filter dropped

FONT = "Segoe UI"       # replaced by init_fonts() once a root exists

_CANDIDATE_FAMILIES = ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI",
                       "Noto Sans CJK SC", "DejaVu Sans")


def init_fonts(root) -> str:
    global FONT
    try:
        have = set(tkfont.families(root))
    except Exception:                   # noqa: BLE001 - cosmetic only
        have = set()
    for fam in _CANDIDATE_FAMILIES:
        if fam in have:
            FONT = fam
            break
    return FONT


# ----------------------------------------------------------------------- theme

def apply_theme(root):
    """Turn ttk's 'clam' into something that sits next to Siril without glaring."""
    fam = init_fonts(root)
    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass

    root.configure(background=BG)
    root.option_add("*Font", (fam, 9))

    st.configure(".", background=BG, foreground=FG, font=(fam, 9),
                 bordercolor=LINE, darkcolor=BG, lightcolor=BG,
                 troughcolor="#2f2f2f", focuscolor=BG, selectbackground=SEL,
                 selectforeground="#ffffff")

    # -- containers -------------------------------------------------------
    st.configure("TFrame", background=BG)
    st.configure("TLabel", background=BG, foreground=FG)
    st.configure("Dim.TLabel", background=BG, foreground=DIM, font=(fam, 8))
    st.configure("TLabelframe", background=BG, bordercolor=LINE, lightcolor=BG,
                 darkcolor=BG, relief="solid", borderwidth=1)
    st.configure("TLabelframe.Label", background=BG, foreground=DIM,
                 font=(fam, 8, "bold"))
    st.configure("Card.TLabelframe", background=BG, bordercolor=LINE,
                 lightcolor=BG, darkcolor=BG, relief="solid", borderwidth=1)
    st.configure("Card.TLabelframe.Label", background=BG, foreground=DIM,
                 font=(fam, 8, "bold"))

    # -- buttons ----------------------------------------------------------
    st.configure("TButton", background=RAISED, foreground=FG, bordercolor=LINE,
                 lightcolor=RAISED, darkcolor=RAISED, focuscolor=RAISED,
                 relief="flat", padding=(14, 5), font=(fam, 9))
    st.map("TButton",
           background=[("disabled", "#272727"), ("pressed", "#262626"),
                       ("active", "#3a3a3a")],
           foreground=[("disabled", "#6b6b6b")],
           bordercolor=[("active", LINE_HI)])
    st.configure("Small.TButton", padding=(10, 3), font=(fam, 8))
    st.configure("Primary.TButton", background=ACCENT, foreground="#ffffff",
                 bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT,
                 focuscolor=ACCENT, padding=(18, 6), font=(fam, 9, "bold"))
    st.map("Primary.TButton",
           background=[("disabled", "#2b3f56"), ("pressed", ACCENT_LO),
                       ("active", ACCENT_HI)],
           foreground=[("disabled", "#8fa3b8")],
           bordercolor=[("active", ACCENT_HI)])

    # -- inputs -----------------------------------------------------------
    st.configure("TEntry", fieldbackground=SUNKEN, foreground=FG,
                 insertcolor=FG, bordercolor=LINE, lightcolor=LINE,
                 darkcolor=LINE, padding=(5, 3))
    st.configure("TSpinbox", fieldbackground=SUNKEN, foreground=FG,
                 insertcolor=FG, arrowcolor=DIM, bordercolor=LINE,
                 lightcolor=LINE, darkcolor=LINE, padding=(5, 2), arrowsize=11)
    st.map("TSpinbox",
           fieldbackground=[("readonly", SUNKEN), ("disabled", "#1c1c1c")],
           foreground=[("disabled", "#6b6b6b")],
           arrowcolor=[("active", FG)])
    st.configure("TCombobox", fieldbackground=SUNKEN, foreground=FG,
                 arrowcolor=DIM, bordercolor=LINE, lightcolor=LINE,
                 darkcolor=LINE, padding=(7, 3), arrowsize=12)
    st.map("TCombobox",
           fieldbackground=[("readonly", SUNKEN), ("disabled", "#1c1c1c")],
           foreground=[("readonly", FG), ("disabled", "#6b6b6b")],
           selectbackground=[("readonly", SUNKEN)],
           selectforeground=[("readonly", FG)],
           arrowcolor=[("active", FG)])
    root.option_add("*TCombobox*Listbox.background", "#232323")
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    root.option_add("*TCombobox*Listbox.borderWidth", 0)
    root.option_add("*TCombobox*Listbox.font", (fam, 9))

    # -- checkbox ---------------------------------------------------------
    st.configure("TCheckbutton", background=BG, foreground=FG,
                 indicatorbackground=SUNKEN, indicatorforeground=ACCENT,
                 indicatorrelief="flat", indicatormargin=(0, 0, 6, 0),
                 bordercolor=LINE, lightcolor=BG, darkcolor=BG, focuscolor=BG,
                 padding=(2, 2))
    st.map("TCheckbutton",
           background=[("active", BG)],
           indicatorbackground=[("selected", ACCENT), ("active", "#242424")],
           indicatorforeground=[("selected", "#ffffff")],
           foreground=[("disabled", "#6b6b6b")])

    # -- table ------------------------------------------------------------
    st.configure("Treeview", background=SUNKEN, fieldbackground=SUNKEN,
                 foreground=FG, bordercolor=LINE, lightcolor=SUNKEN,
                 darkcolor=SUNKEN, rowheight=22, font=(fam, 9), borderwidth=0)
    st.map("Treeview",
           background=[("selected", SEL)],
           foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", background=HEAD, foreground=DIM,
                 relief="flat", bordercolor=LINE, lightcolor=HEAD,
                 darkcolor=HEAD, font=(fam, 8, "bold"), padding=(6, 4))
    st.map("Treeview.Heading",
           background=[("active", "#343434")],
           foreground=[("active", FG)])

    # -- scrollbars -------------------------------------------------------
    for orient in ("Vertical", "Horizontal"):
        st.configure(f"{orient}.TScrollbar", background="#3d3d3d",
                     troughcolor=BG, bordercolor=BG, arrowcolor=DIM,
                     lightcolor="#3d3d3d", darkcolor="#3d3d3d", gripcount=0,
                     arrowsize=12)
        st.map(f"{orient}.TScrollbar",
               background=[("pressed", "#4a4a4a"), ("active", "#464646")])

    # -- progress (used by the star window) -------------------------------
    st.configure("Horizontal.TProgressbar", troughcolor="#2f2f2f",
                 background=ACCENT, bordercolor=BG, lightcolor=ACCENT,
                 darkcolor=ACCENT, thickness=4)
    st.configure("Icon.TButton", padding=(5, 4))

    return fam


# --------------------------------------------------------------------- widgets

class Slider(tk.Canvas):
    """One-line flat slider: grey track, blue fill, round knob. Click or drag.

    `width` is only the REQUESTED width, i.e. the smallest the slider will ask
    for when the geometry manager lays the window out. A bare Canvas asks Tk for
    378 px, which - times four parameter rows - pushed the plugin window to 805 px
    against a 720 px minimum. 120 px is enough to show the knob and the filled
    part at the minimum window size; the slider still grows with its column, and
    redraw() reads the real width from winfo_width() on every <Configure>.
    """

    def __init__(self, master, lo, hi, value, command=None, step=None,
                 height=18, width=120, **kw):
        super().__init__(master, width=width, height=height, bg=BG,
                         highlightthickness=0, bd=0, cursor="hand2", **kw)
        self.lo = float(lo)
        self.hi = float(hi)
        self.step = step
        self.value = float(value)
        self.command = command
        self._hover = False
        self.bind("<Button-1>", self._on_drag)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<Enter>", self._hover_in)
        self.bind("<Leave>", self._hover_out)
        self.bind("<Configure>", lambda _e: self.redraw())

    def set(self, v, notify=False):
        self.value = max(self.lo, min(self.hi, float(v)))
        self.redraw()
        if notify and self.command is not None:
            self.command(self.value)

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 10:
            return
        y = h / 2.0
        x0, x1 = 8, w - 8
        span = (self.hi - self.lo) or 1.0
        f = (self.value - self.lo) / span
        f = 0.0 if f < 0 else (1.0 if f > 1 else f)
        kx = x0 + f * (x1 - x0)
        self.create_line(x0, y, x1, y, fill=TRACK, width=4, capstyle="round")
        if f > 0.002:
            self.create_line(x0, y, kx, y, fill=ACCENT, width=4,
                             capstyle="round")
        r = 6.5 if self._hover else 6.0
        self.create_oval(kx - r, y - r, kx + r, y + r,
                         fill="#f6f6f6" if self._hover else "#e2e2e2",
                         outline="#8a8a8a" if not self._hover else "#bdbdbd")

    # -- internals --------------------------------------------------------
    def _on_drag(self, event):
        x0, x1 = 8, max(9, self.winfo_width() - 8)
        f = (event.x - x0) / (x1 - x0)
        f = 0.0 if f < 0 else (1.0 if f > 1 else f)
        self.set(self.lo + f * (self.hi - self.lo), notify=True)

    def _hover_in(self, _e):
        self._hover = True
        self.redraw()

    def _hover_out(self, _e):
        self._hover = False
        self.redraw()


class ValueSlider(tk.Frame):
    """Slider + right-aligned spinbox, the layout of GraXpert's Smoothing row.

    get() is always the committed value: typing a number is only accepted on
    Return / focus-out, and commit() is called before a scan reads the knobs.
    """

    def __init__(self, master, lo, hi, step, value, fmt="{:.0f}",
                 spin_width=8, command=None):
        super().__init__(master, bg=BG)
        self.lo, self.hi = float(lo), float(hi)
        self.step = float(step)
        self.fmt = fmt
        self._command = command
        self._value = self._quant(value)

        self.slider = Slider(self, self.lo, self.hi, self._value,
                             command=self._on_slider, step=self.step)
        self.slider.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self._var = tk.StringVar(value=self.fmt.format(self._value))
        self.spin = ttk.Spinbox(self, from_=self.lo, to=self.hi,
                                increment=self.step, textvariable=self._var,
                                width=spin_width, justify="right",
                                command=self.commit)
        self.spin.pack(side="right")
        self.spin.bind("<Return>", self.commit)
        self.spin.bind("<FocusOut>", self.commit)
        self.spin.bind("<Up>", lambda _e: self._nudge(+1))
        self.spin.bind("<Down>", lambda _e: self._nudge(-1))

    # -- public -----------------------------------------------------------
    def get(self):
        return self._value

    def set(self, v, notify=True):
        v = self._quant(v)
        self._value = v
        txt = self.fmt.format(v)
        if self._var.get() != txt:
            self._var.set(txt)
        self.slider.set(v)
        if notify and self._command is not None:
            self._command(v)

    def commit(self, _event=None):
        try:
            v = float(self._var.get().replace(",", ".").strip())
        except ValueError:
            v = self._value
        self.set(v)
        return "break" if _event is not None else None

    # -- internals --------------------------------------------------------
    def _quant(self, v):
        v = max(self.lo, min(self.hi, float(v)))
        if self.step > 0:
            v = self.lo + round((v - self.lo) / self.step) * self.step
            dec = 0 if self.step >= 1 else (1 if self.step >= 0.1 else 2)
            v = round(v, dec)
        return max(self.lo, min(self.hi, v))

    def _on_slider(self, v):
        self.set(v)

    def _nudge(self, sign):
        self.set(self._value + sign * self.step)
        return "break"


class LineBar(tk.Canvas):
    """4 px determinate bar; ttk's is too tall and has a sunken trough."""

    def __init__(self, master, width=200, height=4):
        super().__init__(master, width=width, height=height, bg="#2f2f2f",
                         highlightthickness=0, bd=0)
        self._f = 0.0
        self.bind("<Configure>", lambda _e: self._draw())

    def set(self, fraction):
        self._f = max(0.0, min(1.0, float(fraction)))
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        self.create_rectangle(0, 0, w, h, fill="#2f2f2f", outline="")
        if self._f > 0:
            self.create_rectangle(0, 0, w * self._f, h, fill=ACCENT,
                                  outline="")


# ---------------------------------------------------------------------- images

def _blank(master, size):
    """A fully transparent photo image (Tk starts out opaque black)."""
    img = tk.PhotoImage(master=master, width=size, height=size)
    for x in range(size):
        for y in range(size):
            img.transparency_set(x, y, True)
    return img


def _rect(img, x0, y0, x1, y1, color):
    for y in range(y0, y1):
        for x in range(x0, x1):
            if 0 <= x < img.width() and 0 <= y < img.height():
                img.put(color, (x, y))


def _stroke(img, pts, color, radius=0.8):
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        steps = int(round(max(abs(bx - ax), abs(by - ay)) * 3)) + 1
        for i in range(steps + 1):
            t = i / steps
            cx, cy = ax + (bx - ax) * t, ay + (by - ay) * t
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx * dx + dy * dy <= radius * radius + 0.01:
                        x, y = int(round(cx + dx)), int(round(cy + dy))
                        if 0 <= x < img.width() and 0 <= y < img.height():
                            img.put(color, (x, y))


def checkbox_images(master, size=16, pad=2, border="#6f6f6f"):
    """(checked, unchecked) for the tree's first column, like Siril's 选中 column.

    Transparent outside the box, so the row's own background (including the blue
    selection) shows through.
    """
    span = size + 2 * pad
    off = _blank(master, span)
    # 1 px frame, corners left out so it reads as slightly rounded
    _rect(off, pad + 1, pad, pad + size - 1, pad + 1, border)
    _rect(off, pad + 1, pad + size - 1, pad + size - 1, pad + size, border)
    _rect(off, pad, pad + 1, pad + 1, pad + size - 1, border)
    _rect(off, pad + size - 1, pad + 1, pad + size, pad + size - 1, border)

    on = _blank(master, span)
    _rect(on, pad + 1, pad, pad + size - 1, pad + size, ACCENT)
    _rect(on, pad, pad + 1, pad + size, pad + size - 1, ACCENT)
    _stroke(on, [(pad + 4, pad + 8), (pad + 7, pad + 11), (pad + 12, pad + 5)],
            "#ffffff", 0.8)
    return on, off


def toolbar_icons(master, color="#c9c9c9"):
    """Three 16 px icons for the list toolbar: exclude all / include all / toggle row."""
    def base():
        return _blank(master, 16)

    none = base()
    for i in range(2, 14, 3):
        _rect(none, i, 2, i + 2, 3, color)
        _rect(none, i, 13, i + 2, 14, color)
    for i in range(2, 14, 3):
        _rect(none, 2, i, 3, i + 2, color)
        _rect(none, 13, i, 14, i + 2, color)

    all_ = base()
    _rect(all_, 2, 2, 14, 14, color)
    for x, y in ((2, 2), (13, 2), (2, 13), (13, 13)):
        all_.transparency_set(x, y, True)

    toggle = base()
    _rect(toggle, 2, 2, 7, 3, color)
    _rect(toggle, 2, 2, 3, 7, color)
    _rect(toggle, 9, 2, 14, 3, color)
    _rect(toggle, 13, 2, 14, 7, color)
    _rect(toggle, 2, 13, 7, 14, color)
    _rect(toggle, 2, 9, 3, 14, color)
    _rect(toggle, 9, 13, 14, 14, color)
    _rect(toggle, 13, 9, 14, 14, color)

    return dict(none=none, all=all_, toggle=toggle)


# -------------------------------------------------------------------- tooltip

def round_box(canvas, x0, y0, x1, y1, r, fill, border=None, bw=1):
    """Rounded rectangle drawn as an outer border polygon + an inset fill.

    Tk has no rounded-rect primitive; smooth polygons approximate one well at
    these radii and two passes give a crisp 1 px border.
    """
    def poly(a, b, c, d, rr, colour):
        pts = [a + rr, b, c - rr, b, c, b, c, b + rr, c, d - rr, c, d,
               c - rr, d, a + rr, d, a, d, a, d - rr, a, b + rr, a, b]
        canvas.create_polygon(pts, fill=colour, outline=colour,
                              smooth=True, splinesteps=16)

    if border is not None:
        poly(x0, y0, x1, y1, r, border)
        inner = (x0 + bw, y0 + bw, x1 - bw, y1 - bw, max(0, r - bw))
        poly(inner[0], inner[1], inner[2], inner[3], inner[4], fill)
    else:
        poly(x0, y0, x1, y1, r, fill)


class Select(tk.Canvas):
    """GTK-style dropdown: rounded flat field, chevron, popover list.

    ttk's Combobox under clam keeps a square arrow button that clashes with
    Siril's dialogs; this draws the field on a Canvas and opens a borderless
    list with a blue highlight row, matching the deconvolution dialog's
    combo boxes.
    """

    def __init__(self, master, values, variable=None, width=130, height=28,
                 command=None):
        super().__init__(master, width=width, height=height, bg=BG,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.values = list(values)
        self.var = variable if variable is not None else tk.StringVar(
            value=self.values[0] if self.values else "")
        self.command = command
        self._hover = False
        self._popup = None
        self._hover_idx = -1
        self._item_h = 26
        self._pad = 5
        self._popup_w = width
        self._popup_h = height
        self.bind("<Button-1>", self._toggle)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<Destroy>", lambda _e: self._close_popup())
        self.var.trace_add("write", lambda *_: self.redraw())

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 10 or h < 10:
            return
        r = min(7, max(2, h // 2 - 2))
        fill = "#353535" if self._popup is not None else (
            "#343434" if self._hover else "#2e2e2e")
        border = "#5a5a5a" if (self._hover or self._popup is not None) else "#4a4a4a"
        round_box(self, 0, 0, w - 1, h - 1, r, fill, border)
        self.create_text(10, h / 2, text=self.var.get(), anchor="w",
                         fill=FG, font=(FONT, 9))
        cx, cy = w - 15, h / 2
        self.create_line(cx - 4, cy - 2.5, cx, cy + 2.5, cx + 4, cy - 2.5,
                         fill="#c6c6c6", width=1.6, capstyle="round",
                         joinstyle="round")

    # -- events -----------------------------------------------------------
    def _enter(self, _event=None):
        self._hover = True
        self.redraw()

    def _leave(self, _event=None):
        self._hover = False
        self.redraw()

    def _toggle(self, _event=None):
        if self._popup is not None:
            self._close_popup()
        else:
            self._open_popup()

    def _open_popup(self):
        if not self.values or self._popup is not None:
            return
        self.update_idletasks()
        font = tkfont.Font(font=(FONT, 9))
        widest = max(font.measure(v) for v in self.values) + 34
        w = max(self.winfo_width(), widest)
        item_h = max(26, font.metrics("linespace") + 12)
        pad = 5
        h = pad * 2 + item_h * len(self.values)
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height() + 3
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        if x + w > sw - 8:
            x = max(8, sw - w - 8)
        if y + h > sh - 8:
            y = max(8, self.winfo_rooty() - h - 3)
        popup = tk.Toplevel(self)
        popup.wm_overrideredirect(True)
        try:
            popup.attributes("-topmost", True)
        except tk.TclError:
            pass
        popup.geometry(f"{w}x{h}+{x}+{y}")
        canvas = tk.Canvas(popup, width=w, height=h, bg=BG,
                           highlightthickness=0, bd=0)
        canvas.pack()
        self._popup = popup
        self._popup_canvas = canvas
        self._popup_w, self._popup_h = w, h
        self._item_h, self._pad = item_h, pad
        cur = self.var.get()
        self._hover_idx = self.values.index(cur) if cur in self.values else 0
        canvas.bind("<Motion>", self._popup_motion)
        canvas.bind("<Button-1>", self._popup_click)
        popup.bind("<Escape>", lambda _e: self._close_popup())
        self._draw_popup()
        self.redraw()
        try:
            popup.grab_set()
            popup.focus_force()
        except tk.TclError:
            pass

    def _close_popup(self):
        popup, self._popup = self._popup, None
        if popup is not None:
            try:
                popup.grab_release()
            except tk.TclError:
                pass
            try:
                popup.destroy()
            except tk.TclError:
                pass
            try:
                self.redraw()
            except tk.TclError:
                pass

    def _draw_popup(self):
        canvas = self._popup_canvas
        w, h = self._popup_w, self._popup_h
        canvas.delete("all")
        r = 7
        round_box(canvas, 0, 0, w - 1, h - 1, r, "#1e1e1e", "#4a4a4a")
        for i, value in enumerate(self.values):
            y0 = self._pad + i * self._item_h
            y1 = y0 + self._item_h
            hot = i == self._hover_idx
            if hot:
                round_box(canvas, 2, y0 + 1, w - 3, y1 - 1, 4, ACCENT)
            canvas.create_text(12, (y0 + y1) / 2, text=value, anchor="w",
                               fill="#ffffff" if hot else FG,
                               font=(FONT, 9))

    def _idx_at(self, y):
        idx = int((y - self._pad) // self._item_h)
        return idx if 0 <= idx < len(self.values) else -1

    def _popup_motion(self, event):
        idx = self._idx_at(event.y)
        if idx != self._hover_idx:
            self._hover_idx = idx
            self._draw_popup()

    def _popup_click(self, event):
        idx = self._idx_at(event.y)
        if 0 <= idx < len(self.values):
            self.var.set(self.values[idx])
            self._close_popup()
            if self.command is not None:
                self.command(self.values[idx])
        else:
            self._close_popup()


class Tooltip:
    """Dark tooltip below the widget, after a short hover - like Siril's own."""

    def __init__(self, widget, text, delay=450, wraplength=340):
        self.widget = widget
        self.text = text
        self.delay = delay
        self.wraplength = wraplength
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        try:
            self._after = self.widget.after(self.delay, self._show)
        except tk.TclError:
            self._after = None

    def _cancel(self):
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None

    def _hide(self, _event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None

    def _show(self):
        self._after = None
        if self._tip is not None:
            return
        try:
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 5
            tip = tk.Toplevel(self.widget)
        except tk.TclError:
            return
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-topmost", True)
        except tk.TclError:
            pass
        frame = tk.Frame(tip, bg=LINE, padx=1, pady=1)
        frame.pack()
        tk.Label(frame, text=self.text, bg="#1b1b1b", fg=FG,
                 font=(FONT, 8), justify="left", wraplength=self.wraplength,
                 padx=8, pady=5).pack()
        tip.update_idletasks()
        w = tip.winfo_width()
        if x + w > tip.winfo_screenwidth():
            x = max(0, tip.winfo_screenwidth() - w - 8)
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip


class CheckBox(tk.Frame):
    """Checkbox drawn with our own bitmaps.

    ttk's clam indicator renders its "checked" state as a white cross, which is
    unreadable at this size; this uses the same blue box + tick as the table.
    """

    def __init__(self, master, text, variable=None, command=None, **kw):
        super().__init__(master, bg=BG, **kw)
        self.var = variable if variable is not None else tk.BooleanVar(value=False)
        self.command = command
        self._on, self._off = checkbox_images(self)
        self.box = tk.Label(self, bg=BG, bd=0, highlightthickness=0,
                            image=(self._on if self.var.get() else self._off),
                            cursor="hand2")
        self.box.pack(side="left")
        self.lbl = tk.Label(self, text=text, bg=BG, fg=FG, font=(FONT, 9),
                            cursor="hand2")
        self.lbl.pack(side="left", padx=(6, 0))
        for w in (self.box, self.lbl):
            w.bind("<Button-1>", self._click)
            w.bind("<Enter>", self._hover_in)
            w.bind("<Leave>", self._hover_out)
        self._enabled = True
        self.var.trace_add("write", lambda *_: self._refresh())

    def get(self):
        return bool(self.var.get())

    def set_enabled(self, enabled):
        """Grey out and ignore clicks, like a disabled ttk widget."""
        self._enabled = bool(enabled)
        fg = FG if self._enabled else DIM
        self.lbl.configure(fg=fg, cursor="hand2" if self._enabled else "arrow")
        self.box.configure(cursor="hand2" if self._enabled else "arrow")

    def set(self, value):
        self.var.set(bool(value))

    def _refresh(self):
        want = self._on if self.var.get() else self._off
        if str(self.box.cget("image")) != str(want):
            self.box.configure(image=want)

    def _hover_in(self, _event=None):
        if self._enabled:
            self.lbl.configure(fg="#ffffff")

    def _hover_out(self, _event=None):
        self.lbl.configure(fg=FG if self._enabled else DIM)

    def _click(self, _event=None):
        if not self._enabled:
            return
        self.var.set(not self.var.get())
        if self.command is not None:
            self.command()


def app_icon(master, size=32):
    """Window icon: the Siril-style meteor icon shipped as a PNG in assets/icons/.

    Tk cannot read SVG; assets/icons/icon-32.png is the rasterised copy (the vector source
    is assets/icons/meteor-icon.svg). Falls back to a pixel-drawn streak if the PNG is gone.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "icons", f"icon-{size}.png")
    if os.path.exists(path):
        try:
            return tk.PhotoImage(master=master, file=path)
        except tk.TclError:
            pass
    img = _blank(master, size)
    lo, hi = 1, size - 1
    _rect(img, lo, lo, hi, hi, "#1d1d1d")
    for i in range(lo, hi):
        img.put("#3a3a3a", (i, lo))
        img.put("#3a3a3a", (i, hi - 1))
        img.put("#3a3a3a", (lo, i))
        img.put("#3a3a3a", (hi - 1, i))
    for x, y in ((lo, lo), (hi - 1, lo), (lo, hi - 1), (hi - 1, hi - 1)):
        img.transparency_set(x, y, True)
    _stroke(img, [(7, 24), (12, 19)], "#4f8fe8", 0.9)
    _stroke(img, [(12, 19), (17, 14)], "#8fbcf7", 0.9)
    _stroke(img, [(17, 14), (22, 9)], "#ffffff", 1.0)
    _rect(img, 22, 8, 24, 10, "#ffffff")
    img.put("#ffffff", (24, 7))
    img.put("#ffffff", (25, 6))
    return img

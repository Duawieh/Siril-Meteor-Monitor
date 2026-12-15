#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
siril_meteor_plugin.py — meteor / satellite trail scanner.

Runs only as a Siril plugin, from the Scripts menu (via MeteorMonitor.py): it works on
whatever Siril has open and draws results on Siril's overlay. Without Siril there is no
target and no overlay, so the window is useless on its own.

Design notes
------------
* A Python script cannot draw inside Siril's window, so this is a separate top-level
  window imitating its layout and palette (sirilui.py).
* Nothing expensive happens before the window is on screen: cv2 / meteor_scan load on
  the first scan, and the per-frame file list is fetched only when a scan starts (one
  IPC round-trip per frame; 600 at launch is a second of nothing happening).
* Reading frames by filename is faster than pulling pixels over the socket and sees
  the original file rather than a processed buffer. Falls back to
  get_seq_frame_pixeldata() for FITSEQ / SER.
* Scanning runs in worker threads; Tk is only touched from the main thread via
  root.after(). Read-only: nothing is written back to Siril.
* Two scopes. 仅单帧 detects frame by frame. 应用到序列 adds
  meteor_scan.filter_sequence() in two passes: Pass 1 marks static features (roofs,
  wires, glow - optionally searched over a translation range so an equatorial
  mount's ground drift is still caught) and masks them out, Pass 2 checks ray
  continuations (satellites / planes) so a meteor pointing at static landscape is
  not misclassified. Removed rows stay in the table, greyed out, one click to keep.
* Every row has a keep mark. Export writes the checked rows to CSV and JSON.

Launched through MeteorMonitor.py, which runs this file from the git checkout.
meteor_scan.py must sit next to it.
"""

from __future__ import annotations

import csv
import dataclasses
import importlib
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

import numpy as np

try:
    import sirilpy as s
    HAVE_SIRIL = True
except ImportError:                      # no sirilpy, e.g. a plain python interpreter
    s = None
    HAVE_SIRIL = False

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import tkinter as tk
    from tkinter import ttk, messagebox
    import sirilui as UI
    HAVE_TK = True
except ImportError:                     # some minimal python builds ship without Tk
    tk = None
    ttk = None
    messagebox = None
    UI = None
    HAVE_TK = False

VERSION = "0.3.1"
MAX_WORKERS = 3

# Background (DBE) interpolation choices shown in the UI -> meteor_scan.Params.interp
INTERP_CHOICES = (
    ("双三次 (cubic)", "cubic"),
    ("双线性 (linear)", "linear"),
    ("3×3中值+双三次 (median3)", "median3"),
)
INTERP_LABELS = tuple(lbl for lbl, _ in INTERP_CHOICES)
INTERP_MAP = dict(INTERP_CHOICES)

_CORE = None
_CORE_LOCK = threading.Lock()

# opencv-python 5.0 is the first release with the HoughLinesP behaviour the core was
# tuned against; older 4.x builds pass the import check but change candidate counts.
# A missing cv2 is pip-installed on first scan; a 4.x one is only reported (see
# _ensure_cv2 for why an in-process upgrade is not safe).
CV2_PACKAGE = "opencv-python"
CV2_REQUIRE = ">=5.0.0"


class CoreUnavailable(RuntimeError):
    """meteor_scan could not be made importable. `hint` is what the user should do."""


def _cv2_problem(exc):
    """Why cv2 did not import, as (diagnosis, hint). None if it actually did import."""
    try:
        import cv2  # noqa: F401
        v = cv2.__version__
    except ImportError as e:
        msg = str(e)
        if "libGL" in msg or "libGLX" in msg or "libXext" in msg:
            return ("missing_system_lib", msg)
        return ("missing", msg)
    if v.split(".")[0].isdigit() and int(v.split(".")[0]) < 5:
        return ("too_old", v)
    return None


def _ensure_cv2(status=None):
    """Make `import cv2` work, installing opencv-python into Siril's venv if needed.

    Siril only pip-installs sirilpy, so on every platform cv2 is the user's job - and
    without it the plugin opens fine but every frame fails silently. Rather than a
    README line, try the import, and if it fails work out why: not installed -> pip
    install into sys.executable (Siril's venv, the same thing ensure_installed does,
    but we keep the version check and the error text); installed but unloadable ->
    that is a missing system library (libGL on a headless Linux), which pip cannot
    fix; too old -> the command to run with Siril closed. Returns the cv2 version
    string. Raises CoreUnavailable.
    """
    prob = _cv2_problem(None)
    if prob is None:
        import cv2
        return cv2.__version__

    kind, detail = prob
    want = f"{CV2_PACKAGE}{CV2_REQUIRE}"
    manual = f"{sys.executable} -m pip install {want}"
    if kind == "missing_system_lib":
        raise CoreUnavailable(
            f"OpenCV 已安装但加载失败，缺少系统库：\n{detail}\n\n"
            "Debian / Ubuntu：sudo apt install libgl1 libglib2.0-0\n"
            "Fedora：sudo dnf install mesa-libGL glib2\n"
            "Arch：sudo pacman -S libgl glib2")
    if kind == "too_old":
        # Not auto-upgraded: the old build's C extension is already mapped into
        # this process, and on Windows pip cannot replace a DLL that is in use -
        # the upgrade would land half-done and leave the venv broken. The user
        # runs the command with Siril closed, which is the only reliable way.
        raise CoreUnavailable(
            f"OpenCV {detail} 太旧，需要 {CV2_REQUIRE}。\n\n"
            f"关闭 Siril，在终端执行下面的命令，然后重新打开 Siril：\n\n"
            f"  {manual}")

    if status:
        status(f"未检测到 OpenCV，正在安装 {want} …")

    # numpy is already there (sirilpy depends on it); pip goes through Siril's own
    # interpreter, so the wheel lands in the venv the plugin is running from.
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", want],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise CoreUnavailable("安装 OpenCV 超时（15 分钟）。检查网络后重试，或手动执行：\n"
                              f"  {manual}") from None
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout or "").strip().splitlines()[-8:])
        raise CoreUnavailable(
            f"安装 OpenCV 失败。手动执行下面的命令后重试：\n\n"
            f"  {manual}\n\n{tail}") from None
    # a cv2 that was imported-and-failed earlier is cached as a broken entry; drop it.
    # invalidate_caches() empties the per-directory FileFinder caches, but the
    # top-level sys.path_importer_cache can still hold a FileFinder whose listing
    # predates the wheel - clear it too, or the just-installed cv2 stays invisible.
    for k in [k for k in sys.modules if k == "cv2" or k.startswith("cv2.")]:
        del sys.modules[k]
    importlib.invalidate_caches()
    sys.path_importer_cache.clear()
    prob = _cv2_problem(None)
    if prob is not None:
        raise CoreUnavailable(f"OpenCV 已安装但仍无法导入：{prob[1]}。重启 Siril 后重试。")
    import cv2
    return cv2.__version__


def core(status=None):
    """meteor_scan (and therefore cv2), loaded on first use and made to work.

    Thread-safe: several workers call this at once on the first scan. `status` is an
    optional callback for progress text; it is only called from the calling thread.
    """
    global _CORE
    with _CORE_LOCK:
        if _CORE is None:
            ver = _ensure_cv2(status)
            if status:
                status(f"OpenCV {ver} 就绪")
            import meteor_scan
            _CORE = meteor_scan
    return _CORE


# ------------------------------------------------------------------------ targets

class Target:
    """What is open in Siril: a sequence or a single image.

    Only resolved when a scan actually starts. For a sequence the file list is
    deferred as well: resolving 600 names costs 600 IPC calls, so it happens in
    the scan worker, not while the window opens.
    """

    def __init__(self, kind, label, paths, frames=None):
        self.kind = kind                # 'sequence' | 'image'
        self.label = label
        self.paths = paths              # list[str] or None until resolved / pixel mode
        self.frames = frames if frames is not None else (list(range(len(paths or []))))
        # 'pixel' is only set once resolution actually failed: a sequence starts
        # out unknown, not in fallback mode.
        self.pixel = False

    def __len__(self):
        return len(self.paths) if self.paths is not None else len(self.frames)

    def ensure_paths(self, siril, on_progress=None, cancel=None):
        """Resolve the sequence's per-frame filenames. False -> pixel mode."""
        if self.paths is not None:
            return True
        if self.pixel or siril is None or self.kind != "sequence":
            return False
        paths = []
        n = len(self.frames)
        for k, i in enumerate(self.frames):
            if cancel is not None and cancel.is_set():
                return False
            try:
                fn = siril.get_seq_frame_filename(i)
            except Exception:           # noqa: BLE001 - FITSEQ/SER have none at all
                self.pixel = True
                return False
            paths.append(fn)
            if on_progress is not None and (k % 20 == 0 or k == n - 1):
                on_progress(k + 1, n)
        if all(paths) and len({os.path.basename(p) for p in paths}) == len(paths):
            self.paths = paths
            self.frames = list(range(len(paths)))
            return True
        # FITSEQ / SER: no per-frame files -> pixel-data fallback
        self.pixel = True
        return False


_SEQ_HEADER = "!4q3Q4qdQqQq"          # layout of GET_SEQ, see sirilpy.get_seq()


def _seq_state(siril):
    """(frame count, current frame index) in ONE request, or None.

    sirilpy.get_seq() fetches imgdata, regdata and stats for every frame - three
    round-trips each, minutes on 600 frames. Those fields float AFTER the header we
    need in the same response, so one private request is enough.
    """
    try:
        from sirilpy.enums import _Command
        resp = siril._request_data(_Command.GET_SEQ)
        size = struct.calcsize(_SEQ_HEADER)
        v = struct.unpack(_SEQ_HEADER, resp[:size])
    except Exception:                   # noqa: BLE001 - older / changed sirilpy
        return None
    n, beg, cur = int(v[0]), int(v[9]), int(v[15])
    if n <= 0:
        return None
    if beg <= cur < beg + n:            # current is a file number
        idx = cur - beg
    elif 0 <= cur < n:                  # already an index
        idx = cur
    else:
        idx = 0
    return n, idx


def sequence_open(siril):
    """Cheap flag check; no pixels, no frame list."""
    if siril is None:
        return False
    try:
        return bool(siril.is_sequence_loaded())
    except Exception:                   # noqa: BLE001
        if _seq_state(siril) is not None:
            return True
        try:
            seq = siril.get_seq()
            return bool(seq is not None and getattr(seq, "number", 0) > 0)
        except Exception:
            return False


def peek_target(siril):
    """(is_sequence, image filename) for what Siril has open right now.

    The label is deliberately not "sequence X, N frames": before the user opts
    into the sequence mode we only show the frame that is on screen.
    """
    if siril is None:
        return False, None
    is_seq = sequence_open(siril)
    fn = None
    try:
        fn = siril.get_image_filename()
    except Exception:                   # noqa: BLE001 - sequence mode has no single image
        fn = None
    if fn is None and is_seq:
        st = _seq_state(siril)
        if st is None:                  # fall back to the documented (slow) call
            try:
                seq = siril.get_seq()
                n = int(getattr(seq, "number", 0) or 0)
                cur = int(getattr(seq, "current", 0) or 0)
                beg = int(getattr(seq, "beg", 0) or 0)
                if beg <= cur < beg + n:
                    idx = cur - beg
                elif 0 <= cur < n:
                    idx = cur
                else:
                    idx = 0
            except Exception:           # noqa: BLE001
                n, idx = 0, 0
        else:
            n, idx = st
        if 0 <= idx < n:
            try:
                fn = siril.get_seq_frame_filename(idx)
            except Exception:           # noqa: BLE001
                fn = None
    return is_seq, fn


def resolve_target(siril) -> Target | None:
    """Ask Siril what is open. Sequence wins over a single image.

    Only the header is read here; per-frame filenames come later, in the scan
    worker (Target.ensure_paths).
    """
    if siril is None:
        return None
    if sequence_open(siril):
        st = _seq_state(siril)
        if st is not None:
            n = st[0]
        else:
            try:
                n = int(siril.get_seq().number)
            except Exception:           # noqa: BLE001
                n = 0
        if n > 0:
            return Target("sequence", f"序列 · {n} 帧", None, list(range(n)))
    try:
        fn = siril.get_image_filename()
    except Exception:                   # noqa: BLE001
        fn = None
    if fn:
        return Target("image", os.path.basename(fn), [fn], [0])
    return None


# --------------------------------------------------------------------------- scan

def scan_one(job):
    """Worker: one file -> (index, result dict). Never raises: one unreadable frame
    must not abort a 600-frame scan."""
    i, path, min_len_px, params = job
    try:
        M = core()
        prep = M.prepare_frame(path, params)
        r = M.scan_frame(path, min_len_px, params, prep=prep)
        r["nr"] = prep["nr"]
        return i, r
    except Exception as e:              # noqa: BLE001
        return i, dict(path=path, sigma=0.0, candidates=[], error=f"{type(e).__name__}: {e}")


def scan_frame_array(job):
    """Fallback worker: pixel data handed over by Siril (FITSEQ / SER)."""
    i, arr, min_len_px, params = job
    try:
        M = core()
        prep = M.prepare_array(arr, params)
        nr, sig = prep["nr"], prep["sigma"]
        min_len = max(int(round(min_len_px / params.binning)), 8)
        cands = M.detect_lines(nr, min_len, params, b=prep.get("b"))
        for c in cands:
            c["length_px"] = c["length"] * params.binning
            for k in ("x1", "y1", "x2", "y2"):
                c[k] *= params.binning
        return i, dict(path=None, sigma=sig, candidates=cands, nr=nr)
    except Exception as e:              # noqa: BLE001 - same contract as scan_one
        return i, dict(path=None, sigma=0.0, candidates=[], error=f"{type(e).__name__}: {e}")


# ----------------------------------------------------------------------------- UI

class Plugin:
    def __init__(self, root):
        self.root = root
        self.root.title("Meteor Scan")
        self.root.resizable(True, True)
        self.root.minsize(720, 540)
        self.siril = None
        # Siril launches the script with its working directory as the process
        # cwd. Everything we write goes there and nowhere else.
        self.workdir = os.getcwd()
        self.cancel = threading.Event()
        self.q: queue.Queue = queue.Queue()
        self.rows: list[tuple] = []       # (frame idx, cand, path, tree item id)
        self.keep: dict[str, bool] = {}   # tree item id -> checked
        self.failed: list[str] = []
        self.warned: list[str] = []
        self.busy = False
        self._scan_total = 0

        if HAVE_SIRIL:
            # SirilInterface() itself raises when launched outside Siril (MY_PIPE
            # unset), so the constructor has to be inside the try.
            try:
                self.siril = s.SirilInterface()
                self.siril.connect()
            except Exception:           # noqa: BLE001
                self.siril = None
            if self.siril is not None:
                try:
                    self.siril.cmd("requires", "1.3.6")
                except Exception:       # noqa: BLE001
                    pass

        self.create_widgets()
        self.root.after(120, self._poll)

    # -- layout ------------------------------------------------------------

    def create_widgets(self):
        bg, fg, dim = UI.BG, UI.FG, UI.DIM
        fam = UI.FONT
        # checkbox bitmaps for the table and icons for its toolbar
        self._chk_on, self._chk_off = UI.checkbox_images(self.root)
        self._ico = UI.toolbar_icons(self.root)

        wrap = tk.Frame(self.root, bg=bg)
        wrap.pack(fill="both", expand=True, padx=16, pady=(8, 10))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(5, weight=1)      # the table takes the slack

        # -- title block, like GraXpert's centred header --------------------
        head = tk.Frame(wrap, bg=bg)
        head.grid(row=0, column=0, sticky="ew")
        tk.Label(head, text="Meteor Scan", bg=bg, fg=fg,
                 font=(fam, 15, "bold")).pack()
        tk.Label(head, text=f"v{VERSION}", bg=bg, fg=dim,
                 font=(fam, 8)).pack(pady=(1, 0))

        tk.Frame(wrap, bg=UI.LINE, height=1).grid(row=1, column=0,
                                                  sticky="ew", pady=(6, 0))

        # -- target ---------------------------------------------------------
        tr = tk.Frame(wrap, bg=bg)
        tr.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        tr.columnconfigure(1, weight=1)
        tk.Label(tr, text="目标", bg=bg, fg=dim).grid(row=0, column=0, sticky="w")
        self.lbl_target = tk.Label(tr, text="自动", bg=bg, fg=dim, anchor="w",
                                   font=(fam, 9, "bold"))
        self.lbl_target.grid(row=0, column=1, sticky="w", padx=(12, 8))
        btns = tk.Frame(tr, bg=bg)
        btns.grid(row=0, column=2, sticky="e")
        self.btn_refresh = ttk.Button(btns, text="刷新", style="Small.TButton",
                                      command=self.refresh_target)
        self.btn_refresh.pack(side="left")
        UI.Tooltip(self.btn_refresh,
                   "读取 Siril 当前打开的图像。序列也只显示屏幕上这一帧，不展开整个序列")

        # -- parameters -----------------------------------------------------
        card = ttk.LabelFrame(wrap, text="检测参数", style="Card.TLabelframe",
                              padding=(14, 10, 14, 8))
        card.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        card.columnconfigure(1, weight=1)

        self.vars = {}
        self._param_row(card, 0, "minlen", "最短长度 px", 32, 2048, 192, 4, "{:.0f}")
        self._param_row(card, 1, "snr", "亮度（积分 SNR）", 20, 200, 45, 1, "{:.0f}")
        self._param_row(card, 2, "sag", "最大弯曲 %", 0.5, 8.0, 3.0, 0.1, "{:.1f}")
        self._shift_user = False       # set once the user moves the slider; auto-fill stops then
        self._shift_auto = None        # (drift, suggested, note) from the FITS header, if any
        self._param_row(card, 3, "shift", "地景平移 px", 0, 200, 0, 2, "{:.0f}",
                        command=lambda _v: setattr(self, "_shift_user", True))
        _shift_tip = (
            "序列过滤的 Pass 1（静止剔除）在相邻帧搜索地景的 2-D 平移范围（±，原图像素）。\n"
            "赤道仪跟踪时星点不动、地景以恒星速率漂移，默认 0 只查同一像素，地景会漏判；\n"
            "固定三脚架地景不动，保持 0。\n\n"
            "能读到 FITS 头（焦距 / 像元 / 曝光，或已解算的 WCS）时，插件在打开目标后按下面的\n"
            "公式自动填入，并留出边缘畸变（×1.26）与导星误差（×1.25）的余量；读不到就保持 0。\n"
            "手动改过一次后不再自动覆盖。\n\n"
            "如何估算（按角分辨率换算）：\n"
            "  每帧漂移 px = 曝光秒数 × 15.04 ″/s ÷ 像元角分辨率（″/px）\n"
            "  像元角分辨率 = 206.265 × 像元尺寸(µm) ÷ 焦距(mm)\n"
            "例：30 s 曝光、像元 3.76 µm、焦距 200 mm → 206.265×3.76/200 = 3.88 ″/px，\n"
            "  每帧漂移 = 30 × 15.04 / 3.88 ≈ 116 px → 平移阈值设 130（留 10-15% 余量）。\n\n"
            "何时调大：长焦（> 100 mm）、长曝光（> 10 s）、像元小、赤道仪跟踪精度差/有周期性误差。\n"
            "何时调小：短焦广角（< 50 mm，每帧漂移仅几 px）、短曝光（< 5 s）、\n"
            "  固定三脚架（设 0）、纯星空无地景（设 0，避免无谓搜索拖慢 Pass 1）。\n"
            "注意：地景沿轨道方向（线段自身方向）的移动不可观测，只提取垂直分量用于邻帧遮蔽。")
        UI.Tooltip(self.vars["shift"].slider, _shift_tip)
        UI.Tooltip(self.vars["shift"].spin, _shift_tip)

        tk.Label(card, text="检测算法", bg=bg, fg=fg).grid(row=4, column=0, sticky="w",
                                                           pady=(8, 0))
        row4 = tk.Frame(card, bg=bg)
        row4.grid(row=4, column=1, columnspan=2, sticky="w", padx=(12, 0), pady=(8, 0))
        self.var_sens = tk.StringVar(value="Hough")
        self.cmb_sens = ttk.Combobox(row4, textvariable=self.var_sens, state="readonly",
                                     width=12, values=("Hough", "Radon"))
        self.cmb_sens.pack(side="left")
        UI.Tooltip(self.cmb_sens,
                   "Hough：默认，渐进概率霍夫变换（3σ 播种，低误报，适合含地景或亮星画面）\n"
                   "Radon：暗弱轨迹模式（规划接入 Nir 2018 快速 Radon 变换，当前版本暂用 2σ 低阈值 Hough 过渡）")

        tk.Label(row4, text="背景插值", bg=bg, fg=fg).pack(side="left", padx=(24, 8))
        self.var_interp = tk.StringVar(value=INTERP_LABELS[0])
        self.cmb_interp = ttk.Combobox(row4, textvariable=self.var_interp, state="readonly",
                                       width=22, values=INTERP_LABELS)
        self.cmb_interp.pack(side="left")
        UI.Tooltip(self.cmb_interp,
                   "背景建模（块网格 DBE）的上采样插值方法：\n"
                   "双三次 (cubic)：默认，背景平滑，适合常规星空渐变\n"
                   "双线性 (linear)：无双三次过冲振铃，速度略快\n"
                   "3×3中值+双三次 (median3)：先对 64×64 块网格做 3×3 中值滤波再插值"
                   "（SExtractor BACK_FILTERSIZE=3 策略），可大幅压制亮星/火流星/大面积亮斑引起的负晕")

        # Siril's own dialogs put 应用到序列 as a plain checkbox, not a menu.
        tk.Label(card, text="序列过滤", bg=bg, fg=fg).grid(row=5, column=0, sticky="w",
                                                           pady=(8, 0))
        row5 = tk.Frame(card, bg=bg)
        row5.grid(row=5, column=1, columnspan=2, sticky="w", padx=(12, 0), pady=(8, 0))
        self.var_mode = tk.BooleanVar(value=False)
        self.chk_mode = UI.CheckBox(row5, "应用到序列", variable=self.var_mode,
                                    command=self._on_mode_change)
        self.chk_mode.pack(side="left")
        _seq_tip = ("相邻帧两阶段时序过滤：先剔除静止地景/固定亮线（含赤道仪跟踪引起的地景平移，"
                    "见「地景平移 px」），再剔除沿拟合弧线连续移动的卫星或飞机。")
        UI.Tooltip(self.chk_mode.lbl, _seq_tip)
        UI.Tooltip(self.chk_mode.box, _seq_tip)

        # -- selection toolbar, Siril frame-list style ----------------------
        tbar = tk.Frame(wrap, bg=bg)
        tbar.grid(row=4, column=0, sticky="ew", pady=(8, 6))

        self.btn_sel_none = ttk.Button(tbar, image=self._ico["none"],
                                       style="Icon.TButton",
                                       command=lambda: self._set_all_keep(False))
        self.btn_sel_none.pack(side="left")
        UI.Tooltip(self.btn_sel_none, "取消勾选表格里的全部候选（会清除已有勾选）")

        self.btn_sel_all = ttk.Button(tbar, image=self._ico["all"],
                                      style="Icon.TButton",
                                      command=lambda: self._set_all_keep(True))
        self.btn_sel_all.pack(side="left", padx=(4, 0))
        UI.Tooltip(self.btn_sel_all, "勾选表格里的全部候选（会覆盖已有勾选）")

        self.btn_sel_toggle = ttk.Button(tbar, image=self._ico["toggle"],
                                         style="Icon.TButton",
                                         command=self._toggle_selected)
        self.btn_sel_toggle.pack(side="left", padx=(4, 0))
        UI.Tooltip(self.btn_sel_toggle, "把选中的行在「勾选 / 不勾选」之间切换")

        self.var_show_removed = tk.BooleanVar(value=True)
        self.chk_show_removed = UI.CheckBox(tbar, "显示剔除项",
                                            variable=self.var_show_removed,
                                            command=self._apply_filter)
        self.chk_show_removed.pack(side="left", padx=(16, 0))
        UI.Tooltip(self.chk_show_removed.lbl,
                   "显示被序列过滤剔除的候选：灰色行，默认不勾选，随时可以勾回")

        self.btn_export = ttk.Button(tbar, text="导出勾选项…", style="Small.TButton",
                                     command=self.export_selected)
        self.btn_export.pack(side="right")
        UI.Tooltip(self.btn_export, "把勾选的候选写成 CSV + JSON，直接存到 Siril 工作目录")

        self.lbl_count = tk.Label(tbar, text="", bg=bg, fg=dim, font=(fam, 8))
        self.lbl_count.pack(side="right", padx=(0, 14))

        # the old "only the pass-row" action stays, but as a utility on the right
        self.btn_sel_pass = ttk.Button(tbar, text="仅选通过项", style="Small.TButton",
                                       command=lambda: self._set_all_keep(None))
        self.btn_sel_pass.pack(side="right", padx=(0, 14))
        UI.Tooltip(self.btn_sel_pass, "只勾选通过序列过滤的候选，被剔除的行不勾选")

        # -- result table ---------------------------------------------------
        box = tk.Frame(wrap, bg=UI.LINE)        # 1 px frame around the table
        box.grid(row=5, column=0, sticky="nsew")
        inner = tk.Frame(box, bg=UI.SUNKEN)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        inner.columnconfigure(0, weight=1)
        inner.rowconfigure(0, weight=1)

        cols = ("frame", "file", "len", "ang", "med", "cont", "w", "seq")
        self.tree = ttk.Treeview(inner, columns=cols, show="tree headings", height=7)
        self.tree.heading("#0", text="保留", anchor="center")
        self.tree.column("#0", width=52, minwidth=44, stretch=False, anchor="center")
        # The sum of the requested column widths is the window's requested width.
        # 754 px here pushed the plugin to 805 px against its 720 px minimum, so
        # "file" - the only stretch column - asks for 120 px and grows into
        # whatever the window has to spare once it is open.
        for c, t, w, anchor in (("frame", "帧", 50, "center"),
                                ("file", "文件", 120, "w"),
                                ("len", "长度 px", 76, "e"),
                                ("ang", "角度", 54, "e"),
                                ("med", "中位 σ", 64, "e"),
                                ("cont", "连续性", 66, "e"),
                                ("w", "宽度 px", 66, "e"),
                                ("seq", "序列判定", 84, "center")):
            self.tree.heading(c, text=t, anchor=anchor)
            self.tree.column(c, width=w, minwidth=40, stretch=(c == "file"),
                             anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")

        self.vsb = ttk.Scrollbar(inner, orient="vertical", command=self.tree.yview)
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=self.vsb.set)

        self.tree.tag_configure("seq", foreground=UI.REMOVED)
        self.tree.bind("<Double-1>", lambda _e: self.open_selected())
        # single click on the check column toggles the keep mark
        self.tree.bind("<Button-1>", self._on_tree_click)

        # -- status ---------------------------------------------------------
        st = tk.Frame(wrap, bg=bg)
        st.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        st.columnconfigure(0, weight=1)
        self.lbl_status = tk.Label(st, text="就绪", bg=bg, fg=dim, font=(fam, 8),
                                   anchor="w")
        self.lbl_status.grid(row=0, column=0, sticky="w")
        self.bar = UI.LineBar(st, width=220, height=4)
        self.bar.grid(row=0, column=1, sticky="e", padx=(12, 0))

        # -- bottom actions -------------------------------------------------
        bot = tk.Frame(wrap, bg=bg)
        bot.grid(row=7, column=0, sticky="ew", pady=(8, 0))
        bot.columnconfigure(4, weight=1)

        self.btn_stop = ttk.Button(bot, text="停止", command=self.stop_scan,
                                   state="disabled", width=8)
        self.btn_stop.grid(row=0, column=0, sticky="w")
        self.btn_overlay = ttk.Button(bot, text="叠加勾选候选", command=self.overlay_all,
                                      width=13)
        self.btn_overlay.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.btn_open = ttk.Button(bot, text="在 Siril 中打开所选",
                                   command=self.open_selected)
        self.btn_open.grid(row=0, column=2, sticky="w", padx=(8, 0))
        self.btn_scan = ttk.Button(bot, text="开始扫描", style="Primary.TButton",
                                   command=self.start_scan, width=14)
        self.btn_scan.grid(row=0, column=5, sticky="e")
        if not HAVE_SIRIL or self.siril is None:
            # no IPC, nothing to draw on
            self.btn_open.configure(state="disabled")
            self.btn_overlay.configure(state="disabled")

    # -- small layout helpers ---------------------------------------------

    def _param_row(self, parent, row, key, label, lo, hi, dflt, step, fmt, command=None):
        tk.Label(parent, text=label, bg=UI.BG, fg=UI.FG).grid(
            row=row, column=0, sticky="w", pady=4)
        w = UI.ValueSlider(parent, lo=lo, hi=hi, step=step, value=dflt, fmt=fmt, command=command)
        w.grid(row=row, column=1, columnspan=2, sticky="ew", padx=(12, 0), pady=4)
        self.vars[key] = w

    def _set_status(self, text):
        self.lbl_status.configure(text=text)

    @staticmethod
    def _short(text, n=76):
        """Keep a long sequence name from pushing the buttons out of the row."""
        return text if len(text) <= n else text[:n - 1] + "…"

    # -- target ------------------------------------------------------------

    def refresh_target(self):
        """Show what Siril has on screen right now - one frame, never the count."""
        if self.busy:
            return
        if self.siril is None:
            self.lbl_target.configure(text="未连接 Siril", fg=UI.DIM)
            self._set_status("未连接 Siril，无法读取目标")
            return
        self.lbl_target.configure(text="读取中…", fg=UI.DIM)
        threading.Thread(target=self._resolve_worker, daemon=True).start()

    def _resolve_worker(self):
        try:
            is_seq, fn = peek_target(self.siril)
        except Exception:               # noqa: BLE001
            is_seq, fn = False, None
        sug = None
        if fn and _CORE is not None:
            # Only a hint; never trigger the OpenCV install from a background thread
            # the user did not start. Before the first scan there is no core yet, so
            # the first scan's params() does the installing and the next 刷新 fills this in.
            try:
                sug = _CORE.suggest_shift(_CORE.read_header(fn))
            except Exception:           # noqa: BLE001 - JPEG / TIFF / unreadable: no hint, stay 0
                sug = None
        self.q.put(("target", is_seq, fn, sug))

    def _on_target(self, is_seq, fn, shift_hint=None):
        self._shift_auto = shift_hint
        if fn:
            self.lbl_target.configure(text=self._short(os.path.basename(fn)), fg=UI.FG)
            self._set_status(f"Siril 当前打开的是{'序列' if is_seq else '单帧图像'}")
            if shift_hint and not self._shift_user:
                _drift, sug, note = shift_hint
                if sug > 0:
                    self.vars["shift"].set(sug, notify=False)
                    self._set_status(f"地景平移按 FITS 头填入：{note}")
        elif is_seq:
            self.lbl_target.configure(text="未打开图像", fg=UI.DIM)
            self._set_status("Siril 当前打开的是序列，但读不到帧文件名")
        else:
            self.lbl_target.configure(text="未打开图像", fg=UI.DIM)
            self._set_status("Siril 未打开图像或序列")

    def _siril_wd(self):
        """Where exports go: Siril's working directory."""
        wd = self.workdir
        if wd and os.path.isdir(wd) and os.access(wd, os.W_OK):
            return wd
        return None

    def _sequence_open(self):
        return sequence_open(self.siril)

    # -- scan --------------------------------------------------------------

    def params(self):
        """Detection parameters.

        Hough (default) runs 3-sigma PPHT seeding. Radon is the faint-trail mode:
        planned to implement Nir et al. (2018) Fast Radon Transform; currently backed
        by the 2-sigma faint Hough preset until FRT is integrated.

        This is where cv2 is first needed, so it is where the OpenCV install
        happens (core()): on the UI thread, on the user's click, with the
        status line saying so. Raises CoreUnavailable if that fails.
        """
        M = core(status=self._set_status)
        interp = INTERP_MAP.get(self.var_interp.get(), "cubic")
        if self.var_sens.get() == "Radon":
            return M.Params.faint(sag_max=float(self.vars["sag"].get()) / 100.0,
                                  snr_min=min(20.0, float(self.vars["snr"].get())),
                                  interp=interp)
        return M.Params(sigma=3.0,                       # seeding only, not a decision
                        cont_min=0.90,                   # fixed: not worth a knob
                        snr_min=float(self.vars["snr"].get()),
                        sag_max=float(self.vars["sag"].get()) / 100.0,
                        interp=interp)

    def start_scan(self):
        if self.busy:
            return
        if self.siril is None:
            messagebox.showwarning("Meteor Scan", "未连接 Siril，无法扫描。")
            return
        for vs in self.vars.values():       # accept a typed, not yet committed number
            vs.commit()
        # The first scan may have to install OpenCV first; that takes minutes on
        # a slow link, so say so and keep the button from being clicked again.
        self.btn_scan.configure(state="disabled")
        self._set_status("正在准备检测引擎…")
        self.root.update_idletasks()
        try:
            p = self.params()
        except CoreUnavailable as e:
            messagebox.showerror("Meteor Scan", str(e))
            self._set_status("OpenCV 不可用，扫描未开始")
            self.btn_scan.configure(state="normal")
            return
        min_len = float(self.vars["minlen"].get())
        seq_mode = bool(self.var_mode.get())
        if seq_mode and not self._sequence_open():
            self.var_mode.set(False)
            messagebox.showwarning("Meteor Scan", "Siril 未加载序列")
            self.btn_scan.configure(state="normal")
            return
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.failed.clear()
        self.warned.clear()
        self.keep = {}
        self.busy = True
        self.cancel.clear()
        self._scan_total = 0
        self.btn_scan.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.bar.set(0.0)
        self._set_status("正在读取 Siril 目标…")

        threading.Thread(target=self._work, daemon=True,
                         args=(p, min_len, seq_mode)).start()

    def _work(self, p, min_len, seq_mode):
        done = 0
        results: dict[int, dict] = {}
        try:
            # Resolve here, not at window open: the user may have switched the
            # sequence (or the selected frame) while the window was sitting there.
            target = resolve_target(self.siril)
            if target is None:
                self.q.put(("alert", "Siril 未打开图像或序列"))
                self.q.put(("abort",))
                return
            if seq_mode and target.kind != "sequence":
                self.q.put(("alert", "Siril 未加载序列"))
                self.q.put(("abort",))
                return
            self.q.put(("total", len(target)))
            if target.kind == "sequence":
                self.q.put(("status", "读取序列帧列表…"))
            use_ipc = not target.ensure_paths(self.siril, self._fn_progress, self.cancel)
            if use_ipc:
                if self.siril is None:
                    raise RuntimeError("没有可读的文件列表，且未连接 Siril")
                self.q.put(("status", "像素模式：逐帧从 Siril 取数据，较慢"))
                for f in target.frames:
                    if self.cancel.is_set():
                        break
                    arr = self.siril.get_seq_frame_pixeldata(f, preview=False)
                    _, r = scan_frame_array((f, arr, min_len, p))
                    results[f] = r
                    done += 1
                    self.q.put(("row", f, r, done))
            else:
                paths = target.paths
                jobs = [(i, path, min_len, p) for i, path in enumerate(paths)]
                # chunks keep the order tidy and let "停止" bite within a few
                # frames instead of after the whole 600-frame queue
                with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                    for start in range(0, len(jobs), 12):
                        if self.cancel.is_set():
                            break
                        for i, r in ex.map(scan_one, jobs[start:start + 12]):
                            if self.cancel.is_set():
                                break
                            results[i] = r
                            done += 1
                            self.q.put(("row", i, r, done))
            if seq_mode and results and not self.cancel.is_set():
                self.q.put(("status", "序列过滤：比对相邻帧…"))
                try:
                    self._filter(results, p, target)
                    self.q.put(("filtered", results))
                except Exception as e:          # noqa: BLE001 - keep the raw rows
                    self.q.put(("status", f"序列过滤失败：{e}"))
        except Exception:                       # noqa: BLE001
            self.q.put(("error", traceback.format_exc()))
        else:
            self.q.put(("done", done))

    def _fn_progress(self, a, b):
        self.q.put(("status", f"读取帧列表 {a}/{b}"))

    def _filter(self, results, p, target):
        """filter_sequence() over everything the scan found.

        scan_one() hands back the residual of every frame that has candidates;
        the neighbours of those frames are loaded here (a few per night) - on
        the worker thread, so the window stays responsive.
        """
        M = core()
        cands = {i: r["candidates"] for i, r in results.items() if r["candidates"]}
        nrs = {i: r.get("nr") for i, r in results.items() if r.get("nr") is not None}
        n_total = len(target)
        for j in {i for c in cands for i in (c - 1, c + 1)}:
            if j in nrs or not (0 <= j < n_total):
                continue
            try:
                if target.paths:
                    nrs[j] = M.prepare_frame(target.paths[j], p)["nr"]
                elif self.siril is not None:
                    arr = self.siril.get_seq_frame_pixeldata(target.frames[j], preview=False)
                    nrs[j] = M.prepare_array(arr, p)["nr"]
            except Exception:               # noqa: BLE001 - an unreadable neighbour is skipped
                pass
        return M.filter_sequence(cands, lambda i: nrs.get(i), p,
                                 M.SeqParams(shift=float(self.vars["shift"].get())
                                             / p.binning))

    def _on_mode_change(self):
        """A sequence filter is meaningless without a loaded sequence.

        Checked live, not from the label: the user may have closed the sequence
        or loaded a single image since the window was refreshed.
        """
        if self.var_mode.get() and not self._sequence_open():
            self.var_mode.set(False)
            messagebox.showwarning("Meteor Scan", "Siril 未加载序列")
            return
        # the mode only matters once results exist: a finished scan cannot be
        # re-filtered without the residuals, so tell the user to rescan.
        if self.rows:
            self._set_status("应用范围已更改，请重新扫描以生效")
        elif self.var_mode.get():
            px = float(self.vars["shift"].get())
            extra = f"，地景平移 ±{px:.0f} px" if px > 0 else ""
            self._set_status(f"已启用序列过滤{extra}")

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "row":
                    _, i, r, done = msg
                    self._add_rows(i, r)
                    self.bar.set(done / max(self._scan_total or done, 1))
                elif kind == "total":
                    self._scan_total = msg[1]
                    self.bar.set(0.0)
                    self._set_status(f"扫描 {msg[1]} 帧…")
                elif kind == "target":
                    self._on_target(msg[1], msg[2], msg[3] if len(msg) > 3 else None)
                elif kind == "status":
                    self._set_status(msg[1])
                elif kind == "alert":
                    messagebox.showwarning("Meteor Scan", msg[1])
                elif kind == "abort":
                    self._aborted()
                elif kind == "filtered":
                    self._rebuild(msg[1])
                elif kind == "done":
                    self._finished(msg[1])
                elif kind == "error":
                    self._failed(msg[1])
        except queue.Empty:
            pass
        except tk.TclError:                 # window closed mid-scan
            return
        try:
            self._update_count()
            self.root.after(90, self._poll)
        except tk.TclError:
            return

    def _finished(self, done):
        self.busy = False
        self.btn_scan.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.bar.set(1.0)
        if self.cancel.is_set():
            self._set_status(f"已停止（停在 {done} 帧，结果保留）")
            return
        self._finish_status()

    def _aborted(self):
        self.busy = False
        self.btn_scan.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.bar.set(0.0)
        self._set_status("已取消：没有可扫描的目标")

    def _failed(self, tb):
        self.busy = False
        self.btn_scan.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        messagebox.showerror("Meteor Scan", tb[-1500:])

    def _rebuild(self, results):
        """Re-populate the table after the sequence filter annotated the rows."""
        failed, warned = list(self.failed), list(self.warned)   # don't log twice
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.keep.clear()
        for i in sorted(results):
            self._add_rows(i, results[i])
        self.failed[:] = failed
        self.warned[:] = warned
        self._apply_filter()

    def _finish_status(self):
        hits = len({row[0] for row in self.rows})
        n_kept = sum(1 for k in self.keep.values() if k)
        n_rm = sum(1 for row in self.rows if row[1].get("seq"))
        msg = f"完成：{hits} 帧有候选" if hits else "完成：没有候选"
        if self.var_mode.get() and n_rm:
            msg += f"；序列过滤剔除 {n_rm} 条，保留 {n_kept} 条（可勾回）"
        if self.failed:
            msg += f"；{len(self.failed)} 帧读取失败"
        if self.warned:
            msg += f"；{len(self.warned)} 帧是 8 位位图（噪声模型失配，仅供参考）"
        self._set_status(msg)

    def _add_rows(self, i, r):
        if r.get("warn"):
            self.warned.append(os.path.basename(r.get("path") or "?"))
        if r.get("error"):
            self.failed.append(f"{os.path.basename(r.get('path') or '?')}: {r['error']}")
            return
        if not r["candidates"]:
            return
        name = os.path.basename(r["path"]) if r.get("path") else f"frame {i}"
        for c in r["candidates"]:
            ang = float(np.degrees(np.arctan2(c["y2"] - c["y1"], c["x2"] - c["x1"])) % 180)
            seq = c.get("seq") or ""
            tag = {"static": "静止", "ray": "连续轨迹"}.get(seq, "")
            keep = not seq
            item = self.tree.insert("", "end",
                                    image=(self._chk_on if keep else self._chk_off),
                                    values=(i, name, f"{c['length_px']:.0f}", f"{ang:.0f}",
                                            f"{c['med']:.1f}", f"{c['cont']:.2f}",
                                            f"{c.get('width', 0):.1f}", tag))
            self.keep[item] = keep
            self.rows.append((i, c, r.get("path"), item))
            if seq:
                self.tree.item(item, tags=("seq",))

    def _mark_keep(self, item):
        self.tree.item(item, image=(self._chk_on if self.keep.get(item)
                                    else self._chk_off))

    def _refresh_keep_marks(self):
        for item in self.keep:
            if self.tree.exists(item):
                self._mark_keep(item)

    def _on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        if self.tree.identify_column(event.x) != "#0":
            return
        item = self.tree.identify_row(event.y)
        if item and item in self.keep:
            self.keep[item] = not self.keep[item]
            self._mark_keep(item)
            self._update_count()

    def _set_all_keep(self, value):
        """True = all, False = none, None = only what the sequence filter kept."""
        if not self.rows:
            return
        if value is not None:
            # Both wipe whatever the user has ticked by hand, so ask first -
            # same behaviour as Siril's include-all / exclude-all buttons.
            n = len(self.rows)
            msg = (f"勾选全部 {n} 条候选？\n已有勾选会被覆盖。" if value else
                   f"取消全部 {n} 条候选的勾选？\n已有选择会被清除。")
            if not messagebox.askyesno("Meteor Scan", msg):
                return
        for item in self.keep:
            if value is None:
                self.keep[item] = not self.tree.item(item, "tags")
            else:
                self.keep[item] = value
        self._refresh_keep_marks()
        self._update_count()

    def _toggle_selected(self):
        """Flip the check mark of every selected row (Siril's third button)."""
        sel = self.tree.selection()
        if not sel:
            self._set_status("先在表格里选中行，再点这个按钮")
            return
        n = 0
        for item in sel:
            if item in self.keep:
                self.keep[item] = not self.keep[item]
                self._mark_keep(item)
                n += 1
        self._update_count()
        if n:
            self._set_status(f"已切换 {n} 行的勾选")

    def _update_count(self):
        total = len(self.rows)
        if not total:
            self.lbl_count.configure(text="")
            return
        checked = sum(1 for row in self.rows if self.keep.get(row[3]))
        self.lbl_count.configure(text=f"已选 {checked} / {total}")

    def _apply_filter(self):
        """Hide or show the rows the sequence filter removed."""
        for (i, c, path, item) in self.rows:
            if not self.tree.exists(item):
                continue
            if c.get("seq") and not self.var_show_removed.get():
                self.tree.detach(item)
            else:
                self.tree.reattach(item, "", "end")

    def _selected_cands(self):
        return [(i, c, path) for (i, c, path, item) in self.rows
                if self.keep.get(item) and self.tree.exists(item)]

    def export_selected(self, _event=None):
        """Write the checked rows to CSV and JSON, next to each other."""
        sel = self._selected_cands()
        if not sel:
            messagebox.showinfo("Meteor Scan", "没有勾选任何候选")
            return
        wd = self._siril_wd()
        if wd is None:
            messagebox.showerror("Meteor Scan",
                                 "无法与 Siril 通信或工作目录不可写，不能导出")
            return
        base = os.path.join(wd, "meteor_candidates.csv")
        k = 1
        while os.path.exists(base) or os.path.exists(base[:-4] + ".json"):
            base = os.path.join(wd, f"meteor_candidates_{k}.csv")
            k += 1
        p = self.params()
        meta = dict(plugin_version=VERSION,
                    algorithm=self.var_sens.get(),
                    mode="应用到序列" if self.var_mode.get() else "仅单帧",
                    min_len_px=float(self.vars["minlen"].get()),
                    landscape_shift_px=float(self.vars["shift"].get()),
                    params=dataclasses.asdict(p))
        rows = []
        for i, c, path in sel:
            rows.append(dict(frame=i, file=os.path.basename(path) if path else f"frame {i}",
                             x1=int(c["x1"]), y1=int(c["y1"]), x2=int(c["x2"]), y2=int(c["y2"]),
                             length_px=round(float(c["length_px"]), 1),
                             angle_deg=round(float(np.degrees(np.arctan2(c["y2"] - c["y1"], c["x2"] - c["x1"])) % 180), 2),
                             med_sigma=round(float(c["med"]), 3), p10_sigma=round(float(c["p10"]), 3),
                             cont=round(float(c["cont"]), 3), width_px=round(float(c.get("width", 0)), 2),
                             snr_int=round(float(c.get("snr_int", 0)), 1),
                             sag_pct=c.get("sag_pct"), seq=c.get("seq") or ""))
        try:
            with open(base, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
            js = base[:-4] + ".json" if base.lower().endswith(".csv") else base + ".json"
            with open(js, "w", encoding="utf-8") as fh:
                json.dump(dict(meta=meta, candidates=rows), fh, ensure_ascii=False, indent=1)
        except Exception as e:              # noqa: BLE001
            messagebox.showerror("Meteor Scan", f"导出失败：\n{e}")
            return
        self._set_status(f"已导出 {len(rows)} 条 -> {base} (+ .json)")

    # -- overlay -----------------------------------------------------------
    # sirilpy exposes the display overlay: siril.overlay_add_polygon() draws on top of
    # the image in Siril itself. Nothing is written to disk, and the user can toggle
    # or clear it with the overlay button in the GUI. That is the answer to "let Siril
    # draw it" — no need to shell out a marked copy of the frame.

    def _cand_polygon(self, cand, pad=7.0, color=0xFFAA00FF, legend=None):
        from sirilpy.models import FPoint, Polygon
        x1, y1 = float(cand["x1"]), float(cand["y1"])
        x2, y2 = float(cand["x2"]), float(cand["y2"])
        dx, dy = x2 - x1, y2 - y1
        n = max((dx * dx + dy * dy) ** 0.5, 1e-6)
        nx, ny = -dy / n * pad, dx / n * pad
        pts = [(x1 - nx, y1 - ny), (x2 - nx, y2 - ny),
               (x2 + nx, y2 + ny), (x1 + nx, y1 + ny)]
        return Polygon(points=[FPoint(float(x), float(y)) for x, y in pts],
                       color=color, fill=False, legend=legend)

    def _draw_candidates(self, cands, highlight=None):
        """Draw every candidate on Siril's overlay; highlight one in red.

        Coordinates are top-down image pixels, same as boxselect — verified by
        cropping a candidate's own box and getting that feature back.
        """
        try:
            self.siril.overlay_clear_polygons()
        except Exception:                   # noqa: BLE001
            return False
        # Siril's own star overlay (the green dots and labels from findstar / Dynamic
        # PSF) is cleared as well: the request was for our boxes only.
        try:
            self.siril.cmd("clearstar")
        except Exception:                   # noqa: BLE001
            pass
        # keep the highlighted one inside the 200-polygon budget
        if highlight is not None:
            cands = [highlight] + [c for c in cands if c is not highlight]
        for i, c in enumerate(cands[:200]):
            sel = highlight is not None and c is highlight
            try:
                self.siril.overlay_add_polygon(self._cand_polygon(
                    c, pad=9.0 if sel else 7.0,
                    color=0xFF3322FF if sel else 0xFFAA00FF,
                    legend=f"{i + 1}"))
            except Exception as e:          # noqa: BLE001
                self._set_status(f"叠加失败：{e}")
                return False
        return True

    def overlay_all(self):
        """Mark every checked candidate of the first checked frame on Siril's overlay."""
        if self.siril is None or not self.rows:
            messagebox.showinfo("Meteor Scan", "先跑一次扫描")
            return
        sel = self._selected_cands()
        if not sel:
            messagebox.showinfo("Meteor Scan", "没有勾选任何候选")
            return
        path = sel[0][2]
        if not path or not os.path.isfile(path):
            messagebox.showwarning("Meteor Scan", "找不到该帧文件")
            return
        cands = [c for (_, c, pth) in sel if pth == path]
        try:
            cur = None
            try:
                cur = self.siril.get_image_filename()
            except Exception:               # noqa: BLE001
                cur = None
            if not (cur and os.path.normcase(os.path.abspath(cur))
                    == os.path.normcase(os.path.abspath(path))):
                self.siril.cmd("load", f'"{path}"')
            if self._draw_candidates(cands):
                self._set_status(f"已在 Siril 叠加层标出 {len(cands)} 条勾选候选（不写文件）")
        except Exception as e:              # noqa: BLE001
            messagebox.showerror("Meteor Scan", f"叠加失败：\n{e}")

    def stop_scan(self):
        self.cancel.set()
        self._set_status("正在停止…")

    # -- actions -----------------------------------------------------------

    def open_selected(self):
        sel = self.tree.selection()
        if not sel or self.siril is None:
            return
        item = sel[0]
        row = next((r for r in self.rows if r[3] == item), None)
        if row is None:                      # tree and rows can drift apart mid-scan
            return
        i, cand, path, _ = row
        if path is None:
            messagebox.showinfo("Meteor Scan", "该帧没有对应文件，无法在 Siril 中打开")
            return
        if not os.path.isfile(path):
            messagebox.showwarning("Meteor Scan", f"文件已不在这里：\n{path}")
            return
        try:
            self._open_and_mark(path, cand)
        except Exception as e:              # noqa: BLE001
            messagebox.showerror("Meteor Scan", f"无法打开：\n{e}\n\n{path}")

    def _open_and_mark(self, path, cand):
        """Load the frame if needed, then box the candidate so it shows up in Siril.

        Two things matter: the path must be quoted (sirilpy joins arguments without
        quoting, so a path containing a space arrives as two arguments), and
        boxselect takes top-down coordinates, the same as the detector.
        """
        cur = None
        try:
            cur = self.siril.get_image_filename()
        except Exception:                   # noqa: BLE001
            cur = None
        same = bool(cur) and (os.path.normcase(os.path.abspath(cur))
                              == os.path.normcase(os.path.abspath(path)))
        if not same:
            self.siril.cmd("load", f'"{path}"')

        try:
            hdr = self.siril.get_image_fits_header("dict") or {}
            h = int(hdr.get("NAXIS2", 0) or 0)
            w_img = int(hdr.get("NAXIS1", 0) or 0)
        except Exception:                   # noqa: BLE001
            h = w_img = 0

        pad = 15
        x0 = max(0, int(min(cand["x1"], cand["x2"])) - pad)
        x1 = int(max(cand["x1"], cand["x2"])) + pad
        y0 = max(0, int(min(cand["y1"], cand["y2"])) - pad)
        y1 = int(max(cand["y1"], cand["y2"])) + pad
        w = max(30, x1 - x0)
        hh = max(30, y1 - y0)
        # No y flip: boxselect/crop use the same top-down rows as the detector.
        # Verified by cropping a candidate's own box with siril-cli: the crop shows
        # exactly that feature. The earlier flip (copied from the FITS CSV convention,
        # where findstar reports bottom-up) put the box at the mirrored position.
        y_sel = y0
        # boxselect rejects a box that leaves the frame, so clamp to the image
        if w_img:
            x0 = min(x0, max(0, w_img - 1))
            w = min(w, w_img - x0)
        if h:
            y_sel = min(max(0, y_sel), max(0, h - 1))
            hh = min(hh, h - y_sel)
        try:
            self.siril.cmd("boxselect", str(x0), str(y_sel), str(max(1, w)), str(max(1, hh)))
        except Exception:                   # noqa: BLE001 - older siril may not have it
            pass
        # mark the whole frame's checked candidates, the picked one in red
        others = [c for (i, c, pth, item) in self.rows
                  if pth == path and (self.keep.get(item) or c is cand)]
        self._draw_candidates(others, highlight=cand)


def main():
    if not HAVE_TK:
        raise SystemExit("this python has no tkinter; Siril's own venv does")

    root = tk.Tk()
    root.withdraw()                     # no white flash before the theme lands
    UI.apply_theme(root)
    ico = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "assets", "icon.ico")
    if os.path.exists(ico):
        try:
            root.iconbitmap(default=ico)     # Windows picks the right size
        except tk.TclError:
            pass
    try:
        root._icon = UI.app_icon(root, 32)   # keep a reference or Tk drops it
        root.iconphoto(True, root._icon)
    except tk.TclError:
        pass
    Plugin(root)

    # centre on screen, clamped to what the display actually has
    root.update_idletasks()
    w = min(880, root.winfo_screenwidth() - 60)
    h = min(600, root.winfo_screenheight() - 90)
    x = max(0, (root.winfo_screenwidth() - w) // 2)
    y = max(0, (root.winfo_screenheight() - h) // 2 - 30)
    root.geometry(f"{w}x{h}+{x}+{y}")
    root.deiconify()
    root.lift()
    # Siril starts us from a background process, so Windows may keep the new
    # window behind it. Flash on top for a moment, then behave like a normal
    # window again (GXT is not always-on-top either).
    try:
        root.attributes("-topmost", True)
        root.after(250, lambda: root.attributes("-topmost", False))
    except tk.TclError:
        pass
    root.mainloop()


if __name__ == "__main__":
    main()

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
  the original file rather than a processed buffer. A FITSEQ (one file holding every
  frame as its own HDU) is read straight from that file one HDU at a time
  (meteor_scan.read_fitseq_frame). Falls back to get_seq_frame_pixeldata() for SER.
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
import re
import shutil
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

VERSION = "0.5.2"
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

    Three ways a sequence's pixels can be reached, in order of preference:
    * regular sequence: one file per frame (`paths`, from Siril);
    * FITSEQ: one container file holding every frame (`container`, plus each
      frame's HDU index = the frame's filenum, see ensure_paths);
    * SER / anything else: pixels pulled from Siril frame by frame (`pixel`).
    """

    def __init__(self, kind, label, paths, frames=None, seq_type=None,
                 seqname=None):
        self.kind = kind                # 'sequence' | 'image'
        self.label = label
        self.paths = paths              # list[str] or None until resolved / pixel mode
        self.frames = frames if frames is not None else (list(range(len(paths or []))))
        self.seq_type = seq_type        # sirilpy SequenceType value, None = unknown
        self.seqname = seqname          # the S-line name (may carry a directory)
        self.container = None           # FITSEQ container path once located
        self.hdus = None                # frame index -> HDU index in the container
        # 'pixel' is only set once resolution actually failed: a sequence starts
        # out unknown, not in fallback mode.
        self.pixel = False

    def __len__(self):
        return len(self.paths) if self.paths is not None else len(self.frames)

    def _fitseq(self, siril):
        """Locate the FITSEQ container. True when the frames can be read from it."""
        wd = None
        try:
            wd = siril.get_siril_wd()
        except Exception:               # noqa: BLE001 - older sirilpy
            wd = None
        cont = _locate_container(self.seqname or self.label, wd or os.getcwd(),
                                 SEQ_FITSEQ)
        if not cont:
            return False
        try:
            n_hdu = len(core().fitseq_index(cont))
        except Exception:               # noqa: BLE001 - truncated / corrupt header
            n_hdu = -1
        if n_hdu <= 0:
            # A known FITSEQ whose container has no readable index (truncated or
            # corrupt) keeps the container: then every frame fails in
            # read_fitseq_frame() with the container named, which is the truth.
            # Falling back to pixel mode would hide that behind a Siril IPC error.
            if self.seq_type != SEQ_FITSEQ:
                return False
        elif any(i < 0 or i >= n_hdu for i in self.frames):
            # For a FITSEQ Siril maps frame i to the HDU with the same number as
            # the frame's filenum; readseqfile() writes I lines 0..n-1 for a
            # sequence without a selection, so the two agree. A frame beyond the
            # container means the index is not the filenum (a filtered
            # sequence): pixel mode.
            return False
        self.container = cont
        self.hdus = {i: i for i in self.frames}
        return True

    def ensure_paths(self, siril, on_progress=None, cancel=None):
        """Resolve how to reach the frames.

        Returns True when each frame has a file (regular sequence -> `paths`,
        FITSEQ -> `container`); False -> pixels from Siril (`pixel`).
        """
        if self.paths is not None or self.container is not None:
            return True
        if self.pixel or siril is None or self.kind != "sequence":
            return False
        if self.seq_type == SEQ_FITSEQ:
            # No per-frame files at all: every frame is an HDU of the container.
            # Without the container there is nothing to read from disk -> pixels.
            if self._fitseq(siril):
                return True
            self.pixel = True
            return False
        paths = []
        n = len(self.frames)
        for k, i in enumerate(self.frames):
            if cancel is not None and cancel.is_set():
                return False
            try:
                fn = siril.get_seq_frame_filename(i)
            except Exception:           # noqa: BLE001 - SER / no per-frame files
                paths = None
                break
            paths.append(fn)
            if on_progress is not None and (k % 20 == 0 or k == n - 1):
                on_progress(k + 1, n)
        if paths is not None and all(paths) and \
                len({os.path.basename(p) for p in paths}) == len(paths):
            # A sequence whose type was not reported (older sirilpy) is a FITSEQ
            # when get_seq_frame_filename() returns a synthesized name
            # (seqname_<i>.ext) that is not on disk; its frames are HDUs of the
            # container. A regular sequence keeps the file list even if a
            # frame's file has gone missing: it is reported as a failed frame,
            # like any unreadable one.
            suspect = (self.seq_type is None
                       and not any(os.path.isfile(p) for p in paths))
            if suspect and self._fitseq(siril):
                return True
            if self.seq_type != SEQ_SER or not suspect:
                self.paths = paths
                # frames stay as given: a one-frame target of a sequence carries
                # the frame's real index, not 0.
                return True
        if self.seq_type is None and self._fitseq(siril):
            return True
        # SER / anything else: pixel-data fallback
        self.pixel = True
        return False


_SEQ_HEADER = "!4q3Q4qdQqQq"          # layout of GET_SEQ, see sirilpy.get_seq()


def _seq_info(siril):
    """Sequence metadata from ONE GET_SEQ request, or None.

    sirilpy.get_seq() fetches imgdata, regdata and stats for every frame - three
    round-trips each, minutes on 600 frames. Those fields float AFTER the header
    in the same response, so one private request is enough. The sequence name
    follows the header as a null-terminated UTF-8 string.
    """
    try:
        from sirilpy.enums import _Command
        resp = siril._request_data(_Command.GET_SEQ)
        size = struct.calcsize(_SEQ_HEADER)
        v = struct.unpack(_SEQ_HEADER, resp[:size])
        seqname = resp[size:].split(b"\x00", 1)[0].decode("utf-8", "replace")
    except Exception:                   # noqa: BLE001 - older / changed sirilpy
        return None
    n, beg, cur = int(v[0]), int(v[9]), int(v[15])
    if n <= 0:
        return None
    # seq->current is a 0-based frame index (seq_load_image() sets it from the
    # index it was given, and the frame list highlights COLUMN_INDEX - 1). The
    # negative values RESULT_IMAGE / UNRELATED_IMAGE / SCALED_IMAGE (-1 / -2 /
    # -3) mean a single image is on screen while the sequence stays loaded, so
    # no frame of the sequence is displayed.
    idx = cur if 0 <= cur < n else -1
    return dict(number=n, selnum=int(v[1]), fixed=int(v[2]), layers=int(v[3]),
                width=int(v[4]), height=int(v[5]), variable=bool(v[6]),
                reference=int(v[8]), beg=beg, end=int(v[10]), fz=bool(v[12]),
                type=int(v[13]), index=idx, seqname=seqname)


def _seq_state(siril):
    """(frame count, current frame index, -1 if a single image is shown) in ONE
    request, or None."""
    info = _seq_info(siril)
    if info is None:
        return None
    return info["number"], info["index"]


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


def _fitseq_field(siril, info):
    """(container path, frame number in it) for a FITSEQ on screen, else None.

    For a FITSEQ Siril reports a frame "filename" that does not exist
    (seqname_<i><ext>): the frame is an HDU inside the container file. The
    label / shift hint get the container (its first header carries the FITS
    keywords) instead of a fictional path.
    """
    if info is None or info.get("type") != SEQ_FITSEQ:
        return None
    try:
        wd = siril.get_siril_wd()
    except Exception:                   # noqa: BLE001
        wd = None
    cont = _locate_container(info.get("seqname") or "", wd or os.getcwd(), SEQ_FITSEQ)
    if not cont:
        return None
    return cont


def peek_target(siril):
    """(is_sequence, image filename) for what Siril has open right now.

    The label is deliberately not "sequence X, N frames": before the user opts
    into the sequence mode we only show the frame that is on screen. For a
    FITSEQ the "filename" is the container file, since the frames have none.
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
        info = _seq_info(siril)
        if info is not None and info.get("type") == SEQ_FITSEQ:
            cont = _fitseq_field(siril, info)
            if cont:
                return True, cont
        st = (info["number"], info["index"]) if info is not None else None
        if st is None:                  # fall back to the documented (slow) call
            try:
                seq = siril.get_seq()
                n = int(getattr(seq, "number", 0) or 0)
                cur = int(getattr(seq, "current", 0) or 0)
                idx = cur if 0 <= cur < n else -1
            except Exception:           # noqa: BLE001
                n, idx = 0, -1
        else:
            n, idx = st
        if 0 <= idx < n:                # a frame of the sequence is on screen
            try:
                fn = siril.get_seq_frame_filename(idx)
            except Exception:           # noqa: BLE001
                fn = None
    return is_seq, fn


def resolve_target(siril) -> Target | None:
    """Ask Siril what is open. Sequence wins over a single image.

    Only the header is read here; per-frame filenames come later, in the scan
    worker (Target.ensure_paths). A sequence's label is its name, which is
    also what its .smm is called (_cache_stems() looks the name up the same
    way), so a scan and a refresh always agree on the one file.
    """
    if siril is None:
        return None
    if sequence_open(siril):
        info = _seq_info(siril)
        n = info["number"] if info is not None else 0
        if n <= 0:
            try:
                n = int(siril.get_seq().number)
            except Exception:           # noqa: BLE001
                n = 0
        if n > 0:
            name = (info.get("seqname") if info else "") or ""
            return Target("sequence", _seq_base_name(name), None, list(range(n)),
                          seq_type=info.get("type") if info else None,
                          seqname=name)
    try:
        fn = siril.get_image_filename()
    except Exception:                   # noqa: BLE001
        fn = None
    if fn:
        return Target("image", os.path.basename(fn), [fn], [0])
    return None


# ----------------------------------------------------------------- sequence output
# Siril's "apply to sequence" pattern (src/core/processing.c): the result is a
# new sequence named <prefix><original name>, of the same type as the input -
# regular FITS files stay regular FITS files, FITSEQ stays FITSEQ, SER stays
# SER - and only the processed (here: meteor-passing) frames are copied, in
# their original order. The helpers below reproduce that layout without
# touching the loaded sequence's selection state.

SEQ_REGULAR, SEQ_SER, SEQ_FITSEQ = 0, 1, 2          # sirilpy SequenceType values
_FITSEQ_EXTS = (".fit", ".fits", ".fts", ".fit.fz", ".fits.fz", ".fts.fz")
_SEQ_PREFIX_BAD = set("/\\:*?\"<>|'")


def valid_seq_prefix(prefix):
    """None if usable as a new file-name prefix, else the reason it is not."""
    if not prefix:
        return "序列前缀不能为空"
    if any(ch in _SEQ_PREFIX_BAD or ord(ch) < 32 for ch in prefix):
        # ' is not a path character but it terminates the quoted name in the .seq
        # S line, which Siril parses with '%511[^']'
        return "序列前缀不能包含 / \\ : * ? \" < > | ' 等字符"
    if prefix in (".", ".."):
        return "序列前缀无效"
    return None


def _seq_base_name(seqname):
    return seqname.replace("\\", "/").rstrip("/").split("/")[-1]


def _stem_of_frame(path):
    """The .smm stem a FITS sequence falls back to when its name is unknown:
    the frame's file name without its number (light_001.fit -> light_)."""
    stem = os.path.splitext(os.path.basename(path))[0]
    m = re.match(r"^(.*?)(\d+)$", stem)
    return m.group(1) if m else stem


def _smm_stems(kind, seq_label, frame_file, seq_mode):
    """The .smm stem(s) a result is cached under, best first.

    With 应用到序列 on, a sequence scan is cached under the sequence name
    (light_.smm). With it off only the displayed frame is scanned, so the
    result is the single frame's and its file name is the cache name
    (light_002.smm) - which is also the name the same file opened alone
    gets, so the two share the one cache.
    """
    stems = []
    if kind == "sequence" and seq_mode and seq_label:
        base = _seq_base_name(seq_label)
        if base:
            stems.append(base)
    if frame_file:
        stem = (_stem_of_frame(frame_file) if kind == "sequence" and seq_mode
                else os.path.splitext(os.path.basename(frame_file))[0])
        if stem and stem not in stems:
            stems.append(stem)
    return stems


def _strip_seq_ext(name):
    """File name without its FITS extension; .fit.fz is cut as one extension."""
    low = name.lower()
    for ext in _FITSEQ_EXTS:
        if low.endswith(ext) and len(name) > len(ext):
            return name[:len(name) - len(ext)]
    return os.path.splitext(name)[0]


def _fitseq_stems(seq_label, container, frames, seq_mode):
    """The .smm stem(s) of a FITSEQ result, best first.

    With 应用到序列 on the whole sequence is scanned and cached under the
    sequence name (avitest.smm), like any other sequence. With it off only
    one frame is scanned: frames of a FITSEQ have no files of their own, so
    the cache is named after the container and the frame number
    (avitest_0004.smm, 1-based, 4 digits) - never the sequence's own .smm,
    and never the loose frame file's name, which the container's header may
    repeat.
    """
    stems = []
    base = _strip_seq_ext(os.path.basename(container)) if container else ""
    if seq_mode:
        lab = _seq_base_name(seq_label or "")
        for stem in (lab, base):
            if stem and stem not in stems:
                stems.append(stem)
    elif container and frames and base:
        stems.append(f"{base}_{int(frames[0]) + 1:04d}")
    return stems


def _frame_suffix(bn, base):
    """(file number text, extension incl. .fz) of one frame file name.

    Siril's fit_sequence_get_image_filename_prefixed() rebuilds a name as
    <prefix><basename><zero-padded number><com_ext>, so both halves are taken
    from the name itself rather than from os.path.splitext(), which would cut a
    .fit.fz frame down to .fz.
    """
    low = bn.lower()
    for ext in _FITSEQ_EXTS:
        if low.endswith(ext):
            stem = bn[:len(bn) - len(ext)]
            break
    else:
        stem, ext = os.path.splitext(bn)
    tail = stem[len(base):] if base and stem.startswith(base) else ""
    if not tail.isdigit():
        m = re.search(r"(\d+)$", stem)
        tail = m.group(1) if m else ""
    return tail, ext


def _find_seq_container(directory, base, kind):
    """Path of the single-file sequence (FITSEQ / SER) on disk, or None."""
    if not directory:
        return None
    exts = (".ser",) if kind == SEQ_SER else _FITSEQ_EXTS
    for ext in exts:
        p = os.path.join(directory, base + ext)
        if os.path.isfile(p):
            return p
    try:
        files = {name.lower(): name for name in os.listdir(directory)}
    except OSError:
        return None
    for ext in exts:
        found = files.get((base + ext).lower())
        if found:
            return os.path.join(directory, found)
    return None


def _locate_container(seqname, workdir, kind):
    """The FITSEQ / SER file behind a sequence name.

    A sequence name may carry a directory (load_seq with a path, or a sequence
    outside Siril's cwd); try that first, then Siril's working directory.
    """
    base = _seq_base_name(seqname or "")
    if not base:
        return None
    for directory in (os.path.dirname(os.path.abspath(seqname)) if
                      os.path.dirname(seqname or "") else None, workdir):
        if not directory:
            continue
        found = _find_seq_container(directory, base, kind)
        if found:
            return found
    return None


def _seq_sname(name, directory, workdir):
    """The name to write in the S line so Siril finds the frames from its cwd."""
    if workdir and os.path.normcase(os.path.abspath(directory)) == \
            os.path.normcase(os.path.abspath(workdir)):
        return name
    return (os.path.join(directory, name)).replace("\\", "/")


def _write_seq_file(path, name, kind, count, fixed=0, beg=0, filenums=None, fz=False,
                    layers=0, seqname=None):
    """Mirror of Siril's writeseqfile() for a freshly created subset sequence.

    `seqname` is what goes in the S line: Siril resolves every frame as
    <S-line name><number><ext>, so it must carry the directory whenever the
    sequence does not live in Siril's working directory. `layers` is the source
    sequence's channel count; -1 lets Siril fill it in from the first frame it
    opens, which is what it writes for a freshly created sequence.
    """
    sname = seqname if seqname is not None else name
    lines = [
        "#Siril sequence file. Contains list of images, selection, registration data and statistics",
        "#S 'sequence_name' start_index nb_images nb_selected fixed_len reference_image version variable_size fz_flag drizzle",
    ]
    fz_flag = 1 if fz else 0
    lay = layers if layers > 0 else -1
    if kind == SEQ_REGULAR:
        lines.append(f"S '{sname}' {beg} {count} {count} {fixed} -1 6 0 {fz_flag} 0")
        lines.append(f"L {lay}")
        for num in (filenums or []):
            lines.append(f"I {num} 1")
    else:
        lines.append(f"S '{sname}' 0 {count} {count} 0 -1 6 0 {fz_flag} 0")
        lines.append("TF" if kind == SEQ_FITSEQ else "TS")
        lines.append(f"L {lay}")
        for i in range(count):
            lines.append(f"I {i} 1")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def _remove_prefixed_outputs(directory, name, kind, ext):
    """Delete a previous run's output for this prefix, like Siril's apply-to-seq.

    Siril's remove_prefixed_sequence_files() unlinks <prefix><name>.<ext> and
    <prefix><name><number>.<ext> for every frame before writing, so a shorter
    second run does not leave stale frames behind. Matching is on the *new*
    file names only - never on the original ones.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return
    seq_file = (name + ".seq").lower()
    exts = (ext,) if kind == SEQ_REGULAR else (
        (".ser",) if kind == SEQ_SER else _FITSEQ_EXTS)
    for fn in names:
        full = os.path.join(directory, fn)
        if not os.path.isfile(full):
            continue
        low = fn.lower()
        if low == seq_file:
            pass
        elif kind == SEQ_REGULAR:
            if not any(fn.startswith(name) and low.endswith(e.lower()) for e in exts):
                continue
            suffix = fn[len(name):]
            for e in exts:
                if suffix.lower().endswith(e.lower()):
                    suffix = suffix[:len(suffix) - len(e)]
                    break
            if not suffix.isdigit():
                continue
        elif not any(low == (name + e).lower() for e in exts):
            continue
        try:
            os.remove(full)
        except OSError:
            pass


def _copy_range(src_fh, dst_fh, offset, length, chunk=4 * 1024 * 1024):
    src_fh.seek(0, os.SEEK_END)
    if offset + length > src_fh.tell():
        raise ValueError("源文件数据不完整")
    src_fh.seek(offset)
    left = length
    while left > 0:
        buf = src_fh.read(min(chunk, left))
        if not buf:
            raise ValueError("源文件提前结束")
        dst_fh.write(buf)
        left -= len(buf)


def _fits_cards(fh, start):
    """Read a FITS header block chain; returns (cards, end_pos)."""
    fh.seek(start)
    cards = []
    pos = start
    while True:
        block = fh.read(2880)
        if len(block) < 2880:
            raise ValueError("FITS 头被截断")
        for i in range(0, 2880, 80):
            card = block[i:i + 80]
            if card[:3] == b"END":
                return cards, pos + i + 80
            cards.append(card)
        pos += 2880


def _card_key(card):
    return card[:8].decode("ascii", "replace").strip()


def _card_value(card):
    txt = card[10:].split(b"/", 1)[0].decode("ascii", "replace").strip()
    return txt.strip("' ")


def _fits_image_hdus(path):
    """[(start, hdr_end, end, cards)] per image HDU, matching Siril's _find_hdus."""
    out = []
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        pos = 0
        while pos + 2880 <= size:
            start = pos
            cards, end_pos = _fits_cards(fh, start)
            hdr_end = start + ((end_pos - start + 2879) // 2880) * 2880
            kv = {}
            for card in cards:
                if card[8:10] == b"= ":
                    kv[_card_key(card)] = _card_value(card)
            try:
                naxis = int(kv.get("NAXIS", "0") or 0)
                bitpix = int(kv.get("BITPIX", "0") or 0)
                pcount = int(kv.get("PCOUNT", "0") or 0)
                gcount = int(kv.get("GCOUNT", "1") or 1)
                dims = [int(kv.get(f"NAXIS{k}", "0") or 0)
                        for k in range(1, naxis + 1)]
            except ValueError:
                raise ValueError("FITS 头关键字无效") from None
            nbytes = 0
            if naxis > 0:
                n = abs(bitpix) // 8
                for d in dims:
                    n *= d
                nbytes = (n + pcount) * gcount
            end = hdr_end + ((nbytes + 2879) // 2880) * 2880 if nbytes > 0 else hdr_end
            extname = kv.get("EXTNAME", "")
            skip = extname.startswith(("ICCProfile", "Thumbnail", "HDRLET", "WCS", "D2IM"))
            if not skip and naxis >= 2 and nbytes > 0:
                out.append((start, hdr_end, end, cards))
            pos = end
    return out


_SIMPLE_CARD = b"SIMPLE  =                    T / file does conform to FITS standard"
_EXTEND_CARD = b"EXTEND  =                    T / FITS dataset may contain extensions"
# Primary HDU that holds no data: placed in front of a compressed first frame so
# the .fz table keeps its own header (see _is_compressed_hdu).
_EMPTY_PRIMARY = (
    _SIMPLE_CARD.ljust(80)
    + b"BITPIX  =                    8 / array data type".ljust(80)
    + b"NAXIS   =                    0 / number of array dimensions".ljust(80)
    + _EXTEND_CARD.ljust(80)
    + b"END".ljust(80)
)
_EMPTY_PRIMARY = _EMPTY_PRIMARY + b" " * ((-len(_EMPTY_PRIMARY)) % 2880)


def _hdu_kv(cards):
    return {_card_key(c): _card_value(c)
            for c in cards if len(c) >= 10 and c[8:10] == b"= "}


def _is_compressed_hdu(cards):
    """True for a tiled/compressed image stored as a BINTABLE (a .fz frame).

    Such an HDU's real pixels live behind ZIMAGE/ZNAXIS*, and BITPIX/NAXIS in
    its own header describe the *table*. Rewriting it as a primary image header
    would turn a compressed frame into 8x96 bytes of garbage, so it is copied
    whole and only preceded by an empty primary.
    """
    kv = _hdu_kv(cards)
    return (kv.get("XTENSION", "").startswith("BINTABLE")
            and (kv.get("ZIMAGE", "").strip("' ").upper().startswith("T")
                 or "ZCMPTYPE" in kv))


def _fits_primary_header(cards):
    """Rewrite an image-extension header as a primary HDU (first frame of a subset)."""
    out = []
    for card in cards:
        if _card_key(card) in ("XTENSION", "PCOUNT", "GCOUNT", "CHECKSUM", "DATASUM"):
            continue
        out.append(card)
    out.insert(0, _SIMPLE_CARD.ljust(80))
    if not any(_card_key(c) == "EXTEND" for c in out):
        at = 1
        while at < len(out) and _card_key(out[at]) in (
                "BITPIX", "NAXIS", "NAXIS1", "NAXIS2", "NAXIS3", "NAXIS4"):
            at += 1
        out.insert(at, _EXTEND_CARD.ljust(80))
    hdr = b"".join(out) + b"END".ljust(80)
    return hdr + b" " * ((-len(hdr)) % 2880)


def _write_fitseq_subset(src_path, dst_path, frames):
    """Copy selected HDUs of a FITSEQ cube into a new, valid FITSEQ file."""
    hdus = _fits_image_hdus(src_path)
    if not hdus:
        raise ValueError("FITSEQ 里找不到图像 HDU")
    for i in frames:
        if not (0 <= i < len(hdus)):
            raise ValueError(f"帧索引 {i} 超出 FITSEQ 范围（共 {len(hdus)} 帧）")
    tmp = dst_path + ".part"
    with open(src_path, "rb") as fi, open(tmp, "wb") as fo:
        for k, i in enumerate(frames):
            start, hdr_end, end, cards = hdus[i]
            if k == 0 and i != 0:
                if _is_compressed_hdu(cards):
                    fo.write(_EMPTY_PRIMARY)
                    _copy_range(fi, fo, start, end - start)
                else:
                    fo.write(_fits_primary_header(cards))
                    _copy_range(fi, fo, hdr_end, end - hdr_end)
            else:
                _copy_range(fi, fo, start, end - start)
    os.replace(tmp, dst_path)


def _write_ser_subset(src_path, dst_path, frames):
    """Copy selected raw frames of a SER file into a new SER file."""
    size = os.path.getsize(src_path)
    if size < 178:
        raise ValueError("SER 文件头不完整")
    with open(src_path, "rb") as fi:
        hdr = bytearray(fi.read(178))
        try:
            _lu, color, _endian, width, height, depth, count = struct.unpack_from("<7i", hdr, 14)
        except struct.error:
            raise ValueError("SER 文件头无效") from None
        if width <= 0 or height <= 0 or depth not in (8, 16) or count <= 0:
            raise ValueError("SER 头字段无效")
        planes = 3 if color in (100, 101) else 1
        frame_size = width * height * planes * (depth // 8)
        base = 178 + frame_size * count
        if size < base:
            raise ValueError("SER 文件不完整")
        has_ts = size >= base + 8 * count
        for i in frames:
            if not (0 <= i < count):
                raise ValueError(f"帧索引 {i} 超出 SER 范围（共 {count} 帧）")
        struct.pack_into("<i", hdr, 38, len(frames))
        tmp = dst_path + ".part"
        with open(tmp, "wb") as fo:
            fo.write(hdr)
            for i in frames:
                _copy_range(fi, fo, 178 + frame_size * i, frame_size)
            if has_ts:
                for i in frames:
                    _copy_range(fi, fo, base + 8 * i, 8)
        os.replace(tmp, dst_path)


def create_subset_sequence(info, paths_by_index, frames, prefix, workdir, status=None):
    """Create <prefix><original> holding only `frames` (0-based, ascending).

    Returns (new_name, directory). Raises RuntimeError with a readable reason.
    """
    kind = info.get("type")
    if kind not in (SEQ_REGULAR, SEQ_SER, SEQ_FITSEQ):
        raise RuntimeError("当前序列类型不支持新建序列")
    base = _seq_base_name(info.get("seqname") or "")
    if not base:
        raise RuntimeError("读不到当前序列名")
    name = prefix + base
    frames = sorted(int(i) for i in frames)
    n = len(frames)
    if n < 2:
        raise RuntimeError("Siril 序列至少需要 2 帧，无法新建序列")
    if kind == SEQ_REGULAR:
        if not paths_by_index:
            raise RuntimeError("读不到序列帧文件名")
        try:
            src_files = [paths_by_index[i] for i in frames]
        except KeyError:
            raise RuntimeError("序列帧文件名不完整，无法新建序列") from None
        directory = os.path.dirname(os.path.abspath(src_files[0]))
        fixed = int(info.get("fixed") or 0)
        _tail, ext = _frame_suffix(os.path.basename(src_files[0]), base)
        _remove_prefixed_outputs(directory, name, kind, ext)
        filenums = []
        for k, src in enumerate(src_files):
            if status and (k % 10 == 0 or k == n - 1):
                status(f"正在写入新序列 {name}：{k + 1}/{n}")
            bn = os.path.basename(src)
            tail, _e = _frame_suffix(bn, base)
            if not tail:
                raise RuntimeError(f"无法从文件名解析帧号：{bn}")
            filenum = int(tail)
            filenums.append(filenum)
            # Siril names the copy <prefix><seqname><number><ext>, not
            # <prefix><original file name>: the two only differ when the source
            # files were not produced by Siril's own converter.
            dst = os.path.join(directory, f"{prefix}{base}{filenum:0{fixed}d}{ext}")
            # A real copy, not a hard link: Siril's `save` writes back to the
            # frame's own file name, and a hard link would silently overwrite
            # the original light frame along with it.
            shutil.copyfile(src, dst)
        _write_seq_file(os.path.join(directory, name + ".seq"), name, kind, n,
                        fixed=fixed, beg=filenums[0], filenums=filenums,
                        fz=bool(info.get("fz")), layers=int(info.get("layers") or 0),
                        seqname=_seq_sname(name, directory, workdir))
        return name, directory
    src = _locate_container(info.get("seqname") or base, workdir, kind)
    if src is None:
        raise RuntimeError(f"找不到原序列文件：{base}")
    directory = os.path.dirname(os.path.abspath(src))
    if kind == SEQ_FITSEQ:
        # keep the original container's extension (.fit / .fits / *.fz ...)
        ext = os.path.basename(src)[len(base):].lower()
        if ext not in _FITSEQ_EXTS:
            ext = ".fits.fz" if info.get("fz") else ".fit"
    else:
        ext = ".ser"
    dst = os.path.join(directory, name + ext)
    if status:
        status(f"正在写入新序列 {name}（{'FITSEQ' if kind == SEQ_FITSEQ else 'SER'}）…")
    _remove_prefixed_outputs(directory, name, kind, ext)
    if kind == SEQ_FITSEQ:
        _write_fitseq_subset(src, dst, frames)
    else:
        _write_ser_subset(src, dst, frames)
    _write_seq_file(os.path.join(directory, name + ".seq"), name, kind, n,
                    fz=bool(info.get("fz")), layers=int(info.get("layers") or 0),
                    seqname=_seq_sname(name, directory, workdir))
    return name, directory


# --------------------------------------------------------------------- result cache
# A scan of 600 frames takes minutes, so its result is kept next to the data
# as one <name>.smm file. Nothing is written until the user exports; a result
# that was only looked at stays in memory. The file is bound to its target by
# name (sequence name, or the single frame's name without extension) and by a
# signature of the frames, so a cache is never reused on data that has changed
# since it was written.

SMM_EXT = ".smm"
SMM_FORMAT = 1


def _file_signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [int(st.st_size), int(st.st_mtime)]


def smm_path(directory, stem):
    return os.path.join(directory, stem + SMM_EXT) if directory and stem else None


def write_smm(path, kind, label, directory, files, frame_cands, params, meta=None,
              fitseq=False, names=None):
    """Write the cache. `files` maps frame index -> file name or None (pixel
    mode); `frame_cands` maps frame index -> the frame's candidate list.

    `fitseq` = every frame came from one container file: its size and mtime
    are recorded once (signature {"0": [...]}) instead of once per frame.
    `names` maps frame index -> the display name of a frame that has no file
    of its own (a FITSEQ frame), so a loaded cache shows the same name.
    """
    frames = {}
    for i, cands in frame_cands.items():
        if not cands:
            continue
        key = str(int(i))
        ent = dict(file=files.get(i), cands=cands)
        if names and names.get(i):
            ent["name"] = names[i]
        frames[key] = ent
    if fitseq:
        cont = next((f for f in files.values() if f), None)
        sig = {"0": _file_signature(cont)}
        tgt_files = {"0": cont}
    else:
        sig = {str(i): (_file_signature(f) if f else None) for i, f in files.items()}
        tgt_files = {str(i): f for i, f in files.items()}
    doc = dict(format=SMM_FORMAT,
               plugin_version=VERSION,
               target=dict(kind=kind, label=label, directory=directory,
                           count=len(files), files=tgt_files),
               signature=sig,
               params=dataclasses.asdict(params),
               meta=meta or {},
               frames=frames)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def read_smm(path):
    """The parsed cache, or None with the reason: returns (doc, None) or
    (None, reason)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as e:
        return None, f"读取失败：{e}"
    if not isinstance(doc, dict) or doc.get("format") != SMM_FORMAT:
        return None, "文件格式不是本插件的 .smm，或不兼容当前版本"
    for key in ("target", "signature", "frames"):
        if not isinstance(doc.get(key), dict):
            return None, f"缺少 {key} 段"
    return doc, None


def smm_signature_ok(doc, files):
    """(ok, reason). Every frame that was scanned from disk must still be the
    same file; a frame set that no longer matches is a different target."""
    sig = doc.get("signature") or {}
    old = {int(k): v for k, v in sig.items()}
    if set(old) != {i for i in files}:
        # One file is one result whichever frame slot it was scanned in: the
        # frame on screen of a sequence (its index) and the same file opened
        # on its own (slot 0) share <file>.smm.
        if len(old) == 1 and len(files) == 1 and None not in files.values():
            (ov,) = old.values()
            (fv,) = files.values()
            if _file_signature(fv) == ov:
                return True, None
        return False, "帧的数量或编号与缓存不一致"
    for i, f in files.items():
        was = old.get(i)
        if was is None and f is None:
            continue
        now = _file_signature(f) if f else None
        if now != was:
            name = os.path.basename(f) if f else f"frame {i}"
            return False, f"{name} 在缓存生成后被改动过"
    return True, None


def _fitseq_signature_ok(doc, container, files):
    """(ok, reason) for a cache written from a FITSEQ container.

    The cache is bound to the container file alone: signature {"0": [size,
    mtime]} instead of one entry per frame (every frame is that one file).
    The container must still be the same file, and the cache must have been
    made from the same frames: the whole sequence, or that very frame.
    """
    sig = doc.get("signature") or {}
    now = _file_signature(container)
    if "0" in sig and len(sig) == 1:
        if sig.get("0") is not None and list(sig["0"]) != now:
            return False, "容器在缓存生成后被改动过"
    else:
        old = {int(k): v for k, v in sig.items()}
        if set(old) != set(files):
            return False, "帧的数量或编号与缓存不一致"
        for v in old.values():
            if v != now:
                return False, "容器在缓存生成后被改动过"
    n_doc = int((doc.get("target") or {}).get("count") or 0)
    if n_doc and n_doc != len(files):
        return False, "帧的数量或编号与缓存不一致"
    if len(files) == 1:
        old_slots = [int(k) for k in (doc.get("frames") or {})]
        if old_slots and old_slots[0] not in files:
            return False, "帧的编号与缓存不一致"
    return True, None


def find_smm(directory, stems):
    """The first existing .smm for one of `stems` in `directory`, else None."""
    if not directory or not os.path.isdir(directory):
        return None
    try:
        have = {name.lower(): name for name in os.listdir(directory)}
    except OSError:
        return None
    for stem in stems:
        if not stem:
            continue
        hit = have.get((stem + SMM_EXT).lower())
        if hit:
            return os.path.join(directory, hit)
    return None


def list_smm(directory, stems):
    """Every .smm in `directory` bound to one of `stems` (for the clear button)."""
    if not directory or not os.path.isdir(directory):
        return []
    want = {(s + SMM_EXT).lower() for s in stems if s}
    try:
        return [os.path.join(directory, n) for n in sorted(os.listdir(directory))
                if n.lower() in want]
    except OSError:
        return []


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


def scan_fitseq_one(job):
    """Worker: one frame of a FITSEQ container -> (index, result dict).

    `i` is the sequence frame index, `hdu` its image HDU in the container.
    The result's `path` is the container: there is no per-frame file, and
    _add_rows() names the table cell after the frame's own header name.
    """
    i, path, hdu, min_len_px, params = job
    try:
        M = core()
        prep = M.prepare_fitseq_frame(path, hdu, params)
        name = _fits_cell(hdu, path, prep["header"])
        r = M.scan_fitseq_frame(path, hdu, min_len_px, params, prep=prep)
        r["path"] = path
        r["name"] = name
        r["nr"] = prep["nr"]
        return i, r
    except Exception as e:              # noqa: BLE001 - same contract as scan_one
        # Name the failure like a readable frame: the HDU header is still
        # there when only the data block is corrupt.
        try:
            M = core()
            with open(path, "rb") as fh:
                kv = M._hdu_kv_at(fh, M.fitseq_index(path)[hdu][0])
            name = _fits_cell(hdu, path, kv)
        except Exception:               # noqa: BLE001 - name is cosmetic
            name = _fits_cell(hdu, path, None)
        return i, dict(path=path, frame=hdu, name=name, sigma=0.0, candidates=[],
                       error=f"{type(e).__name__}: {e}")


def _ensure_fitseq_reader(status=None):
    """astropy is needed to decompress FITSEQ frames (frames 2..N are RICE
    BINTABLEs). Only asked for when a FITSEQ scan actually starts, so a plain
    FITS user never sees a pip install."""
    try:
        import astropy  # noqa: F401
        return
    except ImportError:
        pass
    if status:
        status("FITSEQ 需要 astropy，正在安装 astropy …")
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "astropy"],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise CoreUnavailable("安装 astropy 超时（15 分钟）。手动执行：\n"
                              f"  {sys.executable} -m pip install astropy") from None
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout or "").strip().splitlines()[-8:])
        raise CoreUnavailable(
            f"安装 astropy 失败。手动执行下面的命令后重试：\n\n"
            f"  {sys.executable} -m pip install astropy\n\n{tail}") from None
    importlib.invalidate_caches()
    sys.path_importer_cache.clear()
    try:
        import astropy  # noqa: F401
    except ImportError:
        raise CoreUnavailable("astropy 已安装但仍无法导入：重启 Siril 后重试。") from None


def _ensure_jxl_reader(status=None):
    """Pillow's JPEG XL opener (pillow-jxl-plugin) is what decodes .jxl; OpenCV
    5.0's build has no JXL codec. Only asked for when the target is a .jxl
    file, so a FITS / PNG / TIFF user never sees a pip install."""
    try:
        import pillow_jxl  # noqa: F401
        return
    except ImportError:
        pass
    try:
        # a Pillow built with a native JXL codec registers the extension itself
        from PIL import Image
        if ".jxl" in Image.registered_extensions():
            return
    except Exception:                   # noqa: BLE001 - Pillow missing: pip install below
        pass
    if status:
        status("JPEG XL 需要 pillow-jxl-plugin，正在安装 …")
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "pillow-jxl-plugin"],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise CoreUnavailable("安装 pillow-jxl-plugin 超时（15 分钟）。手动执行：\n"
                              f"  {sys.executable} -m pip install pillow-jxl-plugin") from None
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout or "").strip().splitlines()[-8:])
        raise CoreUnavailable(
            f"安装 pillow-jxl-plugin 失败。手动执行下面的命令后重试：\n\n"
            f"  {sys.executable} -m pip install pillow-jxl-plugin\n\n{tail}") from None
    importlib.invalidate_caches()
    sys.path_importer_cache.clear()
    try:
        import pillow_jxl  # noqa: F401
    except ImportError:
        raise CoreUnavailable(
            "pillow-jxl-plugin 已安装但仍无法导入：重启 Siril 后重试。") from None


def _fits_cell(frame, path, header):
    """The 文件 column (and the error prefix) for a FITSEQ frame.

    A FITSEQ frame has no file of its own; Siril numbers frames from 1, and
    the frame's HDU header carries the original frame file name (FILENAME)
    when the container was made from files. "<container> #<n>" is used when
    it does not.
    """
    name = str((header or {}).get("FILENAME", "") or "").strip().strip("'")
    if name:
        return os.path.basename(name)
    return f"{os.path.basename(path or '?')} #{int(frame) + 1}"


def scan_frame_array(job):
    """Fallback worker: pixel data handed over by Siril (SER / no files on disk)."""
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
        # the in-memory result of the last scan or loaded cache (see "result cache")
        self._results: dict[int, dict] = {}
        self._files: dict[int, str | None] = {}
        self._target_kind = None          # 'sequence' | 'image'
        self._target_label = ""
        self._target_dir = None           # where its .smm goes
        self._from_cache = False          # the table currently shows a loaded .smm
        self._cache_file = None           # the .smm found for the current target
        self._cache_note = ""
        self._cache_stale = ""            # why a .smm was not used, if one was found
        self._cache_stems_now = []
        self._scanned_seq_mode = False    # the results came from a mode-on scan
        self._scanned_fitseq = False      # ... and from a FITSEQ container (frames = HDUs)
        self._last_is_seq, self._last_fn = False, None
        # a click on a row of a frame Siril is not showing: filled in when the
        # user gets there (see _pending_goto)
        self._pending_goto = None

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
        if self.siril is not None:
            # Read what Siril has open once, so the window opens knowing its
            # target (and whether a .smm is waiting) instead of saying 自动
            # until the user presses 刷新. Same worker as the button; it never
            # installs OpenCV.
            self.root.after(200, self.refresh_target)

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
                   "重新读取 Siril 当前打开的图像或序列，并查看旁边有没有 .smm 检测结果缓存。"
                   "序列也只显示屏幕上这一帧，不展开整个序列")

        # -- parameters -----------------------------------------------------
        card = ttk.LabelFrame(wrap, text="检测参数", style="Card.TLabelframe",
                              padding=(14, 10, 14, 8))
        card.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        card.columnconfigure(1, weight=1)

        self.vars = {}
        self._param_row(card, 0, "minlen", "最短长度 px", 32, 2048, 192, 4, "{:.0f}")
        self._param_row(card, 1, "snr", "积分 SNR", 20, 200, 45, 1, "{:.0f}")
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
        self.cmb_sens = UI.Select(row4, ("Hough", "Radon"), variable=self.var_sens,
                                  width=112)
        self.cmb_sens.pack(side="left")
        UI.Tooltip(self.cmb_sens,
                   "Hough：默认，渐进概率霍夫变换（3σ 播种，低误报，适合含地景或亮星画面）\n"
                   "Radon：暗弱轨迹模式（规划接入 Nir 2018 快速 Radon 变换，当前版本暂用 2σ 低阈值 Hough 过渡）")

        tk.Label(row4, text="背景插值", bg=bg, fg=fg).pack(side="left", padx=(24, 8))
        self.var_interp = tk.StringVar(value=INTERP_LABELS[0])
        self.cmb_interp = UI.Select(row4, INTERP_LABELS, variable=self.var_interp,
                                    width=216)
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
        _seq_tip = ("不勾选时扫描只处理 Siril 当前显示的帧；勾选后扫描整个序列，"
                    "相邻帧两阶段时序过滤：先剔除静止地景/固定亮线（含赤道仪跟踪引起的地景平移，"
                    "见“地景平移 px”），再剔除沿拟合弧线连续移动的卫星或飞机。")
        UI.Tooltip(self.chk_mode.lbl, _seq_tip)
        UI.Tooltip(self.chk_mode.box, _seq_tip)

        # Siril's apply-to-sequence dialogs pair the checkbox with a sequence
        # prefix entry; shown only while 应用到序列 is checked.
        self.seq_prefix_frame = tk.Frame(row5, bg=bg)
        tk.Label(self.seq_prefix_frame, text="序列前缀", bg=bg, fg=dim,
                 font=(fam, 9)).pack(side="left")
        self.var_prefix = tk.StringVar(value="meteor_")
        self.ent_prefix = ttk.Entry(self.seq_prefix_frame, textvariable=self.var_prefix,
                                    width=12, font=(fam, 9))
        self.ent_prefix.pack(side="left", padx=(8, 0))
        _prefix_tip = ("新序列名 = 前缀 + 原序列名。通过检测（含流星）的帧会按原顺序写进这个新序列，"
                       "类型与原序列一致（FITS 图像 / FITSEQ / SER）。")
        UI.Tooltip(self.ent_prefix, _prefix_tip)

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
        UI.Tooltip(self.btn_sel_toggle, "把选中的行在“勾选 / 不勾选”之间切换")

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
        for c, t, w, anchor in (("frame", "所在帧", 56, "center"),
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
        # a click on the check column toggles the keep mark, on any other
        # column it shows that meteor in Siril (_on_tree_click)
        self.tree.bind("<Button-1>", self._on_tree_click)

        # -- status ---------------------------------------------------------
        st = tk.Frame(wrap, bg=bg)
        st.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        st.columnconfigure(0, weight=1)
        self.lbl_status = tk.Label(st, text="就绪", bg=bg, fg=dim, font=(fam, 8),
                                   anchor="w", justify="left")
        # Without a wraplength a long status (a stale-cache reason plus the
        # scan summary) makes the label as wide as its text, and the window's
        # requested width follows it past the 720 px minimum. It is wrapped
        # to the row's actual width instead (_on_status_resize).
        self.lbl_status.grid(row=0, column=0, sticky="ew")
        st.bind("<Configure>", self._on_status_resize, add="+")
        self.bar = UI.LineBar(st, width=220, height=4)
        self.bar.grid(row=0, column=1, sticky="e", padx=(12, 0))

        # -- bottom actions -------------------------------------------------
        # One row, six buttons, and the window's minimum is 720 px: the row
        # has to fit into that. Small.TButton and short labels keep it near
        # 600 px; with the regular style and the long labels it asked for
        # 744 px and pushed the plugin past its own minimum.
        bot = tk.Frame(wrap, bg=bg)
        bot.grid(row=7, column=0, sticky="ew", pady=(8, 0))
        bot.columnconfigure(4, weight=1)

        self.btn_stop = ttk.Button(bot, text="停止", command=self.stop_scan,
                                   state="disabled", style="Small.TButton", width=6)
        self.btn_stop.grid(row=0, column=0, sticky="w")
        self.btn_overlay = ttk.Button(bot, text="叠加勾选候选", command=self.overlay_all,
                                      style="Small.TButton")
        self.btn_overlay.grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.btn_open = ttk.Button(bot, text="在 Siril 中打开所选",
                                   command=self.open_selected, style="Small.TButton")
        UI.Tooltip(self.btn_open,
                   "在 Siril 主视口框出所选候选（点击列表任意一行即可）。\n"
                   "序列里不在当前帧的候选，切到那一帧后框会自动画出")
        self.btn_open.grid(row=0, column=2, sticky="w", padx=(6, 0))
        self.btn_clear_cache = ttk.Button(bot, text="清理缓存",
                                          command=self.clear_cache,
                                          style="Small.TButton")
        self.btn_clear_cache.grid(row=0, column=3, sticky="w", padx=(6, 0))
        UI.Tooltip(self.btn_clear_cache,
                   "删除该序列（或该单帧）同目录下的 .smm 检测结果文件。\n"
                   "下次扫描会重新检测；没有导出过就没有缓存，按钮是灰的")
        self.btn_export_seq = ttk.Button(bot, text="导出到序列",
                                         command=self.export_to_sequence,
                                         state="disabled", style="Small.TButton")
        self.btn_export_seq.grid(row=0, column=5, sticky="e", padx=(0, 6))
        UI.Tooltip(self.btn_export_seq,
                   "把勾选的帧整理成一个新序列（前缀 + 原序列名，类型与原序列一致），\n"
                   "并把本次检测结果存为同目录下的 <原序列名>.smm。\n"
                   "需要勾选“应用到序列”并先完成扫描")
        self.btn_scan = ttk.Button(bot, text="开始扫描", style="Primary.TButton",
                                   command=self.start_scan)
        self.btn_scan.grid(row=0, column=6, sticky="e")
        if not HAVE_SIRIL or self.siril is None:
            # no IPC, nothing to draw on
            self.btn_open.configure(state="disabled")
            self.btn_overlay.configure(state="disabled")
        self._update_export_state()

    # -- small layout helpers ---------------------------------------------

    def _param_row(self, parent, row, key, label, lo, hi, dflt, step, fmt, command=None):
        tk.Label(parent, text=label, bg=UI.BG, fg=UI.FG).grid(
            row=row, column=0, sticky="w", pady=4)
        w = UI.ValueSlider(parent, lo=lo, hi=hi, step=step, value=dflt, fmt=fmt, command=command)
        w.grid(row=row, column=1, columnspan=2, sticky="ew", padx=(12, 0), pady=4)
        self.vars[key] = w

    def _set_status(self, text):
        self.lbl_status.configure(text=text)

    def _on_status_resize(self, event):
        # wrap to the space left of the progress bar, not to the whole row
        self.lbl_status.configure(wraplength=max(200, event.width - 240))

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
        self._last_is_seq, self._last_fn = is_seq, fn
        if fn:
            label = os.path.basename(fn)
            what = "序列" if is_seq else "单帧图像"
            if is_seq and self.siril is not None:
                # A FITSEQ on screen: the "file" is the container, the frame is
                # an HDU inside it. Say which frame so the label is not just the
                # container name.
                try:
                    info = _seq_info(self.siril)
                except Exception:           # noqa: BLE001
                    info = None
                if info is not None and info.get("type") == SEQ_FITSEQ:
                    idx = info.get("index", -1)
                    if idx >= 0:
                        label = f"{label} · 第 {idx + 1} 帧"
            self.lbl_target.configure(text=self._short(label), fg=UI.FG)
            self._set_status(f"Siril 当前打开的是{what}")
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
        self._refresh_cache_state()
        if self._cache_note:
            self._set_status(f"{self.lbl_status.cget('text')}；{self._cache_note}，"
                             f"扫描时直接载入")

    def _siril_wd(self):
        """Where exports go: Siril's working directory."""
        wd = self.workdir
        if wd and os.path.isdir(wd) and os.access(wd, os.W_OK):
            return wd
        return None

    # -- result cache -------------------------------------------------------
    # The result of the last scan lives here, in memory, until it is exported:
    # self._results maps frame index -> the frame's result dict (what scan_one /
    # scan_frame_array returned, with the sequence filter's marks on the
    # candidates), self._files maps frame index -> file name or None. Together
    # they are what the .smm is written from and what a loaded .smm becomes.

    def _cache_dir(self, kind, fn=None):
        """The folder the frames of the current target live in, or None.

        Any frame of a FITS sequence sits in the sequence's folder, so the
        current frame's is enough; a single-file sequence (FITSEQ / SER) is
        found by its container. Siril's working directory is the last resort,
        for pixel data that has no file behind it.
        """
        if fn and os.path.isabs(fn):
            d = os.path.dirname(fn)
            if os.path.isdir(d):
                return d
        if self.siril is not None and kind == "sequence":
            info = _seq_info(self.siril)
            if info is not None:
                cont = _locate_container(info.get("seqname") or "", self._siril_wd(),
                                         info.get("type"))
                if cont:
                    return os.path.dirname(cont)
        return self._siril_wd()

    def _cache_stems(self, kind, fn=None):
        """Every .smm stem the current target could be cached under, best first.

        Follows the mode: with 应用到序列 on the whole sequence is scanned and
        cached under the sequence name; with it off only the frame on screen
        is, so the frame's own name is the cache name (see _smm_stems). A
        FITSEQ target has no per-frame files: its stems follow _fitseq_stems()
        (the sequence name with the mode on, <container>_<frame> with it off).
        """
        seq_mode = bool(self.var_mode.get())
        info = None
        if kind == "sequence" and self.siril is not None:
            info = _seq_info(self.siril)
        if info is not None and info.get("type") == SEQ_FITSEQ:
            label = (info.get("seqname") or "") if seq_mode else ""
            idx = info.get("index", -1)
            return _fitseq_stems(label, fn, [idx] if idx >= 0 else [], seq_mode)
        label = (info.get("seqname") or "") if (info is not None and seq_mode) else ""
        return _smm_stems(kind, label, fn, seq_mode)

    def _refresh_cache_state(self):
        """After the target changed: is there a cached result for it on disk?"""
        self._cache_file = None
        self._cache_note = ""
        fn = self._last_fn
        kind = "sequence" if self._last_is_seq else "image"
        if fn or kind == "sequence":
            stems = self._cache_stems(kind, fn)
            self._cache_stems_now = stems
            hit = find_smm(self._cache_dir(kind, fn), stems)
            if hit:
                self._cache_file = hit
                self._cache_note = f"已有缓存 {os.path.basename(hit)}"
        else:
            self._cache_stems_now = []
        self._update_cache_button()

    def _update_cache_button(self):
        """The clear button only exists while there is something to clear."""
        btn = getattr(self, "btn_clear_cache", None)
        if btn is None:
            return
        n = len(list_smm(self._cache_dir("sequence" if self._last_is_seq else "image",
                                        self._last_fn), self._cache_stems_now))
        btn.configure(state="normal" if n else "disabled")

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
        # A FITSEQ's frames 2..N are compressed: decoding them needs astropy.
        # Checked here, on the click, and only when Siril has a FITSEQ open.
        try:
            info = _seq_info(self.siril)
            if info is not None and info.get("type") == SEQ_FITSEQ:
                self._set_status("正在准备 FITSEQ 解码器…")
                self.root.update_idletasks()
                _ensure_fitseq_reader(self._set_status)
        except CoreUnavailable as e:
            messagebox.showerror("Meteor Scan", str(e))
            self._set_status("FITSEQ 解码器不可用，扫描未开始")
            self.btn_scan.configure(state="normal")
            return
        # JPEG XL: OpenCV 5.0's build has no JXL codec; Pillow decodes it once its
        # opener plugin is installed. Checked only when the target is a .jxl file.
        try:
            _is_seq, _fn = peek_target(self.siril)
            if _fn and _fn.lower().endswith(".jxl"):
                self._set_status("正在准备 JPEG XL 解码器…")
                self.root.update_idletasks()
                _ensure_jxl_reader(self._set_status)
        except CoreUnavailable as e:
            messagebox.showerror("Meteor Scan", str(e))
            self._set_status("JPEG XL 解码器不可用，扫描未开始")
            self.btn_scan.configure(state="normal")
            return
        min_len = float(self.vars["minlen"].get())
        seq_mode = bool(self.var_mode.get())
        if seq_mode and not self._sequence_open():
            self.var_mode.set(False)
            messagebox.showwarning("Meteor Scan", "Siril 未加载序列")
            self.btn_scan.configure(state="normal")
            return
        # The sequence prefix is checked when the sequence is exported, not
        # here: a scan is useful on its own and must not be blocked by it.
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.failed.clear()
        self.warned.clear()
        self.keep = {}
        self.busy = True
        self.cancel.clear()
        self._scan_total = 0
        self._results = {}
        self._files = {}
        self._scanned_seq_mode = False
        self._scanned_fitseq = False
        self._from_cache = False
        self._cache_stale = ""
        self._pending_goto = None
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
            if target.kind == "sequence" and not seq_mode:
                # 应用到序列 is off: scan only the frame Siril is showing, not
                # the whole sequence. Done here, before ensure_paths(), so the
                # other frames' filenames are not even asked for.
                info = _seq_info(self.siril)
                idx = info["index"] if info is not None else -1
                if idx >= 0:
                    # keep seq_type / seqname: a FITSEQ frame is an HDU of the
                    # container, not a file of its own.
                    target = Target("sequence", target.label, None, [idx],
                                    seq_type=target.seq_type, seqname=target.seqname)
                else:
                    # A single image (a result image) on screen while the
                    # sequence stays loaded: treat it like any single image.
                    fn = None
                    try:
                        fn = self.siril.get_image_filename()
                    except Exception:       # noqa: BLE001
                        fn = None
                    if not fn:
                        self.q.put(("alert", "Siril 当前没有显示序列的帧；切到一帧再扫描"))
                        self.q.put(("abort",))
                        return
                    target = Target("image", os.path.basename(fn), [fn], [0])
            self.q.put(("total", len(target)))
            if target.kind == "sequence" and seq_mode:
                self.q.put(("status", "读取序列帧列表…"))
            elif target.kind == "sequence":
                self.q.put(("status",
                            f"未勾选“应用到序列”：只扫描第 {target.frames[0] + 1} 帧"))
            use_ipc = not target.ensure_paths(self.siril, self._fn_progress, self.cancel)
            container = None if use_ipc else target.container
            if container:
                # FITSEQ: every frame is an HDU of one container file; the
                # "file" of a frame is the container (see _fits_cell / _add_rows)
                files = {i: container for i in target.frames}
            elif use_ipc:
                files = {i: None for i in target.frames}
            else:
                files = {f: path for f, path in zip(target.frames, target.paths)}
            # The .smm stem comes from the target as it is NOW, not from the
            # last refresh: the user may have loaded another sequence and
            # clicked scan without refreshing first. Same rule as
            # _cache_stems(), so a scan and a refresh agree on the file name.
            first = next((p for p in files.values() if p), None)
            if target.kind == "sequence" and container:
                stems = _fitseq_stems(target.label, container, target.frames, seq_mode)
            else:
                stems = _smm_stems(target.kind, target.label, first, seq_mode)
            self.q.put(("scan_target", target.kind, target.label, files, stems, seq_mode,
                        bool(container)))
            # A result cached for this target, with every frame still the same
            # file it was scanned from, is the result: no second detection.
            cached = self._try_cache(target, files, seq_mode, stems)
            if cached is not None:
                self.q.put(("cached", cached))
                return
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
                if container:
                    worker = scan_fitseq_one
                    jobs = [(i, container, target.hdus[i], min_len, p)
                            for i in target.frames]
                else:
                    worker = scan_one
                    jobs = [(i, path, min_len, p)
                            for i, path in zip(target.frames, target.paths)]
                # chunks keep the order tidy and let "停止" bite within a few
                # frames instead of after the whole 600-frame queue
                with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                    for start in range(0, len(jobs), 12):
                        if self.cancel.is_set():
                            break
                        for i, r in ex.map(worker, jobs[start:start + 12]):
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
                    done = len(results)
                except Exception as e:          # noqa: BLE001 - keep the raw rows
                    self.q.put(("status", f"序列过滤失败：{e}"))
        except Exception:                       # noqa: BLE001
            self.q.put(("error", traceback.format_exc()))
        else:
            self.q.put(("done", done))

    def _try_cache(self, target, files, seq_mode, stems):
        """The .smm for this target if there is one and it still matches.

        Returns (path, doc) or None. Only the worker thread calls this, after
        the frame list is known: the signature names every file, so the check
        is exact rather than a guess from the sequence name alone.
        """
        if not stems:
            return None
        first = next((f for f in files.values() if f), None)
        directory = (os.path.dirname(os.path.abspath(first)) if first
                     else self._cache_dir(target.kind))
        if target.container:
            # Frames of a FITSEQ share one file: its size and mtime stand for
            # every frame, so the per-frame signatures write_smm() would store
            # are the same pair 36 000 times (megabytes of JSON). The cache
            # binds to the container once instead (signature {0: [size, mtime]},
            # see _fitseq_signature_ok).
            path = find_smm(directory, stems)
            if path is None:
                return None
            doc, why = read_smm(path)
            if doc is None:
                self._cache_stale = f"缓存 {os.path.basename(path)} 不可用（{why}）"
                return None
            ok, why = _fitseq_signature_ok(doc, target.container, files)
            if not ok:
                self._cache_stale = f"缓存 {os.path.basename(path)} 已过期（{why}）"
                return None
            if seq_mode and not (doc.get("meta") or {}).get("seq_mode"):
                self._cache_stale = f"缓存 {os.path.basename(path)} 未经序列过滤"
                return None
            return path, doc
        path = find_smm(directory, stems)
        if path is None:
            return None
        doc, why = read_smm(path)
        if doc is None:
            self._cache_stale = f"缓存 {os.path.basename(path)} 不可用（{why}）"
            return None
        ok, why = smm_signature_ok(doc, files)
        if not ok:
            self._cache_stale = f"缓存 {os.path.basename(path)} 已过期（{why}）"
            return None
        if seq_mode and not (doc.get("meta") or {}).get("seq_mode"):
            # Made frame by frame only. The sequence filter needs the residuals,
            # which are not in the file, so with 应用到序列 on it has to run
            # again; the rows are then all unmarked and kept by default.
            self._cache_stale = f"缓存 {os.path.basename(path)} 未经序列过滤"
            return None
        return path, doc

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
                if target.container:
                    nrs[j] = M.prepare_fitseq_frame(target.container,
                                                    target.hdus[j], p)["nr"]
                elif target.paths:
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
            self._refresh_cache_state()
            return
        if self.var_mode.get():
            self.seq_prefix_frame.pack(side="left", padx=(24, 0))
        else:
            self.seq_prefix_frame.pack_forget()
        # the cache the refresh/scan looks for changed with the scope: the
        # sequence's .smm is for a whole-sequence scan, the frame's own .smm
        # is for the frame on screen
        self._refresh_cache_state()
        # the mode only matters once results exist: a finished scan cannot be
        # re-filtered without the residuals, so tell the user to rescan.
        if self.rows:
            self._set_status("应用范围已更改，请重新扫描以生效")
        elif self.var_mode.get():
            px = float(self.vars["shift"].get())
            extra = f"，地景平移 ±{px:.0f} px" if px > 0 else ""
            self._set_status(f"已启用序列过滤{extra}；扫描后用“导出到序列”"
                             f"生成 {self.var_prefix.get().strip()}…")
        else:
            self._set_status("仅单帧：扫描只处理 Siril 当前显示的帧")
        self._update_export_state()

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "row":
                    _, i, r, done = msg
                    self._results[i] = r
                    self._add_rows(i, r)
                    self.bar.set(done / max(self._scan_total or done, 1))
                elif kind == "total":
                    self._scan_total = msg[1]
                    self.bar.set(0.0)
                    self._set_status(f"扫描 {msg[1]} 帧…")
                elif kind == "target":
                    self._on_target(msg[1], msg[2], msg[3] if len(msg) > 3 else None)
                elif kind == "scan_target":
                    tkind, label, files, stems, smode = msg[1:6]
                    self._target_kind, self._target_label = tkind, label
                    self._files = files
                    self._scanned_seq_mode = bool(smode)
                    self._scanned_fitseq = bool(msg[6]) if len(msg) > 6 else False
                    first = next((p for p in files.values() if p), None)
                    self._target_dir = (os.path.dirname(first) if first
                                        else self._cache_dir(tkind, self._last_fn))
                    if first:
                        # what was just scanned is what Siril has open now; keep
                        # the cache lookup (_refresh_cache_state) in step even if
                        # 刷新 was not pressed after switching targets
                        self._last_is_seq = (tkind == "sequence")
                        self._last_fn = first
                    # what the .smm of this target is called, for writing it
                    self._cache_stems_now = stems or self._cache_stems(tkind, self._last_fn)
                elif kind == "status":
                    self._set_status(msg[1])
                elif kind == "alert":
                    messagebox.showwarning("Meteor Scan", msg[1])
                elif kind == "abort":
                    self._aborted()
                elif kind == "filtered":
                    self._rebuild(msg[1])
                elif kind == "cached":
                    self._loaded_cache(msg[1])
                elif kind == "done":
                    self._finished(msg[1])
                elif kind == "seq_done":
                    _, name, n_frames, loaded = msg
                    self.busy = False
                    self.btn_scan.configure(state="normal")
                    base = getattr(self, "_last_finish_msg", "")
                    tail = f"已新建序列 {name}（{n_frames} 帧{'，已加载' if loaded else ''}）"
                    smm = self._write_smm()
                    if smm:
                        tail += f"，检测结果存为 {os.path.basename(smm)}"
                    self._set_status(f"{base}；{tail}" if base else tail)
                    self._update_export_state()
                elif kind == "seq_error":
                    self.busy = False
                    self.btn_scan.configure(state="normal")
                    messagebox.showerror("Meteor Scan", f"导出到序列失败：\n{msg[1]}")
                    base = getattr(self, "_last_finish_msg", "")
                    self._set_status(f"{base}；导出到序列失败" if base else "导出到序列失败")
                elif kind == "error":
                    self._failed(msg[1])
        except queue.Empty:
            pass
        except tk.TclError:                 # window closed mid-scan
            return
        self._check_pending_goto()
        try:
            self._update_count()
            self.root.after(90, self._poll)
        except tk.TclError:
            return

    def _loaded_cache(self, payload):
        """The scan found a .smm for this target: show it, skip the detection."""
        path, doc = payload
        self._target_dir = os.path.dirname(path)
        # A file's frame slot differs between a sequence scan (its 0-based
        # index) and a single-file scan (0). The same frame can load a cache
        # written in the other context; key the rows by the local slot then.
        by_file = {os.path.normcase(os.path.abspath(p)): i
                   for i, p in self._files.items() if p}
        results = {}
        for key, fr in doc["frames"].items():
            cands = fr.get("cands") or []
            if not cands:
                continue
            i = int(key)
            f = fr.get("file")
            if i not in self._files and f:
                i = by_file.get(os.path.normcase(os.path.abspath(f)), i)
            ent = dict(path=f, candidates=cands)
            if fr.get("name"):
                ent["name"] = fr["name"]
            if self._scanned_fitseq:
                ent["kind"] = "fitseq"
                ent["frame"] = i
            results[i] = ent
        meta = doc.get("meta") or {}
        self._rebuild(results)
        self._from_cache = True
        self.busy = False
        self.btn_scan.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.bar.set(1.0)
        self._last_finish_msg = self._finish_status()
        self._cache_file = path
        msg = f"已加载缓存 {os.path.basename(path)}，未重新检测；{self._last_finish_msg}"
        if meta.get("seq_mode") and not self.var_mode.get():
            # the marks in the file came from the sequence filter; it only
            # makes sense with the mode on, but switching it is the user's call
            msg += "（缓存来自序列过滤，勾选“应用到序列”后可导出）"
        self._set_status(msg)
        self._update_export_state()

    def _finished(self, done):
        self.busy = False
        self.btn_scan.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.bar.set(1.0)
        if self.cancel.is_set():
            self._set_status(f"已停止（停在 {done} 帧，结果保留）")
        else:
            self._last_finish_msg = self._finish_status()
        self._update_export_state()

    def _update_export_state(self):
        """导出到序列 needs a mode-on scan: the whole sequence scanned, not
        the single frame of a mode-off scan followed by ticking the box."""
        btn = getattr(self, "btn_export_seq", None)
        if btn is None:
            return
        ok = (bool(self.var_mode.get()) and self._scanned_seq_mode
              and not self.busy and bool(self._results))
        btn.configure(state="normal" if ok else "disabled")

    def export_to_sequence(self):
        """应用到序列: copy the meteor-passing frames into <prefix><original>
        and keep this scan's result as <original>.smm next to it."""
        if self.busy:
            return
        if not self.var_mode.get() or self.siril is None:
            return
        if self._target_kind != "sequence":
            messagebox.showwarning("Meteor Scan", "当前结果不是序列的，无法导出到序列")
            return
        if not self._scanned_seq_mode:
            messagebox.showwarning(
                "Meteor Scan",
                "当前结果来自单帧扫描：勾选“应用到序列”后重新扫描，再导出到序列")
            return
        prefix = self.var_prefix.get().strip()
        err = valid_seq_prefix(prefix)
        if err:
            messagebox.showwarning("Meteor Scan", err)
            self._set_status(err)
            return
        base_msg = getattr(self, "_last_finish_msg", "")
        # a frame is in the new sequence when at least one of its rows is kept
        frames = sorted({i for (i, c, path, item) in self.rows if self.keep.get(item)})
        if not frames:
            self._set_status(f"{base_msg}；没有勾选的帧，未新建序列" if base_msg else "没有勾选的帧")
            return
        if len(frames) < 2:
            messagebox.showwarning(
                "Meteor Scan",
                "只有 1 帧有勾选的候选。Siril 序列至少需要 2 帧，无法新建序列。")
            self._set_status(f"{base_msg}；帧不足 2 帧，未新建序列" if base_msg else
                             "帧不足 2 帧，未新建序列")
            return
        info = _seq_info(self.siril)
        if info is None:
            self._set_status("读不到当前序列信息，未新建序列")
            return
        paths_by_index = {i: p for i, p in self._files.items() if p}
        self.busy = True
        self.btn_scan.configure(state="disabled")
        self._set_status(f"正在创建新序列 {prefix + _seq_base_name(info.get('seqname') or '')}…")
        threading.Thread(target=self._create_seq_worker, daemon=True,
                         args=(info, paths_by_index, frames, prefix)).start()

    def _create_seq_worker(self, info, paths_by_index, frames, prefix):
        try:
            name, directory = create_subset_sequence(
                info, paths_by_index, frames, prefix, self.workdir,
                status=lambda text: self.q.put(("status", text)))
        except Exception as e:              # noqa: BLE001
            self.q.put(("seq_error", str(e)))
            return
        loaded = False
        try:
            if self.siril is not None:
                # set_seq()/readseqfile() take a path, so an absolute one loads
                # even when the sequence landed outside Siril's working dir.
                self.siril.cmd("load_seq",
                               '"%s"' % os.path.join(directory, name + ".seq"))
                loaded = True
        except Exception:                   # noqa: BLE001 - the new sequence is valid regardless
            loaded = False
        # The .smm is written on the UI thread when seq_done arrives: it reads
        # Tk variables and touches the clear button, which belong to that thread.
        self.q.put(("seq_done", name, len(frames), loaded))

    def _write_smm(self):
        """Put the in-memory result next to the data as <name>.smm. Path or None.

        A mode-on scan binds the result to the ORIGINAL sequence (the one that
        was scanned), not to the subset just written: a subset has its own
        name and only a few frames, and the cache exists so that opening the
        full sequence again does not mean scanning it again. A mode-off scan
        only saw the frame on screen, so its .smm is named after that frame
        file - the same name that frame gets when opened as a single image.
        A FITSEQ frame has no file: its single-frame cache is named
        <container>_<frame> (see _fitseq_stems).
        """
        try:
            p = self.params()
        except CoreUnavailable:
            p = None
        # Same stem the lookup in _try_cache() / _refresh_cache_state() uses,
        # so what is written here is what the next scan finds. Empty for a
        # pixel-mode frame of a sequence (SER) in mode-off: there is no
        # per-frame file to name a single-frame cache after.
        stem = self._cache_stems_now[0] if self._cache_stems_now else ""
        path = smm_path(self._target_dir, stem)
        if not path:
            return None
        frame_cands = {i: r.get("candidates") or [] for i, r in self._results.items()}
        meta = dict(seq_mode=bool(self.var_mode.get()),
                    algorithm=self.var_sens.get(),
                    min_len_px=float(self.vars["minlen"].get()),
                    landscape_shift_px=float(self.vars["shift"].get()))
        if p is None:
            return None
        names = None
        if self._scanned_fitseq:
            names = {i: r["name"] for i, r in self._results.items() if r.get("name")}
        try:
            write_smm(path, self._target_kind, self._target_label,
                      self._target_dir, self._files, frame_cands, p, meta,
                      fitseq=self._scanned_fitseq, names=names)
        except Exception as e:              # noqa: BLE001 - the sequence is done regardless
            self._set_status(f"结果缓存写入失败：{e}")
            return None
        self._cache_file = path
        self._from_cache = False
        self._refresh_cache_state()
        return path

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
        self._results = dict(results)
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
        n_fail = len(self.failed)
        n_read = max(len(self._results) - n_fail, 0)
        if n_fail and not n_read:
            # Nothing was read: "没有候选" would read as a clean zero result.
            detail = self.failed[0]
            if len(detail) > 110:
                detail = detail[:107] + "…"
            msg = (f"读取失败：{detail}" if n_fail == 1
                   else f"读取失败：{n_fail} 帧都读不出来（{detail} 等）")
        elif hits:
            msg = f"完成：{hits} 帧有候选"
            if n_fail:
                msg += f"；另有 {n_fail} 帧读取失败"
        elif n_fail:
            msg = f"已读取 {n_read} 帧，没有候选；另有 {n_fail} 帧读取失败"
        else:
            msg = "完成：没有候选"
        if self.var_mode.get() and n_rm:
            msg += f"；序列过滤剔除 {n_rm} 条，保留 {n_kept} 条（可勾回）"
        if self.warned:
            # both the 8-bit bitmap (JPEG/PNG) warning and the 8-bit FITS one
            msg += f"；{len(self.warned)} 帧是 8 位（噪声模型失配，仅供参考）"
        if self._cache_stale:
            # the reason scrolled past during the scan; it is why this took minutes
            msg += f"；{self._cache_stale}，已重新检测"
        self._set_status(msg)
        return msg

    def _cell_name(self, i, r, header=None):
        """The 文件 column text (and error prefix) of one row."""
        if r.get("name"):
            return r["name"]
        path = r.get("path")
        if r.get("kind") == "fitseq":
            return _fits_cell(r.get("frame", i), path, header)
        return os.path.basename(path) if path else f"frame {i}"

    def _add_rows(self, i, r):
        if r.get("warn"):
            self.warned.append(self._cell_name(i, r, r.get("header")))
        if r.get("error"):
            self.failed.append(f"{self._cell_name(i, r)}: {r['error']}")
            return
        if not r["candidates"]:
            return
        name = self._cell_name(i, r, r.get("header"))
        # Siril's frame list numbers frames from 1 (COLUMN_INDEX = index + 1),
        # so the column says the same number the user sees in Siril.
        where = str(i + 1) if self._target_kind == "sequence" else ""
        for c in r["candidates"]:
            ang = float(np.degrees(np.arctan2(c["y2"] - c["y1"], c["x2"] - c["x1"])) % 180)
            seq = c.get("seq") or ""
            tag = {"static": "静止", "ray": "连续轨迹"}.get(seq, "")
            keep = not seq
            item = self.tree.insert("", "end",
                                    image=(self._chk_on if keep else self._chk_off),
                                    values=(where, name, f"{c['length_px']:.0f}", f"{ang:.0f}",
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
        item = self.tree.identify_row(event.y)
        if self.tree.identify_column(event.x) == "#0":
            # the check column toggles the keep mark
            if item and item in self.keep:
                self.keep[item] = not self.keep[item]
                self._mark_keep(item)
                self._update_count()
                self._update_export_state()
            return
        # any other column: show that meteor in Siril. A double click would
        # trigger this twice; the second one finds the same frame and is a no-op.
        if item:
            self.tree.selection_set(item)
            self.open_selected(item)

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
            if self._scanned_fitseq:
                r = self._results.get(i) or {}
                fname = r.get("name") or _fits_cell(i, path, None)
            else:
                fname = os.path.basename(path) if path else f"frame {i}"
            rows.append(dict(frame=i, file=fname,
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
        # The same export also saves the result as a .smm next to the frames:
        # this is the only export a single image has, and without it a
        # single-frame scan could never be cached.
        smm = self._write_smm()
        if smm:
            self._set_status(f"{self.lbl_status.cget('text')}；检测结果存为 "
                             f"{os.path.basename(smm)}")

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
        """Draw the checked candidates of the frame on screen on Siril's overlay."""
        if self.siril is None or not self.rows:
            messagebox.showinfo("Meteor Scan", "先跑一次扫描")
            return
        sel = self._selected_cands()
        if not sel:
            messagebox.showinfo("Meteor Scan", "没有勾选任何候选")
            return
        try:
            if self._target_kind == "sequence" and self._sequence_open():
                # same frame only: `load` would close the sequence (see open_selected)
                info = _seq_info(self.siril)
                cur = info["index"] if info is not None else -1
                cands = [c for (i, c, _pth) in sel if i == cur]
                if not cands:
                    where = (f"第 {cur + 1} 帧" if cur >= 0
                             else "一张不属于该序列的单图")
                    frames = sorted({i + 1 for (i, _c, _p) in sel})
                    self._set_status(f"Siril 当前显示{where}，勾选的候选在第 "
                                     f"{'、'.join(map(str, frames))} 帧；"
                                     f"点表格里那一行即可跳转")
                    return
            else:
                path = sel[0][2]
                if self._scanned_fitseq:
                    messagebox.showinfo(
                        "Meteor Scan",
                        "这是单文件序列（FITSEQ）里的帧，没有单独的帧文件，无法单独打开叠加")
                    return
                if not path or not os.path.isfile(path):
                    messagebox.showwarning("Meteor Scan", "找不到该帧文件")
                    return
                cands = [c for (_, c, pth) in sel if pth == path]
                cur = None
                try:
                    cur = self.siril.get_image_filename()
                except Exception:           # noqa: BLE001
                    cur = None
                if not (cur and os.path.normcase(os.path.abspath(cur))
                        == os.path.normcase(os.path.abspath(path))):
                    self.siril.cmd("load", f'"{path}"')
            if self._draw_candidates(cands):
                self._set_status(f"已在 Siril 叠加层标出 {len(cands)} 条勾选候选（不写文件）")
        except Exception as e:              # noqa: BLE001
            messagebox.showerror("Meteor Scan", f"叠加失败：\n{e}")

    def clear_cache(self):
        """Delete the .smm files of the current target so the next scan is a
        real one. Only those files are touched, and only after a confirmation
        that lists them."""
        if self.busy:
            return
        kind = "sequence" if self._last_is_seq else "image"
        files = list_smm(self._cache_dir(kind, self._last_fn), self._cache_stems_now)
        if not files:
            self._set_status("没有可清理的缓存：这个目标还没有导出过检测结果")
            return
        msg = "删除下面的检测结果缓存？下次扫描会重新检测，序列和图像文件不受影响。\n\n"
        msg += "\n".join(files)
        if not messagebox.askyesno("Meteor Scan", msg):
            return
        gone, failed = 0, []
        for f in files:
            try:
                os.remove(f)
                gone += 1
            except OSError as e:
                failed.append(f"{os.path.basename(f)}: {e}")
        self._refresh_cache_state()
        if failed:
            messagebox.showerror("Meteor Scan", "有缓存未能删除：\n" + "\n".join(failed))
        self._set_status(f"已删除 {gone} 个缓存文件，下次扫描将重新检测")

    def stop_scan(self):
        self.cancel.set()
        self._set_status("正在停止…")

    # -- actions -----------------------------------------------------------

    def _row_of(self, item):
        return next((r for r in self.rows if r[3] == item), None)

    def open_selected(self, item=None):
        """Show the clicked row's meteor in Siril's main viewport.

        A single image is loaded if it is not the one on screen. For a loaded
        sequence that must not be done: Siril's `load` goes through
        open_single_image(), which starts with close_sequence(), so every
        frame of the sequence would be closed to show one of them. Siril 1.4.4
        has no command that moves a loaded sequence to another frame either
        (the frame slider calls seq_load_image() from inside the GUI), so when
        the candidate is on a frame that is not on screen the jump is put on
        hold until the user gets there with the slider; _check_pending_goto()
        then draws the box the moment that frame appears.
        """
        sel = (item,) if item else self.tree.selection()
        if not sel or self.siril is None:
            return
        row = self._row_of(sel[0])
        if row is None:                      # tree and rows can drift apart mid-scan
            return
        i, cand, path, _ = row
        self._pending_goto = None
        if self._scanned_fitseq and not (self._target_kind == "sequence"
                                          and self._sequence_open()):
            messagebox.showinfo(
                "Meteor Scan",
                "结果来自单文件序列（FITSEQ）的帧，Siril 里现在没有加载该序列，"
                "无法框选；重新加载序列并切到这一帧后再点这一行")
            return
        if self._target_kind == "sequence" and self._sequence_open():
            cur = _seq_info(self.siril)
            cur = cur["index"] if cur is not None else -1
            if cur == i:
                try:
                    self._mark_on_display(i, cand)
                except Exception as e:      # noqa: BLE001
                    messagebox.showerror("Meteor Scan", f"无法框选：\n{e}")
                return
            # not on screen: the user has to bring that frame up
            self._pending_goto = (i, cand)
            shown = f"第 {cur + 1} 帧" if cur >= 0 else "一张单图"
            self._set_status(f"候选在第 {i + 1} 帧，Siril 当前是{shown}；"
                             f"在 Siril 里切到第 {i + 1} 帧，框会自动画出")
            try:
                self.siril.log(f"Meteor Scan: candidate is in frame {i + 1}, "
                               f"Siril shows {shown}. Switch to frame {i + 1} "
                               f"in the frame slider or the frame list to see it.")
            except Exception:               # noqa: BLE001
                pass
            return
        if path is None:
            messagebox.showinfo("Meteor Scan", "该帧没有对应文件，无法在 Siril 中打开")
            return
        if self._scanned_fitseq:
            # A FITSEQ frame lives inside the container: `load` on the container
            # would only show frame 1 and close the sequence, so never load it.
            messagebox.showinfo(
                "Meteor Scan",
                "这是单文件序列（FITSEQ）里的帧，没有单独的帧文件，不能在 Siril 里单独打开；"
                "序列还加载着时请在帧滑块或帧列表里切到这一帧")
            return
        if not os.path.isfile(path):
            messagebox.showwarning("Meteor Scan", f"文件已不在这里：\n{path}")
            return
        try:
            self._open_and_mark(path, cand, i)
        except Exception as e:              # noqa: BLE001
            messagebox.showerror("Meteor Scan", f"无法打开：\n{e}\n\n{path}")

    def _check_pending_goto(self):
        """Called from _poll: has Siril reached the frame a click is waiting for?"""
        pend = self._pending_goto
        if not pend or self.siril is None:
            return
        i, cand = pend
        try:
            info = _seq_info(self.siril)
        except Exception:                   # noqa: BLE001
            return
        if info is None:
            self._pending_goto = None       # sequence closed: nothing to wait for
            return
        if info["index"] != i:
            return
        self._pending_goto = None
        try:
            self._mark_on_display(i, cand)
        except Exception as e:              # noqa: BLE001
            self._set_status(f"已在第 {i + 1} 帧，但框选失败：{e}")

    def _open_and_mark(self, path, cand, i):
        """Single image: load the file if it is not the one on screen, then mark."""
        cur = None
        try:
            cur = self.siril.get_image_filename()
        except Exception:                   # noqa: BLE001
            cur = None
        same = bool(cur) and (os.path.normcase(os.path.abspath(cur))
                              == os.path.normcase(os.path.abspath(path)))
        if not same:
            # The path must be quoted: sirilpy joins arguments without quoting,
            # so a path containing a space would arrive as two arguments.
            self.siril.cmd("load", f'"{path}"')
        self._mark_on_display(i, cand)

    def _mark_on_display(self, i, cand):
        """Box the candidate on whatever Siril is showing, which must already be
        frame `i`, and draw the frame's kept candidates on the overlay.

        boxselect takes top-down coordinates, the same as the detector. No y
        flip: verified by cropping a candidate's own box with siril-cli, the
        crop shows exactly that feature. (The earlier flip, copied from the
        FITS CSV convention where findstar reports bottom-up, put the box at
        the mirrored position.)
        """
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
        # mark the whole frame's checked candidates, the picked one in red.
        # Matched on the frame index, not on the file: a FITSEQ / SER frame has
        # no file of its own.
        others = [c for (j, c, _pth, item) in self.rows
                  if j == i and (self.keep.get(item) or c is cand)]
        if self._draw_candidates(others, highlight=cand):
            self._set_status(f"已在第 {i + 1} 帧标出这条候选")


def main():
    if not HAVE_TK:
        raise SystemExit("this python has no tkinter; Siril's own venv does")

    root = tk.Tk()
    root.withdraw()                     # no white flash before the theme lands
    UI.apply_theme(root)
    ico = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "icons", "icon.ico")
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

    # Centre on screen, clamped to what the display actually has. Both the
    # size and the minimum follow the layout: a fixed 600 px height cut the
    # bottom button row off (the window asked for 667), which nobody noticed
    # until that row grew a second button.
    root.update_idletasks()
    req_w, req_h = root.winfo_reqwidth(), root.winfo_reqheight()
    w = min(880, root.winfo_screenwidth() - 60)
    h = min(max(600, req_h), root.winfo_screenheight() - 90)
    root.minsize(min(720, w), min(max(540, req_h), h))
    x = max(0, (root.winfo_screenwidth() - w) // 2)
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

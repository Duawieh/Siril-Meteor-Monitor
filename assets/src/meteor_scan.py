#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
meteor_scan.py — find meteor / satellite trails in stacks of raw light frames.

Detection is frame-by-frame over a local background model, never a stack: on long
unguided sessions the field drifts and rotates, so a temporal median smears the stars
and leaves a gradient that a line detector turns into hundreds of false trails.

Sub-commands
------------
scan        single-frame linear detection (~0.25 s/frame at 16 MP). With --sequence,
            a candidate that repeats in an adjacent frame is marked "static" (roof
            edge, laser, glow) or "ray" (satellite, plane, bird) in the `seq` column.
            Only for a real time series.
transient   group-median search after ECC registration. Slow, catches any shape; use
            it to cross-check a negative result.
selftest    inject synthetic ordinary meteors (random position, direction, brightness,
            PSF-limited width) into a real frame, one per trial, and report what the
            detector finds per magnitude tier. --efficiency draws the efficiency curve.

Requirements: numpy, opencv-python.

    python meteor_scan.py scan  <dir>/lights --annotate 10
    python meteor_scan.py scan  <dir>/nightscape --sequence
    python meteor_scan.py transient <dir>/lights --group 20
    python meteor_scan.py selftest <dir>/lights/Light_0001.fit
    python meteor_scan.py selftest <dir>/lights/Light_0001.fit --seed 3 --count 24
    python meteor_scan.py selftest <dir>/lights/Light_0001.fit --efficiency --per-mag 20

Results go to results.csv, plus optional annotated JPEGs.
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import sys
import threading
import time
from dataclasses import dataclass, asdict

import numpy as np
import cv2

# ----------------------------------------------------------------------------- FITS

_DTYPE = {8: ">u1", 16: ">i2", 32: ">i4", -32: ">f4", -64: ">f8"}


def read_header(path: str, max_blocks: int = 64) -> dict:
    """Minimal FITS header reader: returns keyword -> string value, plus '_DATA_START'."""
    hdr: dict = {}
    with open(path, "rb") as fh:
        raw = fh.read(2880 * max_blocks)
    pos = 0
    while pos + 80 <= len(raw):
        card = raw[pos:pos + 80].decode("ascii", "replace")
        pos += 80
        key = card[:8].strip()
        if key == "END":
            break
        if card[8:10] == "= ":
            val = card[10:].split("/")[0].strip()
            if val.startswith("'"):
                val = val.strip("'").strip()
            hdr[key] = val
    hdr["_DATA_START"] = ((pos + 2879) // 2880) * 2880
    return hdr


def _avg_planes(arr: np.ndarray) -> np.ndarray:
    if arr.ndim == 3:
        # A 3-plane RGB cube arrives as (planes, H, W) - planes vary slowest.
        # Averaging axis 2 there collapsed (3, H, W) to (3, H), which binned
        # to an empty array and hung residual(). Keep HWC (H, W, 3) working too.
        arr = arr.mean(axis=2) if arr.shape[2] in (3, 4) else arr.mean(axis=0)
    return arr


_EVEN_PRIMARY = (
    b"SIMPLE  =                    T / file does conform to FITS standard".ljust(80)
    + b"BITPIX  =                    8 / array data type".ljust(80)
    + b"NAXIS   =                    0 / number of array dimensions".ljust(80)
    + b"EXTEND  =                    T / FITS dataset may contain extensions".ljust(80)
    + b"END".ljust(80)
)
_EVEN_PRIMARY = _EVEN_PRIMARY + b" " * ((-len(_EVEN_PRIMARY)) % 2880)


def _astropy_fits():
    try:
        from astropy.io import fits
    except ImportError as e:
        raise IOError("compressed FITS (.fit.fz) needs astropy: pip install astropy") from e
    return fits


def _decode_hdu(fits, blob: bytes, want_image: bool):
    """One HDU blob (primary or BINTABLE, exactly as stored) -> (data, header)."""
    import io
    buf = io.BytesIO(blob)
    with fits.open(buf, memmap=False) as hdul:
        for hdu in hdul:
            try:
                data = hdu.data
            except Exception:           # noqa: BLE001 - a broken extension, try the next
                continue
            if data is None or np.ndim(data) < 2 or np.size(data) == 0:
                continue
            if want_image and not isinstance(hdu, (fits.PrimaryHDU, fits.ImageHDU,
                                                   fits.CompImageHDU)):
                continue
            hdr = {k: str(v) for k, v in hdu.header.items()}
            return data, hdr
    return None, {}


def _read_fits_compressed(path: str):
    """Decode a tile-compressed FITS (.fit.fz / fpack) with astropy.

    Such a file has no image in its primary HDU: an empty primary (NAXIS=0)
    followed by a ZIMAGE BINTABLE, or the BINTABLE itself. numpy cannot
    decode it; astropy can. Only imported when such a file is actually read.
    """
    fits = _astropy_fits()
    with fits.open(path, memmap=False) as hdul:
        for hdu in hdul:
            try:
                data = hdu.data
            except Exception:           # noqa: BLE001 - a broken extension, try the next
                continue
            if data is None or np.ndim(data) < 2 or np.size(data) == 0:
                continue
            hdr = {k: str(v) for k, v in hdu.header.items()}
            return np.asarray(_avg_planes(np.asarray(data, dtype=np.float32)),
                              dtype=np.float32), hdr
    raise ValueError("no image data in FITS file")


# ---------------------------------------------------------------- FITSEQ (single-file sequence)
# Siril's "FITS sequence" container: one file holding every frame as its own
# HDU. Frame 1 is an uncompressed primary image, frames 2..N are RICE-compressed
# BINTABLE extensions (ZIMAGE=T). The extension can be .fit, .fits or .fit.fz
# (fz = compression on). It is NOT a tile-compressed single image: the file is
# a sequence, and astropy cannot be pointed at it (walking 36 000 HDUs lazily
# takes minutes and the header offsets are not where a random access expects
# them). The index below is the walk itself: header size + data size per HDU,
# ~1.6 s for 36 000 HDUs on a 66 GB file. Each frame is then read on its own:
# uncompressed data with numpy, a compressed HDU as a 2-HDU file that astropy
# decodes in ~60 ms.

_FITSEQ_CACHE: dict = {}
_FITSEQ_CACHE_MAX = 8


def _fits_header_at(fh, start: int):
    """(cards, header_end) of the header starting at `start`; END included."""
    fh.seek(start)
    cards = []
    pos = start
    while True:
        block = fh.read(2880)
        if len(block) < 2880:
            raise ValueError(f"FITS header truncated at byte {pos}")
        for i in range(0, 2880, 80):
            card = block[i:i + 80]
            if card[:3] == b"END":
                return cards, pos + i + 80
            cards.append(card)
        pos += 2880


def _card_kv(card: bytes):
    if len(card) < 10 or card[8:10] != b"= ":
        return None, None
    key = card[:8].decode("ascii", "replace").strip()
    val = card[10:].split(b"/", 1)[0].decode("ascii", "replace").strip().strip("' ")
    return key, val


def _fits_kv(cards) -> dict:
    out = {}
    for c in cards:
        k, v = _card_kv(c)
        if k:
            out[k] = v
    return out


def fitseq_index(path: str) -> list:
    """[(start, hdr_end, end)] per image HDU of a FITSEQ file, cached.

    Same HDUs Siril shows as frames: its _find_hdus() skips the auxiliary
    tables (ICCProfile, Thumbnail, HDRLET, WCS, D2IM) and keeps every
    NAXIS >= 2 HDU with data. `end` is the HDU's last byte + 1 (2880-aligned).
    Only the byte ranges are kept: a 36 000-frame container has 36 000 HDUs
    and their headers would sit in memory for the whole scan (30 MB+) for a
    single scan. read_fitseq_frame() re-reads one header - one 2880 B block.
    """
    st = os.stat(path)
    key = os.path.normcase(os.path.abspath(path))
    sig = (int(st.st_size), int(st.st_mtime))
    hit = _FITSEQ_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    out = []
    with open(path, "rb") as fh:
        pos = 0
        while pos + 2880 <= sig[0]:
            cards, end_pos = _fits_header_at(fh, pos)
            hdr_end = pos + ((end_pos - pos + 2879) // 2880) * 2880
            kv = _fits_kv(cards)
            try:
                naxis = int(kv.get("NAXIS", "0") or 0)
                bitpix = int(kv.get("BITPIX", "0") or 0)
                pcount = int(kv.get("PCOUNT", "0") or 0)
                gcount = int(kv.get("GCOUNT", "1") or 1)
                dims = [int(kv.get(f"NAXIS{i}", "0") or 0) for i in range(1, naxis + 1)]
            except ValueError:
                raise ValueError("FITSEQ 头关键字无效") from None
            nbytes = 0
            if naxis > 0 and all(d > 0 for d in dims):
                n = abs(bitpix) // 8
                for d in dims:
                    n *= d
                nbytes = (n + pcount) * gcount
            end = hdr_end + ((nbytes + 2879) // 2880) * 2880 if nbytes > 0 else hdr_end
            ext = kv.get("EXTNAME", "")
            skip = ext.startswith(("ICCProfile", "Thumbnail", "HDRLET", "WCS", "D2IM"))
            if not skip and naxis >= 2 and nbytes > 0:
                out.append((pos, hdr_end, end))
            if end <= pos:
                break
            pos = end
    _FITSEQ_CACHE[key] = (sig, out)
    while len(_FITSEQ_CACHE) > _FITSEQ_CACHE_MAX:
        _FITSEQ_CACHE.pop(next(iter(_FITSEQ_CACHE)))
    return out


def _hdu_kv_at(fh, start: int) -> dict:
    cards, _end = _fits_header_at(fh, start)
    return _fits_kv(cards)


def _hdu_bytes(fh, start: int, end: int) -> bytes:
    fh.seek(start)
    blob = fh.read(end - start)
    if len(blob) != end - start:
        raise IOError(f"short read in FITSEQ at byte {start}: {len(blob)}/{end - start}")
    return blob


def _fits_image_from_buffer(raw: bytes, dims, bitpix: int, bscale, bzero):
    """Uncompressed image bytes (FITS order: first axis fastest) -> 2-D float32."""
    buf = np.frombuffer(raw, dtype=np.dtype(_DTYPE[bitpix]), count=int(np.prod(dims)))
    if buf.size != int(np.prod(dims)):
        raise IOError(f"short read: got {buf.size} of {int(np.prod(dims))} px")
    arr = _avg_planes(buf.reshape(dims[::-1]))
    if bscale != 1 or bzero != 0:
        arr = arr.astype(np.float32) * bscale + bzero
    return np.asarray(arr, dtype=np.float32)


def read_fitseq_frame(path: str, index: int, binning: int | None = None):
    """One frame of a FITSEQ container -> (array, header, kind).

    A compressed HDU is decoded by astropy from the HDU bytes alone, glued
    behind an empty primary: that is a valid 2-HDU file, so astropy never
    walks the 36 000 HDUs of the real container.
    """
    idx = fitseq_index(path)
    if not 0 <= index < len(idx):
        raise IndexError(f"frame {index} out of range (container has {len(idx)} frames)")
    start, hdr_end, end = idx[index]
    with open(path, "rb") as fh:
        kv = _hdu_kv_at(fh, start)
        compressed = (kv.get("XTENSION", "").upper() == "BINTABLE"
                      or kv.get("ZIMAGE", "").upper() == "T" or "ZCMPTYPE" in kv)
        if compressed:
            raw = _hdu_bytes(fh, start, end)
        else:
            naxis = int(kv.get("NAXIS", "0") or 0)
            dims = [int(kv.get(f"NAXIS{i}", "0") or 0) for i in range(1, naxis + 1)]
            bitpix = int(kv["BITPIX"])
            nbytes = int(np.prod(dims)) * (abs(bitpix) // 8)
            raw = _hdu_bytes(fh, hdr_end, hdr_end + nbytes)
    if compressed:
        data, hdr = _decode_hdu(_astropy_fits(), _EVEN_PRIMARY + raw, True)
        if data is None:
            raise ValueError(f"frame {index}: compressed HDU did not decode")
        a = np.asarray(_avg_planes(np.asarray(data, dtype=np.float32)), dtype=np.float32)
    else:
        a = _fits_image_from_buffer(raw, dims, bitpix,
                                    float(kv.get("BSCALE", 1) or 1),
                                    float(kv.get("BZERO", 0) or 0))
        hdr = kv
    if binning:
        a = bin_array(a, binning)
    return a, hdr, "fitseq"


def read_fits(path: str):
    """Read a FITS image. 3-D data (RGB) is averaged to 2-D. Returns float32 array + header."""
    hdr = read_header(path)
    if "BITPIX" not in hdr:
        with open(path, "rb") as fh:
            head = fh.read(16)
        raise ValueError(f"not a FITS file (first bytes: {head!r})")
    naxis = int(hdr.get("NAXIS", 0) or 0)
    dims = [int(hdr.get(f"NAXIS{i}", 0) or 0) for i in range(1, naxis + 1)]
    if (hdr.get("ZIMAGE", "").upper() == "T"
            or hdr.get("XTENSION", "").upper() == "BINTABLE"
            or naxis == 0 or not dims or min(dims) <= 0):
        # Tile-compressed FITS: the pixels live in a compressed BINTABLE, not
        # as a plain image in the primary HDU.
        return _read_fits_compressed(path)
    bitpix = int(hdr["BITPIX"])
    dt = np.dtype(_DTYPE[bitpix])
    npx = int(np.prod(dims))
    with open(path, "rb") as fh:
        fh.seek(hdr["_DATA_START"])
        buf = np.fromfile(fh, dtype=dt, count=npx)
    if buf.size != npx:
        raise IOError(f"short read: {path} ({buf.size}/{npx} px)")
    # FITS is column-major: the first axis varies fastest.
    arr = buf.reshape(dims[::-1])
    arr = _avg_planes(arr)
    bscale = float(hdr.get("BSCALE", 1) or 1)
    bzero = float(hdr.get("BZERO", 0) or 0)
    if bscale != 1 or bzero != 0:
        arr = arr.astype(np.float32) * bscale + bzero
    return np.asarray(arr, dtype=np.float32), hdr


# ------------------------------------------------------------------- frame preparation

@dataclass
class Params:
    binning: int = 4          # CFA-safe: every 4x4 block holds equal R/G/B pixels
    block: int = 64           # background block size, binned px
    pad: int = 96             # reflect padding for the background model
    smooth: float = 1.0       # gaussian sigma before thresholding, binned px
    interp: str = "cubic"     # background interpolation: "cubic" (default), "linear",
                              # or "median3" (3x3 median on the block grid, then cubic -
                              # SExtractor's BACK_FILTERSIZE 3, robust against a bright
                              # star or a meteor sitting inside one block)
    sigma: float = 3.5        # detection threshold, in units of the robust sigma
    edge_top: int = 4         # Border band kept out of the Hough MASK only, binned px
    edge_bottom: int = 4      # (4 = 16 original px). Not sensor specific. Every
    edge_left: int = 4        # measurement (profile, flank, width, arc) still reads
    edge_right: int = 4       # the full frame, so a meteor that leaves through an
                              # edge is measured along its whole visible length.
                              # These used to be 20/45/24/24, which hid 76% of
                              # starfalls001. The diffuse corner patch the old bands
                              # were hiding is now rejected by the flank gate in
                              # detect_lines(). The result does not depend on the
                              # band width: measured at 0, 2, 4, 6 and 8 binned px,
                              # the faint preset finds the same 11 trails at every
                              # width, and on all 600 lights it returns 1 candidate
                              # at 0 and at 4 (a real satellite trail).
    max_gap: int = 3          # allowed gap between collinear segments, binned px
    dedup: int = 25
    med_min: float = 3.5      # median SNR along the candidate
    p10_min: float = 2.0      # 10th percentile SNR along the candidate
    cont_min: float = 0.90    # fraction of samples above 1.5 sigma

    @classmethod
    def faint(cls, **kw):
        """Preset for dim trails: lower every gate, not just the seeding threshold.

        At min_len 96 on the nine meteor layers this finds all 11 gated trails plus
        the aircraft band with 0 other candidates; the standard preset finds 7. The
        other 4 sit below its floor: their median is 2.2-3.6 sigma, so no single gate
        could have saved them.

        Cost, on 600 lights of one night: standard 0, this 1, and that one is a real
        satellite trail (frame 0263). On 8-bit composites: 8 -> 16, most of them noise,
        because a stretched composite has no Gaussian noise left to lean on. Keep the
        standard preset for anything that is not a raw frame.

        Do not lower sigma further: at 1.6 the mask fills with noise and the brightest
        meteor in the set (23 sigma) is lost.
        """
        d = dict(sigma=2.0, snr_min=20.0, cont_min=0.70, med_min=2.0, p10_min=0.8,
                 width_max=5.0, sag_max=0.10, max_gap=10)
        d.update(kw)
        return cls(**d)
    snr_min: float = 45.0     # integrated SNR = med * sqrt(length)
    width_max: float = 5.0    # ridge half width at half maximum, binned px.
                              # A trail is 1-4 px; a dark railing or wide roof 6-30.
                              # Measured: the two real meteors come out at 3.5 and 4.0,
                              # the building edges above 5. A reflective roof edge or a
                              # lit drainpipe is NOT wide (2.0-3.2, as narrow as a
                              # trail, passing every gate); only the sequence filter
                              # tells those apart.
    width_peak_min: float = 40.0  # a candidate wider than width_max still passes when
                              # its 95th-percentile peak on the UNBLURRED binned frame
                              # reaches this many times the blur-free noise, AND both
                              # flanks are at sky (med - flank >= med_min). Binning
                              # integrates a wide band, so on the blurred detection
                              # residual a dim 40 px roof reads 26 sigma and no
                              # threshold can separate it from a fireball; without
                              # the blur a fireball core reads ~60x, the roof ~3x.
                              # 0 disables the exemption.
    sag_max: float | None = 0.03   # max sagitta / chord, None disables the arc gate


# ---------------------------------------------------------------- landscape shift hint
SIDEREAL_ARCSEC = 15.0411      # arcsec / s, sky motion of the ground on an equatorial mount
EDGE_DISTORTION = 1.26          # local scale at the edge of a 23 mm field / centre, pinhole worst case
GUIDE_MARGIN = 1.25             # guiding error, periodic error, polar misalignment: +25 %


def suggest_shift(hdr: dict | None) -> tuple[float, float, str] | None:
    """Landscape drift per frame from the FITS header -> (drift_px, suggested_px, note).

    On an equatorial mount the stars sit still and the ground slides at the
    sidereal rate. The pixel scale comes from FOCALLEN + XPIXSZ (what every ASIAIR
    / camera raw has) or, failing that, from a solved WCS (CDELT or the CD matrix).
    Nothing in the header says whether the mount tracks, so the caller decides
    whether to apply the value; this only answers "if it tracks, how far?".

    suggested = ceil(drift x EDGE_DISTORTION x GUIDE_MARGIN), i.e. the centre-of-field
    drift widened for the pinhole scale change at the field edge and for ordinary
    guiding error. The two factors are fixed, not derived: neither distortion nor
    guiding error is observable from the header, and the search itself already
    tolerates ~3 px across the line, so a tighter number buys nothing. Returns None
    when the header lacks what is needed; (0, 0, note) when the drift rounds to 0.
    """
    if not hdr:
        return None

    def num(*keys):
        for k in keys:
            v = hdr.get(k)
            if v is None or v == "":
                continue
            try:
                return float(str(v).split("/")[0].strip().strip("'").strip())
            except ValueError:
                continue
        return None

    scale = None   # arcsec / px at the field centre
    how = ""
    focal, pix = num("FOCALLEN", "FOCAL"), num("XPIXSZ", "PIXSZ1", "XPIXSZ1")
    if focal and pix and focal > 0 and pix > 0:
        scale = 206.264806 * pix / focal
        how = f"{focal:g} mm / {pix:g} µm"
    else:
        # Standard WCS: CDELT and the CD matrix are DEGREES per pixel, always
        # (FITS WCS paper I/II). No guessing at arcseconds - a 0.43 "/px long
        # focus and a mislabelled 0.43 deg would be indistinguishable.
        cd11, cd12, cd21, cd22 = num("CD1_1"), num("CD1_2"), num("CD2_1"), num("CD2_2")
        cdelt = num("CDELT1")
        if cd11 is not None and cd22 is not None and cd12 is not None and cd21 is not None:
            det = abs(cd11 * cd22 - cd12 * cd21)
            if det > 0:
                scale = (det ** 0.5) * 3600.0
                how = "WCS CD 矩阵"
        elif cdelt:
            scale = abs(cdelt) * 3600.0
            how = "WCS CDELT"
    if scale is None or scale <= 0:
        return None
    exptime = num("EXPTIME", "EXPOSURE", "TELAPSE")
    if not exptime or exptime <= 0:
        return None
    drift = exptime * SIDEREAL_ARCSEC / scale
    # round to 0.01 px for the note, then decide
    if drift < 0.5:
        return 0.0, 0.0, f"{how}, {exptime:g} s → 每帧漂移 {drift:.2f} px，无需搜索"
    import math
    sug = int(math.ceil(drift * EDGE_DISTORTION * GUIDE_MARGIN))
    return drift, float(sug), (f"{how}, {exptime:g} s → 每帧漂移 {drift:.1f} px，"
                               f"含边缘畸变与导星余量 ×{EDGE_DISTORTION * GUIDE_MARGIN:.2f} → {sug} px")


def bin_array(a: np.ndarray, binning: int = 4) -> np.ndarray:
    """Block-average a 2-D array. Used for both FITS files and arrays handed over by Siril."""
    hh, ww = a.shape[:2]
    if binning <= 1:
        return np.asarray(a, dtype=np.float32)
    hh -= hh % binning
    ww -= ww % binning
    b = a[:hh, :ww].reshape(hh // binning, binning, ww // binning, binning).mean(axis=(1, 3))
    return b.astype(np.float32)


def load_binned(path: str, binning: int = 4) -> tuple[np.ndarray, dict]:
    a, hdr = read_fits(path)
    return bin_array(a, binning), hdr


def _load_pillow(path: str) -> np.ndarray:
    """Decode with Pillow: the fallback for what OpenCV's build cannot read.

    OpenCV 5.0 has no JPEG XL decoder; Pillow reads JXL once pillow-jxl-plugin
    is installed (the plugin pip-installs it when the target is a .jxl file).
    Colour is averaged and alpha dropped, the same 2-D shape cv2's path gives.
    """
    try:
        import pillow_jxl  # noqa: F401 - registers the JPEG XL opener with Pillow
    except ImportError:
        pass
    from PIL import Image
    with Image.open(path) as im:
        if im.mode in ("P", "PA", "1", "CMYK", "YCbCr", "LAB", "HSV"):
            im = im.convert("RGB")
        return np.asarray(im)


def load_any(path: str, binning: int = 4) -> tuple[np.ndarray, dict, str]:
    """FITS first, then any image OpenCV or Pillow can read.

    Siril sequences are usually FITS, but a sequence built from exported TIFFs is
    perfectly legal and used to (validly) kill the whole scan with KeyError: BITPIX.
    The formats Siril itself opens are covered: FITS (incl. .fit.fz), BMP, JPEG,
    JPEG XL, PNG, TIFF and Netpbm (.ppm/.pnm/.pgm).
    """
    try:
        a, hdr = read_fits(path)
        return bin_array(a, binning), hdr, "fits"
    except Exception as fits_err:  # noqa: BLE001 - any failure means "try something else"
        # cv2.imread() cannot open a non-ASCII path on Windows (it returns None and only
        # warns). Decoding bytes works for Chinese directory and file names.
        img = None
        try:
            buf = np.fromfile(path, dtype=np.uint8)
            if buf.size:
                img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        except Exception:               # noqa: BLE001
            img = None
        if img is None:
            try:
                img = _load_pillow(path)
            except Exception:           # noqa: BLE001 - Pillow not installed / no decoder
                img = None
        if img is None:
            if "needs astropy" in str(fits_err):
                raise
            hint = ""
            if os.path.splitext(path)[1].lower() == ".jxl":
                import importlib.util
                if importlib.util.find_spec("pillow_jxl") is None:
                    hint = "; JPEG XL needs pillow-jxl-plugin: pip install pillow-jxl-plugin"
            raise IOError(f"{fits_err}; not a readable image either{hint}") from fits_err
        raw = np.asarray(img)
        a = raw.astype(np.float32)
        if a.ndim == 3:
            if a.shape[2] == 2:             # gray + alpha: keep the gray plane
                a = a[..., 0]
            else:
                a = a[..., :3].mean(axis=2)
        # 8-bit input: the noise model is not Gaussian any more (quantisation, JPEG,
        # an already stretched stack). Say so instead of returning confident nonsense.
        # Only integer samples can be "8-bit": a float TIFF/PNG whose values happen
        # to sit below 255 is real floating-point data, not a quantised bitmap.
        bit8 = (np.issubdtype(raw.dtype, np.integer)
                and float(a.max()) <= 255.5)
        return bin_array(a, binning), {"_BIT8": "1" if bit8 else "0"}, "image"


INTERP_METHODS = ("cubic", "linear", "median3")


def background(b: np.ndarray, block: int, pad: int, interp: str = "cubic") -> np.ndarray:
    """Block mean, reflected padding, upsample with `interp`.

    `interp` is one of INTERP_METHODS:
      "cubic"    bicubic upsampling of the block grid (default; smoothest gradients)
      "linear"   bilinear (no overshoot next to a steep vignette corner, faceted)
      "median3"  3x3 median filter on the block grid first, then bicubic. A bright
                 star or a fireball landing inside one block pulls that block's mean
                 up; the median of the neighbourhood puts it back (SExtractor's
                 BACK_FILTERSIZE 3). Costs one extra pass over a tiny grid.

    A block mean (not a morphological opening) keeps steep vignetting gradients
    smooth. An opening over a strong gradient produces a residual ridge that the
    Hough transform turns into hundreds of arcs.
    """
    H, W = b.shape
    p = cv2.copyMakeBorder(b, pad, pad, pad, pad, cv2.BORDER_REFLECT)
    Hp, Wp = p.shape
    bh, bw = max(Hp // block, 1), max(Wp // block, 1)
    sub = cv2.resize(p, (bw, bh), interpolation=cv2.INTER_AREA)
    if interp == "median3":
        sub = cv2.medianBlur(sub, 3) if (bw >= 3 and bh >= 3) else sub
    flag = cv2.INTER_LINEAR if interp == "linear" else cv2.INTER_CUBIC
    up = cv2.resize(sub, (Wp, Hp), interpolation=flag)
    return up[pad:pad + H, pad:pad + W]


def residual(b: np.ndarray, p: Params) -> tuple[np.ndarray, float]:
    """Background-subtracted, noise-normalised frame. Returns (clean, sigma).

    The clean frame has NO border bands zeroed. detect_lines() zeroes the band on
    its own copy for the Hough mask only and keeps this one for every measurement,
    so a meteor that runs into the border is measured along its full length.
    """
    r = b - background(b, p.block, p.pad, p.interp)
    r = cv2.GaussianBlur(r, (0, 0), p.smooth)
    sig = 1.4826 * np.median(np.abs(r - np.median(r)))
    sig = float(sig) if sig > 0 else 1.0
    return (r / sig).astype(np.float32), sig


def _masked(nr: np.ndarray, p: Params) -> np.ndarray:
    """Copy of nr with the border bands zeroed, for seeding only."""
    m = nr.copy()
    # A zero-width band must be a no-op. `m[-0:]` is the WHOLE array, so a 0
    # here used to zero the entire frame and the detector then found nothing.
    if p.edge_top > 0:
        m[:p.edge_top, :] = 0
    if p.edge_bottom > 0:
        m[-p.edge_bottom:, :] = 0
    if p.edge_left > 0:
        m[:, :p.edge_left] = 0
    if p.edge_right > 0:
        m[:, -p.edge_right:] = 0
    return m


def _profile(nr: np.ndarray, x1, y1, x2, y2):
    n = int(max(abs(x2 - x1), abs(y2 - y1))) + 1
    xs = np.linspace(x1, x2, n).astype(int).clip(0, nr.shape[1] - 1)
    ys = np.linspace(y1, y2, n).astype(int).clip(0, nr.shape[0] - 1)
    v = nr[ys, xs]
    m = float(np.mean(v))
    return (float(np.median(v)), float(np.percentile(v, 10)), float(v.max()), m,
            float(np.std(v) / m) if m > 0 else 99.0, float(np.mean(v > 1.5)))


def _ridge_width(nr: np.ndarray, x1, y1, x2, y2, band: int = 12, n: int = 60) -> float:
    """Median half width at half maximum across the candidate, in binned pixels.

    Separates a trail (as wide as the PSF, 1-2 px here) from a roof line or railing
    (5-30 px): length, integrated SNR and continuity all pass for architecture, width
    does not. A reflective edge is narrow enough to pass too; see filter_sequence().
    """
    h, w = nr.shape
    d = np.array([x2 - x1, y2 - y1], float)
    L = float(np.hypot(*d))
    if L < 8:
        return 99.0
    ux, uy = d / L
    vx, vy = -uy, ux
    ts = np.linspace(0.1, 0.9, n)
    widths = []
    for t in ts:
        cx = x1 + (x2 - x1) * t
        cy = y1 + (y2 - y1) * t
        offs = np.arange(-band, band + 0.5, 0.5)
        # clip to w-1.001, not w-1: the bilinear tap below reads x0+1 / y0+1, and a
        # sample pinned exactly on the last column made that read go out of bounds.
        # This crashed on a real light whose candidate ended on the right border.
        xs = np.clip(cx + offs * vx, 0, w - 1.001).astype(np.float32)
        ys = np.clip(cy + offs * vy, 0, h - 1.001).astype(np.float32)
        x0 = xs.astype(np.int32)
        y0 = ys.astype(np.int32)
        fx, fy = xs - x0, ys - y0
        prof = (nr[y0, x0] * (1 - fx) * (1 - fy) + nr[y0, x0 + 1] * fx * (1 - fy)
                + nr[y0 + 1, x0] * (1 - fx) * fy + nr[y0 + 1, x0 + 1] * fx * fy)
        peak = float(prof.max())
        if peak < 1.5:
            continue
        above = prof >= 0.5 * peak
        # longest run of samples above half maximum, in pixels
        best = cur = 0
        for a in above:
            cur = cur + 1 if a else 0
            best = max(best, cur)
        widths.append(best * 0.5)
    if not widths:
        return 99.0
    return float(np.median(widths))


def _raw_residual(b: np.ndarray, p: Params) -> tuple[np.ndarray, float]:
    """Unblurred binned residual and its robust noise sigma (computed at most once per frame)."""
    r = b - background(b, p.block, p.pad, p.interp)
    sig = 1.4826 * float(np.median(np.abs(r - np.median(r))))
    return r, sig


def _ridge_raw_peak(b: np.ndarray, x1, y1, x2, y2, p: Params,
                    raw_res: tuple[np.ndarray, float] | None = None) -> float:
    """Peak of a candidate on the BINNED-BUT-UNSMOOTHED frame, in units of the raw
    binned noise. This is what tells a fireball from a roof.

    The detection residual is blurred (p.smooth) and noise-normalised, and binning
    integrates a wide band: a 40 px wide dim roof edge reads 26 sigma there, above
    any threshold a fireball could be asked to clear. Without the blur, and divided
    by the blur-free noise, the two separate by an order of magnitude: the fireball's
    saturated core keeps its peak, the roof's spread-out light does not.
    """
    r, sig = raw_res if raw_res is not None else _raw_residual(b, p)
    if sig <= 0:
        return 0.0
    n = int(max(abs(x2 - x1), abs(y2 - y1))) + 1
    xs = np.linspace(x1, x2, n).astype(int).clip(0, r.shape[1] - 1)
    ys = np.linspace(y1, y2, n).astype(int).clip(0, r.shape[0] - 1)
    v = r[ys, xs]
    return float(np.percentile(v, 95)) / sig


def _merge_collinear(kept: list[dict], ang_tol: float = 6.0,
                     perp_tol: float = 12.0, gap_tol: float = 40.0) -> list[dict]:
    """Collapse segments that are really one trail cut into pieces by noise.

    `gap_tol` is the largest along-track gap (binned px) still bridged. The caller
    passes min_len / 2: 96 original px at the default min_len of 192. A gap wider than
    half the shortest acceptable trail is not a piece of the same meteor - a real
    trail interrupted that long has already been cut into two independent candidates
    by the Hough stage, and both pieces have to clear the gates on their own.
    """
    merged: list[dict] = []
    for c in sorted(kept, key=lambda d: -d["length"]):
        dx, dy = c["x2"] - c["x1"], c["y2"] - c["y1"]
        n = np.hypot(dx, dy)
        if n < 1e-6:
            continue
        ux, uy = dx / n, dy / n
        same = False
        for k in merged:
            kx, ky = k["x2"] - k["x1"], k["y2"] - k["y1"]
            kn = np.hypot(kx, ky)
            kux, kuy = kx / kn, ky / kn
            cosang = abs(ux * kux + uy * kuy)
            if cosang < np.cos(np.deg2rad(ang_tol)):
                continue
            mx, my = (c["x1"] + c["x2"]) / 2, (c["y1"] + c["y2"]) / 2
            perp = abs((mx - k["x1"]) * (-kuy) + (my - k["y1"]) * kux)
            if perp > perp_tol:
                continue
            # along-track gap between the two segments
            t = sorted([(c["x1"] - k["x1"]) * kux + (c["y1"] - k["y1"]) * kuy,
                        (c["x2"] - k["x1"]) * kux + (c["y2"] - k["y1"]) * kuy])
            gap = max(t[0] - kn, -t[1], 0.0)
            if gap <= gap_tol:
                same = True
                break
        if not same:
            merged.append(c)
    return merged


def _chain_arcs(kept: list[dict], nr: np.ndarray, gap_tol: float, ang_tol: float = 25.0,
                cont_min: float = 0.80, on_arc_tol: float = 8.0) -> list[dict]:
    """Stitch the chords Hough cuts a CURVED trail into back into one candidate.

    A wide-angle / fisheye meteor is a circular arc on the frame (see
    docs/geo_circle.svg); Progressive Probabilistic Hough only knows straight
    lines, so it returns the arc as several chords - some end to end, some
    overlapping, differing in direction by  theta ~ 8 * sag / L_arc  (7-8 deg
    for a 5 % arc). That is past _merge_collinear's 6 deg, so every chord became
    its own row and each measured a sagitta smaller than the whole arc's.

    The ridge decides, not the endpoint geometry. For every pair of chords
    within `ang_tol` in direction, each of the four far-endpoint pairings is
    tracked with track_ridge() over the joined span far_a -> far_b, and a
    pairing is accepted when

      * all four endpoints lie on the tracked ridge (within `on_arc_tol` px of
        it). This is what rejects a pairing that folds a chord back over the
        chain: the two "far" ends then sit in the middle of the chain and the
        two "near" ends hang off the tracked span (measured on a 10 % arc cut
        into four chords: the folded span measured 54 px, the real one 236);
      * the tracked ridge is continuous (stations above 1.5 sigma >= cont_min),
      * the joined median is not below 0.7x the fainter chord, and
      * every break in the tracked stations wider than `gap_tol` is lit across
        (median residual along the ridge there >= 1.5 sigma).

    The longest accepted span wins; the merged candidate is re-measured along
    it, so length / median / continuity describe the whole arc. Returns the
    input unchanged when nothing chains.
    """
    if len(kept) < 2:
        return kept
    try:
        from arcmeasure import _bilinear, measure_arc, track_ridge
    except ImportError:
        return kept
    live = [dict(c) for c in sorted(kept, key=lambda d: -d["length"])]
    used = [False] * len(live)

    def dirn(c):
        dx, dy = c["x2"] - c["x1"], c["y2"] - c["y1"]
        n = np.hypot(dx, dy) or 1.0
        return dx / n, dy / n

    def measure(x1, y1, x2, y2):
        """Profile ALONG THE ARC (not the straight chord: a 5 % arc over 240 px
        leaves its chord by 12 px, and a straight read sees nothing but noise).
        Returns med, p10, peak, cv, cont, arc_len, sag_pct, sag_px, us, vs, or None."""
        trk = track_ridge(nr, x1, y1, x2, y2, max_sag=0.25)
        if trk is None:
            return None
        us, vs, pk, coef = trk
        if us.size < 10:
            return None
        a = measure_arc(nr, x1, y1, x2, y2, sag_allow=0.25)
        if a is None:
            return None
        med = float(np.median(pk))
        return (med, float(np.percentile(pk, 10)), float(pk.max()),
                float(np.std(pk) / med) if med > 0 else 99.0,
                float(np.mean(pk > 1.5)), a["length"], a["sag_pct"], a["sag_px"], us, vs)

    def on_arc(us, vs, far_a, far_b, pts) -> bool:
        """Every point in `pts` within on_arc_tol px of the tracked ridge."""
        dvec = np.array([far_b[0] - far_a[0], far_b[1] - far_a[1]], float)
        Ls = float(np.hypot(*dvec)) or 1.0
        ux_, uy_ = dvec / Ls
        vx_, vy_ = -uy_, ux_
        rxs = far_a[0] + ux_ * us + vx_ * vs
        rys = far_a[1] + uy_ * us + vy_ * vs
        for px, py in pts:
            # project onto the chord for a cheap first cut, then exact distance
            u = (px - far_a[0]) * ux_ + (py - far_a[1]) * uy_
            if u < -on_arc_tol or u > Ls + on_arc_tol:
                return False
            d = np.hypot(rxs - px, rys - py).min()
            if d > on_arc_tol:
                return False
        return True

    def lit_across(us, vs, far_a, far_b):
        """True when the ridge is lit over every stretch longer than `gap_tol`:
        no run of 1 px stations whose CREST value (the residual read on the
        ridge at the tracked offset) is below 1.5 sigma may be longer than that.

        The crest is read on a uniform 1 px grid along the parabola fitted to
        the tracked stations, NOT at the stations themselves: track_ridge keeps
        only stations whose 13-sample peak exceeds 1.5 sigma, so inside an empty
        gap the surviving stations are exactly the ones selected for being
        bright, and reading them reports a lit gap (measured: two collinear
        trails 40 px apart - longest dark run at the surviving stations 5 px,
        on the uniform grid 40 px). The ridge peak `pk` is useless here for the
        same reason: it is a max over 13 samples and pure noise reads ~3.6."""
        if us.size < 4:
            return False
        dvec = np.array([far_b[0] - far_a[0], far_b[1] - far_a[1]], float)
        Ls = float(np.hypot(*dvec)) or 1.0
        ux_, uy_ = dvec / Ls
        vx_, vy_ = -uy_, ux_
        A = np.vstack([us ** 2, us, np.ones_like(us)]).T
        a_, b_, c_ = np.linalg.lstsq(A, vs, rcond=None)[0]
        uu = np.arange(0.0, Ls + 1.0, 1.0)
        vv = a_ * uu ** 2 + b_ * uu + c_
        crest = _bilinear(nr, far_a[0] + ux_ * uu + vx_ * vv,
                          far_a[1] + uy_ * uu + vy_ * vv)
        dark = crest < 1.5
        if not dark.any():
            return True
        best = cur = 0
        for d_ in dark:
            cur = cur + 1 if d_ else 0
            best = max(best, cur)
        return best <= gap_tol

    out: list[dict] = []
    for i, a in enumerate(live):
        if used[i]:
            continue
        used[i] = True
        cur = a
        changed = True
        while changed:
            changed = False
            aux, auy = dirn(cur)
            # Absorb chords lying wholly INSIDE the chain: Hough returns the same
            # stretch of arc twice at slightly different angles, and once the
            # chain has grown past such a chord none of the four far-endpoint
            # pairings can reach it (each cuts the chain short at one end, so
            # the other near end falls off the tracked span). The chain's own
            # tracked ridge is measured once and both ends of the chord must
            # sit on it.
            m_cur = measure(cur["x1"], cur["y1"], cur["x2"], cur["y2"])
            if m_cur is not None:
                _, _, _, _, _, _, _, _, us_c, vs_c = m_cur
                for j, b in enumerate(live):
                    if used[j]:
                        continue
                    bux, buy = dirn(b)
                    if abs(aux * bux + auy * buy) < np.cos(np.deg2rad(ang_tol)):
                        continue
                    if min(cur["med"], b["med"]) > 0 and b["med"] < cur["med"] * 0.7:
                        continue
                    if on_arc(us_c, vs_c, (cur["x1"], cur["y1"]), (cur["x2"], cur["y2"]),
                              ((b["x1"], b["y1"]), (b["x2"], b["y2"]))):
                        used[j] = True
                        changed = True
            best = None
            for j, b in enumerate(live):
                if used[j]:
                    continue
                bux, buy = dirn(b)
                cosang = abs(aux * bux + auy * buy)
                if cosang < np.cos(np.deg2rad(ang_tol)):
                    continue
                a_ends = ((cur["x1"], cur["y1"]), (cur["x2"], cur["y2"]))
                b_ends = ((b["x1"], b["y1"]), (b["x2"], b["y2"]))
                for ia, far_a in enumerate(a_ends):
                    near_a = a_ends[1 - ia]
                    for ib, far_b in enumerate(b_ends):
                        near_b = b_ends[1 - ib]
                        m = measure(far_a[0], far_a[1], far_b[0], far_b[1])
                        if m is None:
                            continue
                        med, p10, mx, cv_, cont, ln, sag_pct, sag_px, us, vs = m
                        if cont < cont_min:
                            continue
                        if not on_arc(us, vs, far_a, far_b, (near_a, near_b)):
                            continue
                        # The joined span may not be shorter than the chain. A
                        # chord lying wholly inside the chain (Hough returns the
                        # same stretch of arc twice at a slightly different
                        # angle) gives ln ~ cur["length"] and is absorbed; a
                        # pairing that folds a chord back over the chain gives a
                        # span shorter than the chain and is dropped.
                        if ln < cur["length"] * 0.95:
                            continue
                        if med < min(cur["med"], b["med"]) * 0.7:
                            continue
                        if not lit_across(us, vs, far_a, far_b):
                            continue
                        if best is None or ln > best[0]:
                            best = (ln, j, far_a, far_b, m)
            if best is None:
                break
            _, j, far_a, far_b, m = best
            used[j] = True
            cur = dict(cur)
            med, p10, mx, cv_, cont, ln, sag_pct, sag_px, us, vs = m
            cur.update(x1=int(round(far_a[0])), y1=int(round(far_a[1])),
                       x2=int(round(far_b[0])), y2=int(round(far_b[1])),
                       length=ln, med=med, p10=p10, peak=mx, cv=cv_, cont=cont,
                       snr_int=float(med * np.sqrt(ln)), sag_pct=sag_pct, sag_px=sag_px,
                       arc_len=ln, chained=int(cur.get("chained", 1)) + 1)
            changed = True
        out.append(cur)
    return out


def _refit_ridge(nr: np.ndarray, x1: float, y1: float, x2: float, y2: float,
                 band: float = 2.0) -> tuple[float, float, float, float]:
    """Re-centre a Hough segment on the ridge crest, within +-band px. Never extends it.

    HoughLinesP returns integer endpoints; a segment running 1-2 px beside the crest
    reads mostly noise and the profile gates then reject a real trail. Each station
    snaps to the brightest sample across +-band, a straight line is fitted through
    those offsets, and only the perpendicular position moves.

    Returns the input unchanged when too few stations clear 1.5 sigma.
    """
    h, w = nr.shape
    dx, dy = x2 - x1, y2 - y1
    L = float(np.hypot(dx, dy))
    if L < 8.0:
        return x1, y1, x2, y2
    ux, uy = dx / L, dy / L
    vx, vy = -uy, ux
    n = max(int(round(L)), 12)
    us = np.linspace(0.0, L, n, dtype=np.float32)
    offs = np.arange(-band, band + 0.01, 0.5, dtype=np.float32)
    cx = x1 + ux * us[:, None]
    cy = y1 + uy * us[:, None]
    xs = np.clip(cx + offs[None, :] * vx, 0.0, w - 1.001).astype(np.float32)
    ys = np.clip(cy + offs[None, :] * vy, 0.0, h - 1.001).astype(np.float32)
    x0 = xs.astype(np.int32)
    y0 = ys.astype(np.int32)
    fx, fy = xs - x0, ys - y0
    prof = (nr[y0, x0] * (1 - fx) * (1 - fy) + nr[y0, x0 + 1] * fx * (1 - fy)
            + nr[y0 + 1, x0] * (1 - fx) * fy + nr[y0 + 1, x0 + 1] * fx * fy)
    idx = np.argmax(prof, axis=1)
    pk = prof[np.arange(n), idx]
    good = pk > 1.5
    if int(good.sum()) < max(8, int(0.4 * n)):
        return x1, y1, x2, y2
    # Stations far below the median peak are the Hough overshoot past the real
    # end of the trail (maxLineGap lets a line run a few px into noise). Their
    # argmax offsets are random and, weighted by their noise peak, tilt the
    # straight fit enough to push the trail itself 1-2 px off: measured on a
    # 240 px 7-sigma line with max_gap 10, p10 fell from 7.0 to -0.36. Only
    # stations at least half as bright as the median take part in the fit.
    good &= pk >= 0.5 * float(np.median(pk[good]))
    if int(good.sum()) < max(8, int(0.4 * n)):
        return x1, y1, x2, y2
    uu, vv, ww = us[good], offs[idx[good]], pk[good]
    a = b = 0.0
    for _ in range(2):
        wgt = np.clip(ww, 0.1, 10.0)
        sw = float(wgt.sum())
        mu = float((wgt * uu).sum() / sw)
        mv = float((wgt * vv).sum() / sw)
        du = uu - mu
        den = float((wgt * du * du).sum())
        if den < 1e-6:
            return x1, y1, x2, y2
        a = float((wgt * du * (vv - mv)).sum() / den)
        b = mv - a * mu
        keep = np.abs(vv - (a * uu + b)) <= 1.25
        if int(keep.sum()) < max(6, int(0.3 * n)):
            break
        uu, vv, ww = uu[keep], vv[keep], ww[keep]
    v0 = float(np.clip(b, -band, band))
    v1 = float(np.clip(a * L + b, -band, band))
    return (float(np.clip(x1 + v0 * vx, 0.0, w - 1.0)),
            float(np.clip(y1 + v0 * vy, 0.0, h - 1.0)),
            float(np.clip(x2 + v1 * vx, 0.0, w - 1.0)),
            float(np.clip(y2 + v1 * vy, 0.0, h - 1.0)))


def _flank_max(nr: np.ndarray, x1, y1, x2, y2, inner: float = 5.0, outer: float = 10.0,
               n: int = 32) -> float:
    """Higher of the two side-flank medians, in sigma. 0.0 if both sides are at sky.

    A trail sits on sky (both flanks ~0). A diffuse patch the background model did not
    follow - 1-2 sigma in the bottom-right corner of steeply vignetted lights - is high
    on BOTH sides, and a step edge on one. The caller subtracts this from the trail's
    own median, so a trail lying on real nebulosity loses exactly that background.
    """
    h, w = nr.shape
    dx, dy = x2 - x1, y2 - y1
    L = float(np.hypot(dx, dy))
    if L < 4.0:
        return 0.0
    ux, uy = dx / L, dy / L
    vx, vy = -uy, ux
    ts = np.linspace(0.1, 0.9, n, dtype=np.float32)
    offs = np.arange(inner, outer + 0.1, 1.0, dtype=np.float32)
    cx = x1 + dx * ts[:, None]
    cy = y1 + dy * ts[:, None]
    out = []
    for sgn in (-1.0, 1.0):
        xs = np.rint(cx + sgn * offs[None, :] * vx).astype(np.int32)
        ys = np.rint(cy + sgn * offs[None, :] * vy).astype(np.int32)
        ok = (xs >= 0) & (xs < w) & (ys >= 0) & (ys < h)
        if np.any(ok):
            out.append(float(np.median(nr[ys[ok], xs[ok]])))
    return max(out) if out else 0.0


def detect_lines(nr: np.ndarray, min_len: int, p: Params,
                 b: np.ndarray | None = None) -> list[dict]:
    """Hough on the thresholded residual, then continuity / SNR gating.

    `b` is the binned frame BEFORE background subtraction and blurring. It is only
    read by the width gate's fireball exemption (see _ridge_raw_peak); without it
    that exemption is off and every candidate wider than width_max is rejected.

    Four decisions below were measured, not assumed (nine meteor layers, 600 lights):

    * Seeding sees a border-masked copy, every gate reads `nr` itself. A trail that
      leaves through an edge is seeded by the part inside and measured whole.
    * Hough runs twice, the second pass on the point-mirrored mask. One pass returned
      the same trail whole at one band width and in 2-3 pieces at another, and the
      pieces each failed the SNR gate.
    * Each segment is re-centred on the ridge before measuring (_refit_ridge).
    * Flank gate (_flank_max): reject a candidate whose median is not clearly above
      its brighter flank. This removes the diffuse corner patch; without it the
      narrow border band costs 2-3 false trails on the 600 lights.
    """
    m = (_masked(nr, p) > p.sigma).astype(np.uint8) * 255
    thr = max(int(min_len * 0.5), 10)
    found = []
    ls = cv2.HoughLinesP(m, 1, np.pi / 720, threshold=thr,
                         minLineLength=min_len, maxLineGap=p.max_gap)
    if ls is not None:
        found.append(np.asarray(ls).reshape(-1, 4))
    # Second pass on the mirrored mask. cv2.flip(-1) maps (x, y) to (w-1-x, h-1-y).
    h, w = m.shape
    ls = cv2.HoughLinesP(cv2.flip(m, -1), 1, np.pi / 720, threshold=thr,
                         minLineLength=min_len, maxLineGap=p.max_gap)
    if ls is not None:
        a = np.asarray(ls).reshape(-1, 4).copy()
        a[:, [0, 2]] = (w - 1) - a[:, [0, 2]]
        a[:, [1, 3]] = (h - 1) - a[:, [1, 3]]
        found.append(a)
    if not found:
        return []
    cand = []
    raw_res: tuple[np.ndarray, float] | None = None
    for x1, y1, x2, y2 in np.vstack(found):
        fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
        ln = float(np.hypot(fx2 - fx1, fy2 - fy1))
        if ln < min_len:
            continue
        med, p10, mx, mean, cv_, cont = _profile(nr, fx1, fy1, fx2, fy2)
        # Re-centre only segments that already carry some signal, and keep the
        # result only when it did not lower the median (a bright star beside the
        # trail would otherwise pull the segment onto itself).
        if med >= p.med_min * 0.45 and cont >= 0.35:
            rx1, ry1, rx2, ry2 = _refit_ridge(nr, fx1, fy1, fx2, fy2)
            ln_r = float(np.hypot(rx2 - rx1, ry2 - ry1))
            if ln_r >= min_len:
                pr = _profile(nr, rx1, ry1, rx2, ry2)
                if pr[0] >= med:
                    fx1, fy1, fx2, fy2, ln = rx1, ry1, rx2, ry2, ln_r
                    med, p10, mx, mean, cv_, cont = pr
        if med < p.med_min or p10 < p.p10_min or cont < p.cont_min:
            continue
        snr_int = med * np.sqrt(ln)
        if snr_int < p.snr_min:
            continue
        flank = _flank_max(nr, fx1, fy1, fx2, fy2)
        if med - max(0.0, flank) < p.med_min:
            continue
        wd = _ridge_width(nr, fx1, fy1, fx2, fy2) if p.width_max else 0.0
        raw_pk = 0.0
        bright_wide = False
        if p.width_max and wd > p.width_max:
            # Fireball exemption: a wide candidate whose core is still a point-like
            # saturated peak on the unblurred frame. Measured: a 40 px wide fireball
            # core reads ~60x the binned noise there, a 40 px dim roof band ~3x.
            if b is not None and p.width_peak_min > 0.0:
                if raw_res is None:
                    raw_res = _raw_residual(b, p)
                raw_pk = _ridge_raw_peak(b, fx1, fy1, fx2, fy2, p, raw_res=raw_res)
                bright_wide = (raw_pk >= p.width_peak_min
                               and med - max(0.0, flank) >= p.med_min)
            if not bright_wide:
                continue
        cand.append(dict(length=ln, x1=int(round(fx1)), y1=int(round(fy1)),
                         x2=int(round(fx2)), y2=int(round(fy2)),
                         med=med, p10=p10, peak=mx, cv=cv_, cont=cont,
                         snr_int=float(snr_int), width=float(wd), flank=float(flank),
                         raw_peak=float(raw_pk)))
    cand.sort(key=lambda c: -c["length"])
    kept: list[dict] = []
    for c in cand:
        dup = False
        for k in kept:
            d1 = (np.hypot(c["x1"] - k["x1"], c["y1"] - k["y1"]) +
                  np.hypot(c["x2"] - k["x2"], c["y2"] - k["y2"]))
            d2 = (np.hypot(c["x1"] - k["x2"], c["y1"] - k["y2"]) +
                  np.hypot(c["x2"] - k["x1"], c["y2"] - k["y1"]))
            if min(d1, d2) < p.dedup:
                dup = True
                break
        if not dup:
            kept.append(c)
    kept = _merge_collinear(kept, gap_tol=0.5 * min_len)
    # Stitch the chords of a curved trail. The direction tolerance follows the
    # curvature the user allows: at sag_max 3 % consecutive chords differ by
    # ~7 deg, at 10 % ~20 deg; 1.5x that, floored at the collinear tolerance.
    if p.sag_max is not None and len(kept) > 1:
        ang_tol = float(np.clip(np.rad2deg(8.0 * p.sag_max) * 1.5, 6.0, 25.0))
        kept = _chain_arcs(kept, nr, gap_tol=0.5 * min_len, ang_tol=ang_tol,
                           cont_min=max(0.80, p.cont_min - 0.10))

    if p.sag_max is not None and kept:
        try:
            from arcmeasure import measure_arc
            for c in kept:
                a = measure_arc(nr, c["x1"], c["y1"], c["x2"], c["y2"],
                                sag_allow=p.sag_max)
                if a is None:
                    c["sag_pct"] = None
                    continue
                c["sag_pct"] = a["sag_pct"]
                c["arc_len"] = a["length"]
            # A chained candidate gets 5 % relative slack: its endpoints are the
            # outermost Hough chord ends, which overshoot the real trail by a
            # few px, and the parabola fitted to a circle is a hair too curved.
            # Measured on a synthetic arc drawn at exactly sag_max: stitched
            # whole it read 10.19 % and was thrown away by a strict <=.
            kept = [c for c in kept if c.get("sag_pct") is not None
                    and c["sag_pct"] <= p.sag_max * (1.05 if c.get("chained", 1) > 1 else 1.0)]
        except ImportError:
            pass
    return kept


def prepare_frame(path: str, p: Params) -> dict:
    """Load one file and reduce it to the noise-normalised residual the gates read.

    Split out of scan_frame() so a sequence scan can keep the residual of a frame
    that has candidates and hand it to filter_sequence() as a neighbour, instead
    of reading the file a second time.
    """
    b, hdr, kind = load_any(path, p.binning)
    nr, sig = residual(b, p)
    return dict(path=path, header=hdr, kind=kind, sigma=sig, shape=b.shape, nr=nr, b=b)


def prepare_fitseq_frame(path: str, index: int, p: Params) -> dict:
    """prepare_frame() for one frame of a FITSEQ container.

    The container holds every frame; `index` is the 0-based frame (HDU) number.
    """
    a, hdr, kind = read_fitseq_frame(path, index, p.binning)
    nr, sig = residual(a, p)
    return dict(path=path, header=hdr, kind=kind, sigma=sig, shape=a.shape, nr=nr, b=a,
                frame=index)


def prepare_array(arr, p: Params) -> dict:
    """prepare_frame() for pixel data handed over by Siril (SER / other)."""
    a = np.asarray(arr, dtype=np.float32)
    a = _avg_planes(a)
    b = bin_array(a, p.binning)
    nr, sig = residual(b, p)
    return dict(path=None, header={}, kind="ipc", sigma=sig, shape=b.shape, nr=nr, b=b)


def scan_frame(path: str, min_len_px: int = 192, p: Params | None = None,
               prep: dict | None = None) -> dict:
    """Run the linear detector on one file. Lengths in the output are original pixels.

    `prep` is what prepare_frame() returned for the same file and parameters, to
    skip reading it again.
    """
    p = p or Params()
    if prep is None:
        prep = prepare_frame(path, p)
    return _scan_prepared(path, min_len_px, p, prep, prep["header"], prep["kind"])


def _scan_prepared(path, min_len_px, p, prep, hdr, kind):
    nr, sig = prep["nr"], prep["sigma"]
    min_len = max(int(round(min_len_px / p.binning)), 8)
    cands = detect_lines(nr, min_len, p, b=prep.get("b"))
    for c in cands:
        c["length_px"] = c["length"] * p.binning
        for k in ("x1", "y1", "x2", "y2"):
            c[k] *= p.binning
    warn = None
    if kind == "image" and hdr.get("_BIT8") == "1":
        warn = "8-bit bitmap: quantisation and JPEG artefacts break the noise model"
    return dict(path=path, header=hdr, kind=kind, warn=warn, sigma=sig,
                shape=prep["shape"], candidates=cands)


def scan_fitseq_frame(path: str, index: int, min_len_px: int = 192,
                      p: Params | None = None, prep: dict | None = None) -> dict:
    """Run the linear detector on one frame of a FITSEQ container.

    `path` is the container, `index` the 0-based frame (not the file number).
    `prep` is what prepare_fitseq_frame() returned for the same frame.
    """
    p = p or Params()
    if prep is None:
        prep = prepare_fitseq_frame(path, index, p)
    hdr = prep["header"]
    r = _scan_prepared(None, min_len_px, p, prep, hdr, prep["kind"])
    r["frame"] = index
    # FITS 8-bit image: no dynamic range left for the robust noise model. Not
    # the JPEG case of the bitmap warning above, so its own wording.
    if str(hdr.get("BITPIX", "")).strip() == "8":
        r["warn"] = "8-bit FITS: quantisation breaks the noise model"
    return r


# ------------------------------------------------------------------- sequence filter
# A single frame cannot tell a meteor from a roof edge, a laser beam, a satellite
# or an aeroplane: all of them are a straight, narrow, continuous ridge. What
# separates them is time. A meteor lasts well under one exposure, so it is seen in
# one frame and neither in the same place nor further along its ray in the next.
# Everything else repeats.

@dataclass
class SeqParams:
    """Thresholds of filter_sequence(). Sigmas are in units of each frame's own robust
    noise; lengths are binned pixels."""
    static_frac: float = 0.5   # same spot on an adjacent frame reads >= this x own median
    static_min: float = 1.5    # ... and at least this many sigma
    ray_min: float = 1.5       # continuation on an adjacent frame: median at least
    ray_frac: float = 0.4      # ... this x own median, and
    ray_cont: float = 0.6      # ... this fraction of its samples above 1.5 sigma
    perp: float = 5.0          # +- px across the ray, for a slightly different angle
    win_min: float = 40.0      # shortest continuation window (160 original px)
    shift: float = 0.0         # +- px the landscape may move between adjacent frames
                              # (equatorial mount: the ground drifts at the sidereal
                              # rate while the stars stay put). Pass 1 searches a
                              # square of this half-size for the best 2-D offset and
                              # reads the neighbour there; 0 = same pixel only.


def _static_shift(nr: np.ndarray, x1, y1, x2, y2, path, need: float, shift: float
                  ) -> tuple[float, float, float]:
    """Pass 1 with a translation search: median along the candidate on a neighbour
    frame, maximised over all 2-D offsets with |dx|, |dy| <= shift.

    Returns (best_median, dx, dy). With shift = 0 this is the plain same-pixel test.
    The offset is a pure translation of the whole segment, so a fixed line that the
    mount carried sideways is still found, while a meteor - present in one frame
    only - gains nothing from being slid around on empty sky.

    The score is a plateau, not a peak: the cross-track tolerance (perp = 2 plus
    the line's own width) makes every offset within ~3 px of the true one read
    the same. argmax would land anywhere on the plateau, so after the coarse grid
    the offsets within 0.1 sigma of the maximum are collected and their CENTRE is
    returned - that is the geometric offset the mask on the other neighbour needs.
    """
    L = float(np.hypot(x2 - x1, y2 - y1))
    step = 3.0 if shift > 6.0 else 1.0
    n = int(round(shift / step))
    grid = {}

    def score(dx, dy):
        return _ray_median(nr, x1 + dx, y1 + dy, x2 + dx, y2 + dy, 0.1 * L, 0.9 * L,
                           perp=2.0, path=path)[0]

    for kx in range(-n, n + 1):
        for ky in range(-n, n + 1):
            grid[(kx * step, ky * step)] = score(kx * step, ky * step)
    top = max(grid.values())
    if top < need:
        (dx, dy), _ = max(grid.items(), key=lambda kv: kv[1])
        return top, dx, dy
    # plateau centre: every offset scoring within 0.1 sigma of the top
    plateau = [(dx, dy) for (dx, dy), m in grid.items() if m >= top - 0.1]
    # refine: the coarse grid may have skipped the true peak if step > 1; walk
    # +-step/2 around each plateau point at 1 px resolution
    if step > 1.0:
        cand_pts = set()
        for dx, dy in plateau:
            for ddx in range(-int(step), int(step) + 1):
                for ddy in range(-int(step), int(step) + 1):
                    px, py = dx + ddx, dy + ddy
                    if abs(px) <= shift and abs(py) <= shift:
                        cand_pts.add((float(px), float(py)))
        for pt in cand_pts:
            if pt not in grid:
                grid[pt] = score(*pt)
        top = max(grid.values())
        plateau = [(dx, dy) for (dx, dy), m in grid.items() if m >= top - 0.1]
    cx = float(np.mean([dx for dx, _ in plateau]))
    cy = float(np.mean([dy for _, dy in plateau]))
    return top, cx, cy


def _fit_path(nr: np.ndarray, x1, y1, x2, y2, max_sag: float = 0.20) -> tuple | None:
    """Fit the ridge path from P1 to P2 in the chord frame for curved continuation.

    Delegates ridge tracking to arcmeasure.track_ridge() so the curvature gate and
    the sequence filter share one tracker. Returns either:
      - ("poly", a, b, c) when the trail is straight or barely bent (sag < 2 px),
        avoiding an ill-conditioned infinite radius, or
      - ("circle", uc, vc, R, th0, direction, arc_len) when visibly curved: a
        sigma-clipped geometric Gauss-Newton circle fit (eliminating Kasa's
        small-arc bias). Under wide-angle and fisheye projections a great-circle
        sky track is a circular arc of near-constant curvature, whereas a
        parabola flattens out and drifts off the true arc beyond ~5 % sagitta.
    """
    L = float(np.hypot(x2 - x1, y2 - y1))
    if L < 8.0:
        return None
    try:
        from arcmeasure import track_ridge
    except ImportError:
        return None
    trk = track_ridge(nr, x1, y1, x2, y2, max_sag=max_sag)
    if trk is None:
        return None
    us, vs, pk, coef = trk
    a, bq, cq = float(coef[0]), float(coef[1]), float(coef[2])
    sag = abs(a) * (L / 2.0) ** 2
    if sag < 2.0 or us.size < 16:
        return ("poly", a, bq, cq)

    # Initialise the circle through three points on the noise-filtered quadratic
    # (u = 0, L/2, L) in mean-centred coordinates, then refine with geometric
    # Gauss-Newton minimising radial distance.
    um, vm = float(us.mean()), float(vs.mean())
    uu, vv, ww = us - um, vs - vm, np.clip(pk, 0.1, 10.0)
    u3 = np.array([0.0, 0.5 * L, L]) - um
    v3 = a * (u3 + um) ** 2 + bq * (u3 + um) + cq - vm
    A3 = np.vstack([2.0 * u3, 2.0 * v3, np.ones(3)]).T
    try:
        uc0, vc0, d0 = np.linalg.solve(A3, u3 * u3 + v3 * v3)
    except np.linalg.LinAlgError:
        return ("poly", a, bq, cq)
    R2 = uc0 * uc0 + vc0 * vc0 + d0
    if R2 <= 0.0:
        return ("poly", a, bq, cq)
    R = float(np.sqrt(R2))

    for it in range(6):
        dx = uu - uc0
        dy = vv - vc0
        dist = np.hypot(dx, dy)
        resid = dist - R
        if it == 2:
            keep = np.abs(resid) < 1.5
            if keep.sum() >= 12 and not keep.all():
                uu, vv, ww = uu[keep], vv[keep], ww[keep]
                dx, dy = uu - uc0, vv - vc0
                dist = np.hypot(dx, dy)
                resid = dist - R
        dist_safe = np.maximum(dist, 1e-6)
        J = np.vstack([-dx / dist_safe, -dy / dist_safe, -np.ones_like(dist)]).T
        sw = np.sqrt(ww)
        step, *_ = np.linalg.lstsq(J * sw[:, None], -resid * sw, rcond=None)
        uc0 += float(step[0])
        vc0 += float(step[1])
        R += float(step[2])
        if R <= 0.0:
            return ("poly", a, bq, cq)
        if np.hypot(step[0], step[1]) < 1e-3 and abs(step[2]) < 1e-3:
            break

    if R < 0.55 * L or R > 200.0 * L:
        return ("poly", a, bq, cq)
    uc, vc = float(uc0 + um), float(vc0 + vm)
    v0 = cq
    v1 = a * L * L + bq * L + cq
    th0 = float(np.arctan2(v0 - vc, 0.0 - uc))
    th1 = float(np.arctan2(v1 - vc, L - uc))
    dth = (th1 - th0 + np.pi) % (2.0 * np.pi) - np.pi
    # Verify the minor-arc midpoint agrees with the tracked ridge
    th_mid = th0 + 0.5 * dth
    bv_mid = vc + R * np.sin(th_mid)
    v_mid_poly = a * (0.5 * L) ** 2 + bq * (0.5 * L) + cq
    if abs(bv_mid - v_mid_poly) > max(4.0, 0.25 * sag):
        return ("poly", a, bq, cq)
    arc_len = abs(dth) * R
    direction = 1.0 if dth >= 0.0 else -1.0
    return ("circle", uc, vc, R, th0, direction, arc_len)


def _eval_path(x1, y1, x2, y2, ts: np.ndarray, path: tuple | None
               ) -> tuple[np.ndarray, np.ndarray, np.ndarray | float, np.ndarray | float]:
    """Evaluate curve positions (bx, by) and unit normals (nx, ny) for chord-like
    parameter `ts` (0 at P1, L at P2; outside [0, L] extends by arc length)."""
    dx, dy = x2 - x1, y2 - y1
    L = float(np.hypot(dx, dy))
    ux, uy = dx / L, dy / L
    vx, vy = -uy, ux
    if path is not None and path[0] == "circle":
        _, uc, vc, R, th0, direction, arc_len = path
        s_arc = np.where(ts < 0.0, ts,
                         np.where(ts <= L, ts * (arc_len / L), arc_len + (ts - L)))
        th = th0 + direction * (s_arc / R)
        ct, st = np.cos(th), np.sin(th)
        bu = uc + R * ct
        bv = vc + R * st
        bx = x1 + ux * bu + vx * bv
        by = y1 + uy * bu + vy * bv
        nx = ux * ct + vx * st
        ny = uy * ct + vy * st
        return bx, by, nx, ny
    if path is not None and path[0] == "poly":
        _, a, bq, cq = path
    elif path is not None and len(path) == 3:
        a, bq, cq = path
    else:
        a, bq, cq = 0.0, 0.0, 0.0
    v = a * ts * ts + bq * ts + cq
    bx = x1 + ux * ts + vx * v
    by = y1 + uy * ts + vy * v
    return bx, by, vx, vy


def _ray_median(nr: np.ndarray, x1, y1, x2, y2, s0: float, s1: float,
                perp: float = 5.0, path: tuple | None = None) -> tuple[float, float]:
    """Median of `nr` along the trail curve for s in [s0, s1] (s = 0 at P1, s = L at
    P2), at the best of several offsets across the local normal. Returns (median,
    fraction of samples above 1.5 sigma), or (-99, 0) when under 80 % of the window
    is in the frame.

    `path` from _fit_path() extends the ray along the fitted circular arc or
    parabola rather than the straight chord, so wide-angle and fisheye trails are
    followed along their own curve. Without it the straight chord is used.
    """
    h, w = nr.shape
    L = float(np.hypot(x2 - x1, y2 - y1))
    if L < 1e-6:
        return -99.0, 0.0
    n = max(int(round(abs(s1 - s0))), 12)
    ts = np.linspace(s0, s1, n, dtype=np.float32)
    bx, by, nx, ny = _eval_path(x1, y1, x2, y2, ts, path)
    best = (-99.0, 0.0)
    for dp in np.arange(-perp, perp + 0.01, 1.0):
        px = np.rint(bx + dp * nx).astype(np.int32)
        py = np.rint(by + dp * ny).astype(np.int32)
        ok = (px >= 1) & (px < w - 1) & (py >= 1) & (py < h - 1)
        if ok.sum() < 0.8 * n:
            continue
        v = nr[py[ok], px[ok]]
        m = float(np.median(v))
        if m > best[0]:
            best = (m, float(np.mean(v > 1.5)))
    return best


def _mask_static_lines(nr: np.ndarray, segs: list[tuple[dict, tuple[float, float]]],
                       idx: int, b: float,
                       paths: dict[int, tuple | None] | None = None) -> np.ndarray:
    """Return a copy of `nr` (frame `idx`) with confirmed static segments zeroed out
    so Pass 2 (ray continuation) cannot mistake a fixed bright line for a moving
    object.

    `segs` are (candidate, drift) pairs: the candidate was found on frame i, and
    the ground moves by `drift` binned px per frame, so on frame `idx` the same
    line sits at (x + (idx - i) * drift). With drift = 0 this is the same pixel.
    """
    if not segs:
        return nr
    out = nr.copy()
    for c, (ddx, ddy) in segs:
        i = c.get("_frame")
        k = (idx - i) if i is not None else 0
        ox, oy = k * ddx * b, k * ddy * b      # original px, like c["x1"]
        x1, y1 = (c["x1"] + ox) / b, (c["y1"] + oy) / b
        x2, y2 = (c["x2"] + ox) / b, (c["y2"] + oy) / b
        w = float(c.get("width") or 2.5)
        thick = max(7, int(round(2.0 * w + 4.0)))
        path = paths.get(id(c)) if paths else None
        L = float(np.hypot(x2 - x1, y2 - y1))
        if path is not None and L >= 8.0:
            ts = np.linspace(0.0, L, max(16, int(round(L / 4.0))), dtype=np.float32)
            bx, by, _, _ = _eval_path(x1, y1, x2, y2, ts, path)
            pts = np.rint(np.stack([bx, by], axis=1)).astype(np.int32).reshape(-1, 1, 2)
            cv2.polylines(out, [pts], False, 0.0, thickness=thick)
        else:
            p1 = (int(round(x1)), int(round(y1)))
            p2 = (int(round(x2)), int(round(y2)))
            cv2.line(out, p1, p2, 0.0, thickness=thick)
    return out


def filter_sequence(cands: dict, get_nr, p: Params, sp: SeqParams | None = None) -> int:
    """Mark every candidate that repeats in an ADJACENT frame. In place.

    Only t-1 and t+1 are consulted: a sequence can hold two meteors at the same place
    in different nights, and those must survive. Filtering runs in TWO explicit passes
    across the whole sequence:

      Pass 1 ("static")
                The same segment (followed along its fitted curve) reads at least
                max(static_min, static_frac x own median) on a neighbour - a roof
                edge, horizon line, laser beam, sensor glow, hot column. With
                SeqParams.shift > 0 the neighbour is searched over a square of
                that half-size first: on an equatorial mount the ground drifts at
                the sidereal rate while the stars stay put, so the same roof edge
                sits a few px away on the next frame. The drift measured from one
                pair is applied when masking the line on the other neighbours.
                All static candidates are identified first and masked out before
                Pass 2 starts.
      Pass 2 ("ray")
                Beyond either end of a remaining candidate, a window at least win_min
                long reads at least max(ray_min, ray_frac x own median) with ray_cont
                of it above noise - a satellite, plane or bird. The window is placed
                along the candidate's own fitted ARC (geometric circular arc when
                visibly curved, parabola when nearly straight - see _fit_path), not
                along its straight chord, so a trail shot with a wide-angle or
                fisheye lens is followed along its curve. Confirmed static lines
                from Pass 1 are masked out on neighbour copies first, AND the same
                window must NOT already be lit in the candidate's own frame (second
                guard for un-segmented static background such as curved rooflines
                or horizons), so a meteor pointing at landscape is not misclassified.

    The sequence must not be star-registered when it contains landscape: that
    moves the ground frame to frame and no fixed threshold can follow it. Scan the
    raw frames (or a sequence aligned on the foreground) and let `shift` absorb
    the mount's drift instead.

    `cands` maps frame index -> scan_frame()'s candidates in original pixels.
    `get_nr(i)` returns the binned noise-normalised residual or None when unavailable
    (first / last frame, unreadable file); that neighbour is skipped.
    Returns the number of candidates marked.
    """
    sp = sp or SeqParams()
    b = float(p.binning)
    max_sag = max(0.20, 1.5 * float(p.sag_max)) if p.sag_max is not None else 0.20
    nr_cache: dict[int, np.ndarray | None] = {}

    def _nr(idx: int):
        if idx not in nr_cache:
            nr_cache[idx] = get_nr(idx)
        return nr_cache[idx]

    n_marked = 0

    # Pass 1: identify all static / landscape / fixed-line candidates first.
    static_by_frame: dict[int, list[dict]] = {}
    fitted_paths: dict[int, tuple | None] = {}
    for i, cl in cands.items():
        if not cl:
            continue
        neighbours = [j for j in (i - 1, i + 1) if _nr(j) is not None]
        if not neighbours:
            continue
        own_raw = _nr(i)
        for c in cl:
            x1, y1 = c["x1"] / b, c["y1"] / b
            x2, y2 = c["x2"] / b, c["y2"] / b
            L = float(np.hypot(x2 - x1, y2 - y1))
            if L < 8.0:
                continue
            path = _fit_path(own_raw, x1, y1, x2, y2, max_sag=max_sag) if own_raw is not None else None
            fitted_paths[id(c)] = path
            need = max(sp.static_min, sp.static_frac * c["med"])
            for j in neighbours:
                nr = _nr(j)
                if sp.shift > 0.0:
                    m, dx, dy = _static_shift(nr, x1, y1, x2, y2, path, need, sp.shift)
                else:
                    m = _ray_median(nr, x1, y1, x2, y2, 0.1 * L, 0.9 * L,
                                    perp=2.0, path=path)[0]
                    dx = dy = 0.0
                if m >= need:
                    c["seq"] = "static"
                    c["seq_at"] = m
                    c["_frame"] = i
                    # Per-frame drift of the ground, binned px per frame index,
                    # measured from this one neighbour: the line sits at (x + dx,
                    # y + dy) on frame j, so from frame i to frame j it moved by
                    # (dx, dy) and by (dx, dy) / (j - i) per frame. Only the
                    # component ACROSS the line is observable - sliding a segment
                    # along itself lands on the same line - so the along-track
                    # component is dropped and the cross-track one kept: that is
                    # the part that matters when masking the line on the other
                    # neighbour.
                    if j != i and (dx != 0.0 or dy != 0.0):
                        ux, uy = (x2 - x1) / L, (y2 - y1) / L
                        cx, cy = -uy, ux
                        comp = dx * cx + dy * cy
                        sx, sy = comp * cx, comp * cy
                        c.setdefault("drift", (sx / (j - i), sy / (j - i)))
                    static_by_frame.setdefault(i, []).append(c)
                    n_marked += 1
                    break

    # Build static-masked views on demand (frames with no nearby static lines are
    # never copied, keeping zero overhead on clean deep-sky sequences).
    masked_cache: dict[int, np.ndarray | None] = {}

    def _nr_ray(idx: int):
        if idx not in masked_cache:
            nr = _nr(idx)
            if nr is None:
                masked_cache[idx] = None
            else:
                segs = []
                for k in (idx - 1, idx, idx + 1):
                    for c in static_by_frame.get(k, ()):
                        segs.append((c, c.get("drift", (0.0, 0.0))))
                masked_cache[idx] = _mask_static_lines(nr, segs, idx, b, paths=fitted_paths)
        return masked_cache[idx]

    # Pass 2: ray-continuation test for satellites, planes and birds.
    for i, cl in cands.items():
        if not cl:
            continue
        rem = [c for c in cl if not c.get("seq")]
        if not rem:
            continue
        neighbours = [nr for j in (i - 1, i + 1) if (nr := _nr_ray(j)) is not None]
        if not neighbours:
            continue
        own = _nr_ray(i)
        has_local_static = any(static_by_frame.get(k) for k in (i - 1, i, i + 1))
        for c in rem:
            x1, y1 = c["x1"] / b, c["y1"] / b
            x2, y2 = c["x2"] / b, c["y2"] / b
            L = float(np.hypot(x2 - x1, y2 - y1))
            if L < 8.0:
                continue
            # Follow the trail's own curve, not its chord: with a wide-angle or
            # fisheye lens a trail is a circular arc, and extending the straight
            # chord searches sky the trail never crosses (missing a satellite that
            # keeps bending). Reuse the Pass 1 fit unless static masking changed
            # this frame or own frame was missing.
            if has_local_static or id(c) not in fitted_paths or fitted_paths[id(c)] is None:
                src = own if own is not None else neighbours[0]
                path = _fit_path(src, x1, y1, x2, y2, max_sag=max_sag)
            else:
                path = fitted_paths[id(c)]
            win = max(0.5 * L, sp.win_min)
            need = max(sp.ray_min, sp.ray_frac * c["med"])
            # Windows of `win` length step outward symmetrically from each end:
            # [L, L+win], [L+win, L+2*win] past P2, and [-win, 0], [-2*win, -win]
            # before P1. Two windows per side is enough: a satellite faster than
            # that is out of reach, and a longer reach raises false star-chain hits.
            for nr in neighbours:
                hit = None
                for windows in (((L, L + win), (L + win, L + 2.0 * win)),
                                ((-win, 0.0), (-2.0 * win, -win))):
                    for lo, hi in windows:
                        m, cont = _ray_median(nr, x1, y1, x2, y2, lo, hi, perp=sp.perp, path=path)
                        if m < -90.0:            # window has left the frame
                            break
                        if m >= need and cont >= sp.ray_cont:
                            # A continuation is new in that frame. If the same window
                            # is already lit in the candidate's own frame, it is a
                            # fixed feature the ray happens to cross, not something
                            # that moved on.
                            if own is not None:
                                m0, c0 = _ray_median(own, x1, y1, x2, y2, lo, hi, perp=sp.perp, path=path)
                                if m0 >= sp.ray_min and c0 >= sp.ray_cont:
                                    continue
                            hit = m
                            break
                    if hit is not None:
                        break
                if hit is not None:
                    c["seq"] = "ray"
                    c["seq_at"] = hit
                    n_marked += 1
                    break
    return n_marked


class ResidualCache:
    """Keeps the last few prepared frames so filter_sequence() does not read a
    neighbour that was just scanned. Thread-safe; loading happens under the lock so
    three workers never decode the same file twice."""

    def __init__(self, maxsize: int = 6, loader=None):
        self.maxsize = maxsize
        self.loader = loader or prepare_frame
        self._d: dict = {}
        self._lock = threading.Lock()

    def get_prep(self, key, p: Params):
        with self._lock:
            hit = self._d.get(key)
            if hit is not None and hit[0] is p:
                self._d[key] = self._d.pop(key)       # most recent last
                return hit[1]
        prep = self.loader(key, p)
        if prep is None:
            return None
        with self._lock:
            self._d[key] = (p, prep)
            while len(self._d) > self.maxsize:
                self._d.pop(next(iter(self._d)))
        return prep

    def get_nr(self, key, p: Params):
        prep = self.get_prep(key, p)
        return None if prep is None else prep["nr"]


# ------------------------------------------------------------------------ annotation

def _stretch(img: np.ndarray, lo_pct=15, hi_pct=99.9, gain=5.0) -> np.ndarray:
    lo, hi = np.percentile(img, [lo_pct, hi_pct])
    x = np.clip((img - lo) / max(hi - lo, 1e-6), 0, None)
    x = np.arcsinh(x * gain) / np.arcsinh(gain)
    return (np.clip(x, 0, 1) * 255).astype(np.uint8)


def annotate(path: str, cands: list[dict], outdir: str, index: int,
             half: int = 220, limit: int = 3) -> list[str]:
    a = load_any(path, 1)[0]
    os.makedirs(outdir, exist_ok=True)
    made = []
    for j, c in enumerate(cands[:limit]):
        cx = (c["x1"] + c["x2"]) // 2
        cy = (c["y1"] + c["y2"]) // 2
        y0, y1 = max(0, cy - half), min(a.shape[0], cy + half)
        x0, x1 = max(0, cx - half), min(a.shape[1], cx + half)
        g = cv2.cvtColor(_stretch(a[y0:y1, x0:x1]), cv2.COLOR_GRAY2BGR)
        p1 = (c["x1"] - x0, c["y1"] - y0)
        p2 = (c["x2"] - x0, c["y2"] - y0)
        cv2.line(g, p1, p2, (0, 0, 255), 1, cv2.LINE_AA)
        txt = f"{os.path.basename(path)}  len={c['length_px']:.0f}px  med={c['med']:.1f}s"
        cv2.putText(g, txt, (6, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
        fn = os.path.join(outdir, f"{index:04d}_{j}_cand.png")
        cv2.imwrite(fn, g)
        made.append(fn)
    return made


# ---------------------------------------------------------------------- transient mode

def _prep_small(x: np.ndarray, scale: float) -> np.ndarray:
    s = cv2.resize(x, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    s = cv2.GaussianBlur(s, (0, 0), 1.5)
    return ((s - np.median(s)) / max(np.std(s), 1e-6)).astype(np.float32)


def _ecc(ref_small: np.ndarray, img_small: np.ndarray) -> np.ndarray:
    warp = np.eye(2, 3, dtype=np.float32)
    try:
        _, warp = cv2.findTransformECC(
            ref_small, img_small, warp, cv2.MOTION_EUCLIDEAN,
            (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, 1e-5), None, 3)
    except cv2.error:
        pass
    return warp


def transient_scan(files: list[str], group: int = 20, binning: int = 4,
                   sigma: float = 5.0, min_area: int = 20, scale: float = 0.5,
                   progress=print) -> list[dict]:
    """Align each frame to a running group median (rotation + translation) and report
    every extended residual. Shape-agnostic: catches trails, aircraft, big flares."""
    out = []
    t0 = time.time()
    for g0 in range(0, len(files), group):
        chunk = files[g0:g0 + group]
        # load per group only: a full 600-frame cache would be ~2.4 GB at 16 MP
        frames = [load_binned(f, binning)[0] for f in chunk]
        stack = np.stack(frames)
        ref = np.median(stack, axis=0).astype(np.float32)
        H, W = ref.shape
        ref_s = _prep_small(ref, scale)
        warps = {}
        for _ in range(2):
            aligned = []
            for i, f in enumerate(chunk):
                warps[i] = _ecc(ref_s, _prep_small(frames[i], scale))
                aligned.append(cv2.warpAffine(frames[i], warps[i], (W, H),
                                              flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                              borderMode=cv2.BORDER_REFLECT))
            ref = np.median(np.stack(aligned), axis=0).astype(np.float32)
            ref_s = _prep_small(ref, scale)
        for i, f in enumerate(chunk):
            d = cv2.warpAffine(frames[i], warps[i], (W, H),
                               flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                               borderMode=cv2.BORDER_REFLECT) - ref
            sig = 1.4826 * np.median(np.abs(d - np.median(d)))
            z = d / max(sig, 1e-9)
            z[:14, :] = 0; z[-14:, :] = 0; z[:, :14] = 0; z[:, -14:] = 0
            m = (z > sigma).astype(np.uint8)
            if not m.any():
                continue
            m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
            n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
            for k in range(1, n):
                area = int(stats[k, cv2.CC_STAT_AREA])
                if area < min_area:
                    continue
                x0, y0 = stats[k, cv2.CC_STAT_LEFT], stats[k, cv2.CC_STAT_TOP]
                w, h = stats[k, cv2.CC_STAT_WIDTH], stats[k, cv2.CC_STAT_HEIGHT]
                sub = z[y0:y0 + h, x0:x0 + w] * (lab[y0:y0 + h, x0:x0 + w] == k)
                out.append(dict(frame=g0 + i + 1, file=os.path.basename(f),
                                x=int((x0 + w / 2) * binning), y=int((y0 + h / 2) * binning),
                                w=int(w * binning), h=int(h * binning), area=area,
                                peak=float(sub.max())))
        progress(f"  {min(g0 + group, len(files))}/{len(files)} frames, "
                 f"{len(out)} anomalies, {time.time() - t0:.0f}s")
    return out


# --------------------------------------------------------------------------- selftest

# Ordinary meteors only, no fireballs. These bounds bracket what a DSLR frame
# records; fireballs are excluded on purpose (their width is not PSF-like).
#
# References for the synthetic-meteor model below (full entries in README.md):
#   Koten et al. 2004, A&A 428, 683, doi 10.1051/0004-6361:20041485
#     light curves of shower meteors: I = 10^(-0.4 M), photometric mass range
#     1e-7 to 1e-4 kg for +4.7 to -2.1 mag meteors.
#   Ceplecha et al. 1998, Space Sci. Rev. 84, 327, doi 10.1023/A:1005069928850
#     initial trail radius r0 ~ rho_air^-0.25 v^0.6: width is set by height
#     (air density) and speed, not by magnitude.
#   Stokan et al. 2013, MNRAS 433, 962, doi 10.1093/mnras/stt779
#     faint meteors (~+3 mag): optical trail width varies as 1 / air density,
#     up to 100 m above 110 km; measured directly with a narrow-field camera.
#   Kaiser, Brown & Hawkes 2005, EMP 95, 579, doi 10.1007/s11038-005-9024-z
#     faint meteors (+9 limit): most trails unresolved, FWHM upper limits < 1 m
#     after instrumental correction; widest resolved 1.37 +- 0.71 m.
_ST_TIERS = (                  # (name, mag_lo, mag_hi) - one draw per tier per round
    ("bright", 1.5, 2.5),      # must all be found: 100 % efficiency on every frame tested
    ("middle", 2.5, 3.5),      # the cliff: reported, not gated. Efficiency here goes from ~90 %
                                # to ~10 % within one magnitude on 8-bit video
    ("faint",  3.5, 6.5),       # below what the frame shows: reported only
)
_ST_FLOOR_MAG = 3.0             # magnitude that reads _ST_FLOOR_AMP sigma/px at the ridge. Measured
                                # on a 1280x720 8-bit video frame with the standard preset: flat
                                # 300 px line, 8 sigma found / 6 missed; with the real meteor light
                                # profile (bright middle, tapered ends) the cliff sits at 8-12 sigma.
_ST_FLOOR_AMP = 8.0             # sigma/px at the ridge that the standard preset just detects on a
                                # flat line (measured: 300 px, 8 sigma found, 6 missed)
_ST_COL_R0 = 0.95               # trail radius (rms) at 100 km and 40 km/s, metres. Baggaley's
                                # formula as quoted in Kaiser et al. 2005: log10 r0 =
                                # 0.0194 h - 1.96 + 0.6 log10(v/40) -> 0.95 m there.
_ST_COL_H = (80.0, 115.0)       # ablation heights of ordinary meteors, km. Above ~115 km the
                                # width grows faster than rho^-0.25 (Stokan et al. 2013 saw
                                # up to 100 m above 110 km, on +3 mag meteors); that regime
                                # is outside this model, so the range stops below it.
_ST_COL_V = (11.0, 72.0)        # entry speeds, km/s: Earth's escape velocity to 72 km/s
_ST_COL_SCALE_H = 6.5           # atmospheric scale height near 100 km, km
_ST_W_EXP_V = 0.6               # r0 ~ v^0.6 (Ceplecha et al. 1998)
_ST_M_PER_PX = 43.0             # metres per original px at 100 km. 23 mm / 4.77 um = 1.49 "/px;
                                # at 100 km that is 43 m. A wide-field video camera (1280 px over
                                # 60 deg) is 80 m/px; either way an ordinary meteor's column is
                                # far below one pixel, so its width on the frame IS the PSF.
_ST_PSF_FWHM = 5.0              # original px. Stars on the nine meteor layers: 4.0-4.2 px, plus the
                                # detector's own 1 binned px blur in quadrature -> 5.0 px.
_ST_LEN = (150, 900)            # trail length on the frame, original px
_ST_TAPER = 0.60                # intensity at the very ends relative to the middle
_ST_LIGHTCURVE = 0.25           # 0 = flat, 1 = strong fade-in / fade-out at both ends


def _st_draw(rng, hh: int, ww: int, binning: int, ref_amp: float, ref_len: float,
             tier: int = 0):
    """One synthetic ordinary meteor: where, which way, how bright, how wide.

    hh, ww are ORIGINAL pixels; the result is in original-pixel units. `tier`
    indexes _ST_TIERS; the magnitude is uniform inside that tier so each tier
    gets the same number of draws whatever the frame's floor is.

    Magnitude -> ridge amplitude (sigma/px) is a power law in flux pinned to the
    detection floor: mag _ST_FLOOR_MAG reads _ST_FLOOR_AMP sigma/px. Brighter
    meteors are 10^(0.4 (M_floor - M)) x that. `ref_amp` / `ref_len` are
    accepted so the old CLI keeps working; they are unused, because the floor is
    a property of the detector and the frame, not of a trail length.

    Width: the luminous column of an ordinary meteor is about a metre wide,
    set by height (air density) and speed, NOT by magnitude (Ceplecha et al.
    1998, r0 ~ rho_air^-0.25 v^0.6; Stokan et al. 2013; Kaiser et al. 2005).
    At 43 m per px it is unresolved on every DSLR frame here, so the trail is
    drawn with the PSF width and the column is a small addition in quadrature:

        r0 = r_ref * exp((h - 100) / (4 H)) * (v / 40)^0.6     (metres, rms)
        FWHM = sqrt(PSF^2 + (2.355 r0 / m_per_px)^2)

    r_ref is Baggaley's initial-radius formula as quoted by Kaiser et al. 2005,
    log10 r0 = 0.0194 h - 1.96 + 0.6 log10(v / 40), evaluated at h = 100 km,
    v = 40 km/s: 0.95 m. The height exponent is Ceplecha's rho^-0.25 with
    rho ~ exp(-h / H). The formula is kept even though the column term is
    under 0.2 px for every draw: it is where a high-altitude or very fast
    meteor gets its width, and it is what a fireball model would build on.
    Fireballs themselves are out of scope here.
    """
    lo, hi = _ST_LEN
    L = float(rng.uniform(lo, min(hi, 0.5 * min(hh, ww))))
    ang = float(rng.uniform(0.0, 180.0))
    a = np.deg2rad(ang)
    ux, uy = float(np.cos(a)), float(np.sin(a))
    # Centre placed so the whole trail is inside the frame, with a margin of one
    # border band (edge_* is 4 binned px; a trail touching the edge would test
    # the border code, not the detector).
    m = 6 * binning
    ext_x, ext_y = abs(ux) * L / 2.0, abs(uy) * L / 2.0
    for _ in range(100):
        cx = float(rng.uniform(m + ext_x, ww - m - ext_x)) if ww - 2 * m > 2 * ext_x else ww / 2.0
        cy = float(rng.uniform(m + ext_y, hh - m - ext_y)) if hh - 2 * m > 2 * ext_y else hh / 2.0
        if m + ext_x <= cx <= ww - m - ext_x and m + ext_y <= cy <= hh - m - ext_y:
            break
    _, m_lo, m_hi = _ST_TIERS[tier]
    mag = float(rng.uniform(m_lo, m_hi))
    h_km = float(rng.uniform(_ST_COL_H[0], _ST_COL_H[1]))
    v_kms = float(rng.uniform(_ST_COL_V[0], _ST_COL_V[1]))
    r0 = _ST_COL_R0 * np.exp((h_km - 100.0) / (4.0 * _ST_COL_SCALE_H)) * (v_kms / 40.0) ** _ST_W_EXP_V
    fwhm = float(np.hypot(_ST_PSF_FWHM, 2.355 * r0 / _ST_M_PER_PX))
    amp = _ST_FLOOR_AMP * 10.0 ** (0.4 * (_ST_FLOOR_MAG - mag))
    s = np.linspace(0.0, 1.0, max(int(L), 16), dtype=np.float32)
    taper = _ST_TAPER + (1.0 - _ST_TAPER) * np.clip(np.minimum(s, 1.0 - s) / 0.25, 0.0, 1.0)
    curve = 1.0 - _ST_LIGHTCURVE * np.abs(2.0 * s - 1.0) ** 1.5
    along = (taper * curve).astype(np.float32)
    return dict(L=L, ang=ang, cx=cx, cy=cy, ux=ux, uy=uy, mag=mag, fwhm=fwhm, h_km=h_km,
                v_kms=v_kms, r0=float(r0), amp=float(amp), along=along, sigma_trail=fwhm / 2.3548)


def _st_render(tr, hh: int, ww: int, supers: int = 4) -> np.ndarray:
    """Render one drawn meteor as a unit-peak map in ORIGINAL pixels.

    Supersampled x4 so a sub-pixel-wide Gaussian is integrated, not aliased.
    """
    s = supers
    big = np.zeros((hh * s, ww * s), np.float32)
    x1 = int(round((tr["cx"] - tr["ux"] * tr["L"] / 2) * s))
    y1 = int(round((tr["cy"] - tr["uy"] * tr["L"] / 2) * s))
    x2 = int(round((tr["cx"] + tr["ux"] * tr["L"] / 2) * s))
    y2 = int(round((tr["cy"] + tr["uy"] * tr["L"] / 2) * s))
    core = cv2.line(big.copy(), (x1, y1), (x2, y2), 1.0, 1, cv2.LINE_8)
    # sigma in supersampled px; 0.35 original px is the thinnest drawn trail
    sig_s = max(tr["sigma_trail"] * s, 0.6)
    m = cv2.GaussianBlur(core, (0, 0), sig_s)[::s, ::s]
    m /= max(float(m.max()), 1e-9)
    # Light profile along the trail: bright in the middle, tapered at the ends.
    n = m.shape[0]
    xs = np.arange(ww, dtype=np.float32)[None, :]
    ys = np.arange(hh, dtype=np.float32)[:, None]
    t = ((xs - (tr["cx"] - tr["ux"] * tr["L"] / 2)) * tr["ux"]
         + (ys - (tr["cy"] - tr["uy"] * tr["L"] / 2)) * tr["uy"]) / tr["L"]
    prof = np.interp(np.clip(t, 0.0, 1.0), np.linspace(0.0, 1.0, len(tr["along"])), tr["along"]).astype(np.float32)
    return m * prof


def _st_match(cands: list[dict], tr: dict, binning: int, tol: float = 12.0) -> tuple | None:
    """The first candidate that lies on the drawn trail, as (cand, cover).

    Same test as tools/regress_trails.py uses on real meteors: both endpoints of
    the candidate within `tol` ORIGINAL px of the infinite line through the
    trail, direction within 8 deg, and the candidate covering at least 30 % of
    the trail's length. Endpoints are NOT required to coincide: a Hough segment
    that runs past the meteor into a neighbouring structure still found the
    meteor, and the old endpoint test scored that as a miss.
    """
    ax, ay = tr["cx"] - tr["ux"] * tr["L"] / 2, tr["cy"] - tr["uy"] * tr["L"] / 2
    bx, by = tr["cx"] + tr["ux"] * tr["L"] / 2, tr["cy"] + tr["uy"] * tr["L"] / 2
    dx, dy = bx - ax, by - ay
    L = float(np.hypot(dx, dy))
    ux, uy = dx / L, dy / L
    best = None
    for c in cands:
        cx1, cy1, cx2, cy2 = (c["x1"] * binning, c["y1"] * binning,
                              c["x2"] * binning, c["y2"] * binning)
        cdx, cdy = cx2 - cx1, cy2 - cy1
        cL = float(np.hypot(cdx, cdy))
        if cL < 1e-6 or abs((dx * cdx + dy * cdy) / (L * cL)) < np.cos(np.deg2rad(8.0)):
            continue
        r1x, r1y, r2x, r2y = cx1 - ax, cy1 - ay, cx2 - ax, cy2 - ay
        if max(abs(r1x * -uy + r1y * ux), abs(r2x * -uy + r2y * ux)) > tol:
            continue
        t1, t2 = (r1x * ux + r1y * uy) / L, (r2x * ux + r2y * uy) / L
        lo, hi = max(0.0, min(t1, t2)), min(1.0, max(t1, t2))
        cover = max(0.0, hi - lo)
        if cover >= 0.30 and (best is None or cover > best[1]):
            best = (c, cover)
    return best


def selftest_efficiency(path: str, binning: int = 4, per_mag: int = 60, seed: int | None = None,
                        mags: tuple = (1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0)) -> int:
    """Detection efficiency as a function of magnitude, on this frame.

    For each magnitude, `per_mag` meteors are drawn with random position,
    direction and length (the bright tier's geometry, so only brightness
    changes across the curve) and run through the standard preset. The result is
    the efficiency curve the detector has on THIS frame's noise; it is what
    tells a +3 from a +5 on the user's own data.

    Exit status is always 0: this is a measurement, not a pass/fail test. Costs
    about 1 s per draw on a 720p frame and 8 s on a 16 MP one, so keep `per_mag`
    small on big frames (40 x 9 magnitudes = 12 min on a 16 MP light).
    """
    rng = np.random.default_rng(seed)
    p = Params(binning=binning)
    b0, _ = load_binned(path, binning)
    nr0, sig = residual(b0, p)
    H, W = b0.shape
    hh, ww = H * binning, W * binning
    print(f"detection efficiency, standard preset   frame {ww}x{hh}, bin {binning}, "
          f"sigma {sig:.2f} ADU   {per_mag} draws per magnitude   "
          f"seed {seed if seed is not None else 'random'}")
    # Length split at the middle of what this frame can actually hold (a 1280x720
    # frame tops out at 360 px trails, a 16 MP one at 900).
    l_mid = 0.5 * (_ST_LEN[0] + min(_ST_LEN[1], 0.5 * min(hh, ww)))
    print(f"{'mag':>5} {'amp/px':>7} {'eff':>6}  {'short':>5} {'long':>5}  curve   (short < {l_mid:.0f} px)")
    for mag in mags:
        hits, short, long_ = 0, [0, 0], [0, 0]
        for _ in range(per_mag):
            tr = _st_draw(rng, hh, ww, binning, 8.0, 1500.0, 0)      # geometry only
            tr["mag"] = float(mag)
            tr["amp"] = _ST_FLOOR_AMP * 10.0 ** (0.4 * (_ST_FLOOR_MAG - mag))
            img = _st_render(tr, hh, ww)
            small = cv2.resize(img, (W, H), interpolation=cv2.INTER_AREA)
            c = detect_lines(nr0 + small * tr["amp"], max(int(round(tr["L"] * 0.6 / binning)), 8),
                             p, b=b0 + small * tr["amp"] * sig)
            ok = _st_match(c, tr, binning) is not None
            hits += ok
            bucket = short if tr["L"] < l_mid else long_
            bucket[1] += 1
            bucket[0] += ok
        eff = hits / per_mag
        bar = "#" * int(round(40 * eff))
        print(f"{mag:5.1f} {tr['amp']:7.2f} {eff:6.0%}  {short[0] / max(short[1], 1):5.0%} "
              f"{long_[0] / max(long_[1], 1):5.0%}  {bar}")
    print("short / long: efficiency for trails under / over that length. A gap between "
          "them is the integrated-SNR gate (snr_min), not the per-pixel one.")
    return 0


def selftest(path: str, length_px: int = 1500, amp_sigma: float = 8.0, binning: int = 4,
             count: int = 12, seed: int | None = None) -> int:
    """Inject synthetic ordinary meteors into a copy of a real file, one per trial,
    and run the whole pipeline on each.

    This is the only honest way to report a negative result: prove the detector
    reacts to trails of known brightness in *your* data. The old version drew one
    fixed 30-degree line through the centre at one brightness; this one draws
    `count` meteors with random position, direction, length and brightness, and a
    width from the PSF + luminous-column model. No fireballs: the faint end of
    the draws is a +6.5 meteor, the bright end +2.

    PASS rule. The draws come in three magnitude tiers, one per tier per round,
    so each tier always has the same count whatever the frame's floor is:

      bright  (1.5-2.5)  every one must be found. Measured efficiency here is
                         100 % on every frame tested, so a miss is a regression.
      middle  (2.5-3.5)  reported. This is where efficiency falls off a cliff
                         (90 % -> 10 % within one magnitude on 8-bit video), so
                         a pass/fail rule would be a coin toss; the number itself
                         is the result.
      faint   (3.5-6.5)  reported. Below what the frame shows.

    A candidate counts as found when it lies on the drawn trail (same test as
    tools/regress_trails.py: both endpoints within 12 px of its line, direction
    within 8 deg, covering >= 30 % of its length).

    The printout ends with the faintest magnitude found on this frame. A 16-bit
    light reaches deeper than 8-bit video.

    `length_px` and `amp_sigma` keep the old CLI working; they are reported and
    unused (the brightness scale is pinned to the detection floor, see _st_draw).
    """
    rng = np.random.default_rng(seed)
    p = Params(binning=binning)
    b0, _ = load_binned(path, binning)
    nr0, sig = residual(b0, p)
    H, W = b0.shape
    hh, ww = H * binning, W * binning
    # One draw per tier per round, so each tier ends with the same count.
    rounds = max(1, (count + len(_ST_TIERS) - 1) // len(_ST_TIERS))
    print(f"sigma={sig:.2f} ADU (binned)   frame {ww}x{hh}, bin {binning}   "
          f"seed {seed if seed is not None else 'random'}")
    print(f"{'#':>2} {'tier':6} {'mag':>5} {'len':>5} {'ang':>6} {'h km':>5} {'v':>4} {'r0 m':>5} "
          f"{'FWHM':>5} {'amp/px':>7}  result")
    tiers = {t[0]: [0, 0] for t in _ST_TIERS}
    fails, found_mags = [], []
    for i in range(rounds * len(_ST_TIERS)):
        tier_i = i % len(_ST_TIERS)
        tr = _st_draw(rng, hh, ww, binning, amp_sigma, float(length_px), tier_i)
        img = _st_render(tr, hh, ww)
        small = cv2.resize(img, (W, H), interpolation=cv2.INTER_AREA)
        z = nr0 + small * tr["amp"]
        bb = b0 + small * tr["amp"] * sig
        cands = detect_lines(z, max(int(round(tr["L"] * 0.6 / binning)), 8), p, b=bb)
        hit = _st_match(cands, tr, binning)
        name = _ST_TIERS[tier_i][0]
        tiers[name][1] += 1
        if hit:
            tiers[name][0] += 1
            found_mags.append(tr["mag"])
        elif name == "bright":
            fails.append(i)
        res = (f"found  len {hit[0]['length'] * binning:5.0f}  med {hit[0]['med']:5.1f}s  "
               f"w {hit[0]['width']:.1f}  cover {hit[1]:3.0%}") if hit else "MISSED"
        print(f"{i + 1:>2} {name:6} {tr['mag']:5.1f} {tr['L']:5.0f} {tr['ang']:6.1f} "
              f"{tr['h_km']:5.0f} {tr['v_kms']:4.0f} {tr['r0']:5.2f} {tr['fwhm']:5.1f} "
              f"{tr['amp']:7.2f}  {res}")
    b, mid, f = tiers["bright"], tiers["middle"], tiers["faint"]
    print(f"bright (1.5-2.5): {b[0]}/{b[1]} found (must be all)")
    print(f"middle (2.5-3.5): {mid[0]}/{mid[1]} found (the cliff, reported)")
    print(f"faint  (3.5-6.5): {f[0]}/{f[1]} found (reported only)")
    if found_mags:
        print(f"faintest found on this frame: mag {max(found_mags):.1f}")
    else:
        print("nothing found at any magnitude")
    if fails:
        print(f"FAIL - bright meteors missed: {[i + 1 for i in fails]}. Re-run with --seed "
              f"to repeat this exact draw.")
        return 1
    if b[1] == 0:
        print("FAIL - no bright draw; raise --count")
        return 1
    print("PASS")
    return 0


# -------------------------------------------------------------------------------- CLI

CSV_FIELDS = ["frame", "file", "length_px", "angle_deg", "med_sigma", "p10_sigma",
              "cont", "cv", "x1", "y1", "x2", "y2", "sigma_adu"]


def _worker_scan(task):
    """Module-level so ProcessPoolExecutor can pickle it."""
    path, min_len_px, params = task
    return scan_frame(path, min_len_px, params)


def _cli_sequence_filter(results: list[dict], p: Params, shift_px: float = 0.0) -> tuple[int, int]:
    """scan --sequence: mark candidates that repeat on an adjacent frame, in place.

    results[] only carries the candidates; the residuals are re-read for the frames
    that sit next to a frame with candidates (a few per night), not for all of them.
    `shift_px` is the landscape translation search range in original pixels.
    Returns (n_static, n_ray).
    """
    idx_cands = {i: r["candidates"] for i, r in enumerate(results) if r["candidates"]}
    want = {j for i in idx_cands for j in (i - 1, i, i + 1) if 0 <= j < len(results)}
    nrs = {}
    for j in sorted(want):
        try:
            nrs[j] = prepare_frame(results[j]["path"], p)["nr"]
        except Exception:                   # noqa: BLE001 - an unreadable neighbour is skipped
            nrs[j] = None
    filter_sequence(idx_cands, lambda i: nrs.get(i), p,
                    SeqParams(shift=shift_px / float(p.binning)))
    return (sum(1 for cl in idx_cands.values() for c in cl if c.get("seq") == "static"),
            sum(1 for cl in idx_cands.values() for c in cl if c.get("seq") == "ray"))


def _collect(target: str, pattern: str) -> list[str]:
    if os.path.isdir(target):
        files = []
        for ext in pattern.split(","):
            files += glob.glob(os.path.join(target, ext.strip()))
        return sorted(files)
    return sorted(glob.glob(target))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="meteor / satellite trail detector for raw light frames")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(sp):
        sp.add_argument("target", help="directory or glob of FITS files")
        sp.add_argument("--pattern", default="*.fit,*.fits,*.fts", help="extensions inside a directory")
        sp.add_argument("--bin", type=int, default=4, help="binning (4 is CFA-safe, 1 = none)")
        sp.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) // 2),
                        help="parallel worker processes")
        sp.add_argument("--out", default="results.csv")

    sp = sub.add_parser("scan", help="per-frame linear detection (fast)")
    add_common(sp)
    sp.add_argument("--min-len-px", type=int, default=192, help="shortest trail, original pixels (32-2048)")
    sp.add_argument("--interp", choices=INTERP_METHODS, default="cubic",
                    help="background interpolation: cubic (default), linear, median3")
    sp.add_argument("--sigma", type=float, default=3.5, help="pixel threshold in robust sigma")
    sp.add_argument("--med-sigma", type=float, default=3.5, help="min median SNR along the line")
    sp.add_argument("--cont", type=float, default=0.70, help="min fraction of line above noise")
    sp.add_argument("--sequence", action="store_true",
                    help="drop candidates that repeat in an adjacent frame (static "
                         "features, satellites, planes). Only for a real time series.")
    sp.add_argument("--shift", type=float, default=0.0,
                    help="with --sequence: search range (+- px, original) for the "
                         "landscape moving between adjacent frames on an equatorial "
                         "mount. drift/frame = exposure_s * 15.04 / arcsec_per_px; "
                         "arcsec_per_px = 206.265 * pixel_um / focal_mm. 0 = same pixel.")
    sp.add_argument("--annotate", type=int, default=0, help="write crops for this many hit frames")
    sp.add_argument("--annotate-dir", default="candidates")

    tp = sub.add_parser("transient", help="group-median, shape-agnostic (slower, cross-check)")
    add_common(tp)
    tp.add_argument("--group", type=int, default=20)
    tp.add_argument("--sigma", type=float, default=5.0)
    tp.add_argument("--min-area", type=int, default=20, help="binned pixels")

    st = sub.add_parser("selftest", help="inject synthetic ordinary meteors and verify detection")
    st.add_argument("target", help="one real frame (FITS, or any image OpenCV / Pillow reads)")
    st.add_argument("--length-px", type=int, default=1500,
                    help="kept for compatibility; the brightness scale is pinned to the "
                         "detection floor, not to this length")
    st.add_argument("--amp", type=float, default=8.0,
                    help="kept for compatibility; see --length-px")
    st.add_argument("--bin", type=int, default=4)
    st.add_argument("--count", type=int, default=12,
                    help="total draws, split evenly over the three magnitude tiers (default 12)")
    st.add_argument("--seed", type=int, default=None,
                    help="repeat an earlier run exactly; default = a new draw every run")
    st.add_argument("--efficiency", action="store_true",
                    help="measure detection efficiency vs magnitude instead of pass/fail")
    st.add_argument("--per-mag", type=int, default=40,
                    help="with --efficiency: draws per magnitude step (1 s each on 720p, "
                         "8 s on a 16 MP frame)")

    args = ap.parse_args(argv)

    if args.cmd == "selftest":
        if args.efficiency:
            return selftest_efficiency(args.target, args.bin, args.per_mag, args.seed)
        return selftest(args.target, args.length_px, args.amp, args.bin, args.count, args.seed)

    files = _collect(args.target, args.pattern)
    if not files:
        print("no files matched", args.target)
        return 2
    print(f"{len(files)} files")

    if args.cmd == "scan":
        p = Params(binning=args.bin, sigma=args.sigma, interp=args.interp,
                   med_min=args.med_sigma, cont_min=args.cont)
        t0 = time.time()
        rows = []
        hits = 0

        def work(path):
            return scan_frame(path, args.min_len_px, p)

        if args.jobs > 1:
            from concurrent.futures import ProcessPoolExecutor
            tasks = [(f, args.min_len_px, p) for f in files]
            with ProcessPoolExecutor(max_workers=args.jobs) as ex:
                results = []
                for i, r in enumerate(ex.map(_worker_scan, tasks, chunksize=4)):
                    results.append(r)
                    if (i + 1) % 50 == 0:
                        print(f"  {i + 1}/{len(files)}  {time.time() - t0:.0f}s", flush=True)
        else:
            results = []
            for i, f in enumerate(files):
                results.append(work(f))
                if (i + 1) % 50 == 0:
                    print(f"  {i + 1}/{len(files)}  {time.time() - t0:.0f}s")

        # The sequence filter marks the candidate dicts in place, so it runs before
        # the rows are built from them.
        if args.sequence:
            n_st, n_ray = _cli_sequence_filter(results, p, shift_px=args.shift)
            print(f"sequence filter: {n_st} static + {n_ray} ray-continuation marked, "
                  f"{sum(len(r['candidates']) for r in results) - n_st - n_ray} kept")

        for idx, r in enumerate(results):
            if not r["candidates"]:
                continue
            hits += 1
            if args.annotate and hits <= args.annotate:
                annotate(r["path"], r["candidates"], args.annotate_dir, idx)
            for c in r["candidates"]:
                ang = np.degrees(np.arctan2(c["y2"] - c["y1"], c["x2"] - c["x1"])) % 180
                rows.append(dict(frame=idx + 1, file=os.path.basename(r["path"]),
                                 length_px=round(c["length_px"], 1), angle_deg=round(ang, 1),
                                 med_sigma=round(c["med"], 2), p10_sigma=round(c["p10"], 2),
                                 cont=round(c["cont"], 3), cv=round(c["cv"], 3),
                                 x1=c["x1"], y1=c["y1"], x2=c["x2"], y2=c["y2"],
                                 sigma_adu=round(r["sigma"], 2),
                                 seq=c.get("seq", ""), seq_at=round(c.get("seq_at", 0.0), 2)))

        kept_rows = [r for r in rows if not r["seq"]]
        with open(args.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=CSV_FIELDS + (["seq", "seq_at"] if args.sequence else []))
            w.writeheader()
            # the removed rows are kept in the CSV with their tag, so a wrongly
            # removed meteor can be found again; the `seq` column says which.
            w.writerows(rows)
        if args.sequence:
            print(f"{hits} of {len(files)} frames have candidates, {len(rows)} rows "
                  f"({len(kept_rows)} kept, {len(rows) - len(kept_rows)} marked) -> {args.out}")
        else:
            print(f"\n{hits} of {len(files)} frames have candidates, {len(rows)} rows -> {args.out}")
        print(f"{time.time() - t0:.0f}s total, {1000 * (time.time() - t0) / len(files):.0f} ms/frame")
        if hits == 0:
            print("nothing found. Run `selftest` on one of these files to prove the "
                  "detector reacts, or try lowering --sigma / --med-sigma for fainter trails.")
        return 0

    if args.cmd == "transient":
        rows = transient_scan(files, args.group, args.bin, args.sigma, args.min_area)
        if rows:
            with open(args.out, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
        print(f"{len(rows)} anomalies -> {args.out}")
        big = [r for r in rows if max(r["w"], r["h"]) >= 100]
        print(f"{len(big)} of them are >= 100 px across (the rest are star residuals)")
        return 0

    return 1


if __name__ == "__main__":
    if len(sys.argv) == 1:      # e.g. when Siril lists this file in the Scripts menu
        print("meteor_scan.py - meteor / satellite trail detector")
        print("usage: meteor_scan.py {scan,transient,selftest} <target> [options]")
        print("       meteor_scan.py selftest <one frame>")
        sys.exit(0)
    sys.exit(main())

def overlay_candidates(path: str, cands: list[dict], out_png: str, max_n: int = 400) -> str:
    """Write a display copy of the frame with every candidate drawn on it.

    Siril can only draw a selection box from a script, one at a time, so a picture with
    all candidates marked is the practical way to eyeball a scan. The stretch is for
    display only; the geometry is untouched.
    """
    import cv2
    a = load_any(path, 1)[0]
    vis = cv2.cvtColor(_stretch(a), cv2.COLOR_GRAY2BGR)
    for i, c in enumerate(cands[:max_n]):
        p1 = (int(c["x1"]), int(c["y1"]))
        p2 = (int(c["x2"]), int(c["y2"]))
        cv2.line(vis, p1, p2, (60, 60, 255), 3, cv2.LINE_AA)
        cv2.circle(vis, p1, 18, (60, 60, 255), 2, cv2.LINE_AA)
        cv2.circle(vis, p2, 18, (60, 60, 255), 2, cv2.LINE_AA)
        cv2.putText(vis, str(i + 1), (p1[0] + 22, p1[1] - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 255, 255), 3, cv2.LINE_AA)
    # JPEG, not PNG: the overlay exists to be looked at, and a 24 MB lossless PNG per
    # click is not worth it. Depth of the source is unaffected — this is a display copy.
    # cv2.imwrite cannot write a non-ASCII path on Windows either — it returns False and
    # says nothing, which reads exactly like "the file was never created".
    ok, buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        raise IOError("PNG encoding failed")
    buf.tofile(out_png)
    if not os.path.isfile(out_png):
        raise IOError(f"could not write {out_png}")
    return out_png


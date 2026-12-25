#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
arcmeasure.py — measure the geometry of one candidate: length, continuity, sagitta.

Kept separate from the detector: a curvature estimate is easy to get plausibly wrong
(a tracker following noise reports per-cent sag on a straight trail), so this module
is small, stateless, and checked against synthetic curves.

    python arcmeasure.py            # runs the self-test below

Method: follow the ridge with track_ridge() — first a coarse single-parameter
parabola scan across the chord so even a strongly curved wide-angle / fisheye arc
is bracketed immediately, then narrow-window (+-inner) iterative centroid refinement
around the current quadratic fit. Fit v = a*u^2 + b*u + c with sigma clipping, then
sag = |a| * (L/2)^2 (exact geometric sagitta of the parabola over span L). In a
gnomonic projection a great circle is exactly straight, so any sag here is lens
distortion — the number is measured and bounded, never predicted.
"""
from __future__ import annotations

import numpy as np
import cv2


def _bilinear(img, xs, ys):
    xs = np.clip(np.asarray(xs, np.float32), 0, img.shape[1] - 1.001)
    ys = np.clip(np.asarray(ys, np.float32), 0, img.shape[0] - 1.001)
    x0 = xs.astype(np.int32)
    y0 = ys.astype(np.int32)
    fx = xs - x0
    fy = ys - y0
    return (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x0 + 1] * fx * (1 - fy)
            + img[y0 + 1, x0] * (1 - fx) * fy + img[y0 + 1, x0 + 1] * fx * fy)


def fit_quadratic(us, voff, weight, clip: float = 1.5) -> np.ndarray:
    """Sigma-clipped, intensity-weighted v = a*u^2 + b*u + c through stations."""
    uu = np.asarray(us, float)
    vv = np.asarray(voff, float)
    ww = np.clip(np.asarray(weight, float), 0.1, 10.0)
    coef = np.zeros(3)
    for _ in range(3):
        if uu.size < 4:
            break
        A = np.vstack([uu ** 2, uu, np.ones_like(uu)]).T
        sw = np.sqrt(ww)
        coef, *_ = np.linalg.lstsq(A * sw[:, None], vv * sw, rcond=None)
        r = vv - A @ coef
        keep = np.abs(r) < clip
        if keep.sum() < 10 or keep.all():
            break
        uu, vv, ww = uu[keep], vv[keep], ww[keep]
    return coef


def track_ridge(nr, x1, y1, x2, y2, inner: float = 3.0, n_iter: int = 10,
                clip: float = 1.5, max_sag: float = 0.20):
    """Follow the ridge from P1 to P2 in the chord frame.

    Returns (us, voff, peak, coef) where `us` runs 0..L along P1->P2, `voff` is
    the absolute perpendicular ridge offset from the straight chord, `peak` is
    the ridge peak at each station, and `coef = (a, b, c)` is the fitted
    quadratic v(u) = a*u^2 + b*u + c — or None when fewer than 10 stations survive.

    Two-stage lock:
      1. Coarse single-parameter scan of chord-anchored parabolas
         v(u) = s * 4*u*(L-u)/L^2 up to +-max_sag*L, scored by along-curve median
         (robust against an isolated bright star off the trail). A straight chord
         (s = 0) wins unless a curved hypothesis is clearly brighter.
      2. Narrow-window (+-inner) iterative refinement: at each pass the window is
         recentred on the current quadratic `base`, the intensity-weighted
         centroid `dv` inside +-inner is accumulated into `base + dv`, and the
         quadratic is refit with sigma clipping until convergence.
    """
    d = np.array([x2 - x1, y2 - y1], float)
    L0 = float(np.hypot(*d))
    if L0 < 8:
        return None
    ux, uy = d / L0
    vx, vy = -uy, ux
    us = np.arange(0.0, L0 + 1e-6, 1.0)

    # Stage 1: coarse parabola bracket
    h_max = max_sag * L0
    step = max(1.5, 0.6 * inner)
    n_pos = int(np.ceil(h_max / step))
    s_grid = np.concatenate([[0.0],
                             np.arange(1, n_pos + 1) * step,
                             -np.arange(1, n_pos + 1) * step])
    shape = 4.0 * us * (L0 - us) / (L0 * L0)
    vs_try = s_grid[:, None] * shape[None, :]
    xs_try = np.clip(x1 + ux * us[None, :] + vs_try * vx, 0, nr.shape[1] - 1.001)
    ys_try = np.clip(y1 + uy * us[None, :] + vs_try * vy, 0, nr.shape[0] - 1.001)
    scores = np.median(_bilinear(nr, xs_try, ys_try), axis=1)
    best_i = int(np.argmax(scores))
    if best_i != 0 and scores[best_i] <= scores[0] + 0.3:
        best_i = 0
    s0 = float(s_grid[best_i])
    coef = np.array([-4.0 * s0 / (L0 * L0), 4.0 * s0 / L0, 0.0], float)

    # Stage 2: narrow-window iterative centroid refinement
    offs = np.arange(-inner, inner + 0.25, 0.5)
    v_abs = np.zeros_like(us)
    pk = np.zeros_like(us)
    good = np.zeros(us.shape, dtype=bool)
    for _ in range(n_iter):
        base = coef[0] * us ** 2 + coef[1] * us + coef[2]
        xs = np.clip(x1 + ux * us[:, None] + (base[:, None] + offs[None, :]) * vx,
                     0, nr.shape[1] - 1.001)
        ys = np.clip(y1 + uy * us[:, None] + (base[:, None] + offs[None, :]) * vy,
                     0, nr.shape[0] - 1.001)
        prof = _bilinear(nr, xs, ys)
        wgt = np.clip(prof, 0, None)
        tot = wgt.sum(axis=1)
        ok = tot > 1e-6
        dv = np.where(ok, (wgt * offs[None, :]).sum(axis=1) / np.where(ok, tot, 1.0), 0.0)
        pk = prof.max(axis=1)
        good = ok & (pk > 1.5)
        if good.sum() < 10:
            return None
        v_abs = base + dv
        new_coef = fit_quadratic(us[good], v_abs[good], pk[good], clip)
        if np.allclose(new_coef, coef, atol=1e-5, rtol=1e-3):
            coef = new_coef
            break
        coef = new_coef
    return us[good], v_abs[good], pk[good], coef


def measure_arc(nr, x1, y1, x2, y2, band=None, step=1.0, clip=1.5, ext=0.92,
                sag_allow: float = 0.03):
    """nr: noise-normalised residual. Endpoints in the same pixel grid.

    `band`, `step` are kept for the caller's signature; the tracker sizes its own
    window and brackets curves up to max(0.20, 1.5 * sag_allow) (see track_ridge).

    Returns dict with length, sag_px, sag_pct, rms, cont, med, snr.
    """
    max_sag = max(0.20, 1.5 * float(sag_allow))
    trk = track_ridge(nr, x1, y1, x2, y2, clip=clip, max_sag=max_sag)
    if trk is None:
        return None
    us_all, v_all, pk_all, _ = trk
    span_full = float(us_all.max() - us_all.min())
    if span_full < 8:
        return None
    L0 = float(np.hypot(x2 - x1, y2 - y1))
    # Trim the very tips when fitting the curvature so tapered/blurred ends do not
    # skew the parabola, then evaluate sagitta over the full surviving span.
    keep = (us_all >= 0.5 * (1.0 - ext) * L0) & (us_all <= L0 - 0.5 * (1.0 - ext) * L0)
    us, voff, peak = us_all[keep], v_all[keep], pk_all[keep]
    if us.size < 10:
        us, voff, peak = us_all, v_all, pk_all
    coef = fit_quadratic(us, voff, peak, clip)
    sag = abs(float(coef[0])) * (span_full / 2.0) ** 2
    rms = float(np.sqrt(np.mean((voff - np.vstack([us ** 2, us, np.ones_like(us)]).T @ coef) ** 2)))
    return dict(length=span_full, sag_px=float(sag),
                sag_pct=(sag / span_full) if span_full > 0 else 99.0,
                rms=rms, cont=float(np.mean(peak > 1.5)),
                med=float(np.median(peak)), snr=float(np.median(peak) * np.sqrt(span_full)))


def _selftest():
    """Synthetic check: recover a known sagitta, and report ~0 on a straight line."""
    h, w = 400, 700
    rng = np.random.default_rng(0)
    y0, x0 = 200, 350
    L = 300.0
    t = np.deg2rad(20)
    ux, uy = np.cos(t), np.sin(t)
    vx, vy = -uy, ux
    print("%-10s %-10s %-10s %-10s" % ("true_sag%", "sag%", "len", "rms"))
    for pct in (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0, 12.0, 15.0, 18.0):
        img = rng.normal(0, 1, (h, w)).astype(np.float32)
        sag_px = pct / 100.0 * L
        for s in np.linspace(-L / 2, L / 2, 4 * int(L)):
            v = sag_px * (1.0 - (s / (L / 2)) ** 2)
            px = x0 + s * ux + v * vx
            py = y0 + s * uy + v * vy
            cv2.circle(img, (int(round(px)), int(round(py))), 1, 6.0, -1)
        x1 = x0 - L / 2 * ux
        y1 = y0 - L / 2 * uy
        x2 = x0 + L / 2 * ux
        y2 = y0 + L / 2 * uy
        r = measure_arc(img, x1, y1, x2, y2)
        print("%-10.2f %-10.2f %-10.1f %-10.2f" % (pct, r["sag_pct"] * 100,
                                                   r["length"], r["rms"]))


if __name__ == "__main__":
    _selftest()

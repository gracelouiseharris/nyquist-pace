"""hills.py — cadence and left/right symmetry on hills vs flats.

Each stride gets the grade under it: elevation change over ~60 m of distance from the
watch (barometric altitude + GPS distance), at the stride's time. Strides are grouped into
five grade bins and each bin gets cadence, pace, per-side swing and knee measures, and the
same symmetry indices as the rest of the site.
"""
import numpy as np

BINS = [(-np.inf, -4.0, "steep_down", "Steep downhill"),
        (-4.0, -1.5, "down", "Downhill"),
        (-1.5, 1.5, "flat", "Flat"),
        (1.5, 4.0, "up", "Uphill"),
        (4.0, np.inf, "steep_up", "Steep uphill")]
M_PER_MILE = 1609.344
MIN_STRIDES = 30


def grade_series(fit, half_window_m=30.0):
    """Grade (%) at each watch sample: rise over run across +-30 m of distance."""
    t, d, a = fit["t"], fit["dist"].copy(), fit["alt"].copy()
    ok = np.isfinite(d) & np.isfinite(a)
    if ok.sum() < 30:
        return None
    t, d, a = t[ok], np.maximum.accumulate(d[ok]), a[ok]
    k = 5                                                   # light smoothing of barometric noise
    a = np.convolve(np.pad(a, k, mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), mode="valid")
    lo = np.searchsorted(d, d - half_window_m)
    hi = np.clip(np.searchsorted(d, d + half_window_m), 0, len(d) - 1)
    run = d[hi] - d[lo]
    g = np.where(run > 0.8 * 2 * half_window_m, 100 * (a[hi] - a[lo]) / np.maximum(run, 1e-6), np.nan)
    spd = np.full_like(t, np.nan)
    if np.isfinite(fit["speed"]).any():
        spd = np.interp(t, fit["t"][np.isfinite(fit["speed"])], fit["speed"][np.isfinite(fit["speed"])])
    return {"t": t, "grade": g, "speed": spd}


def _phase_offset(ev_r, ev_l):
    ph = []
    for tl in ev_l:
        j = np.searchsorted(ev_r, tl)
        if 0 < j < len(ev_r):
            T = ev_r[j] - ev_r[j - 1]
            if 0 < T < 2:
                ph.append((tl - ev_r[j - 1]) / T)
    return round(float((np.median(ph) - 0.5) * 100), 1) if len(ph) >= MIN_STRIDES else None


def _si(a, b):
    if a is None or b is None:
        return None
    m = (a + b) / 2
    return round(100 * (a - b) / m, 1) if m else None


def _med(x, nd=1):
    x = np.asarray([v for v in x if v is not None and np.isfinite(v)], float)
    return round(float(np.median(x)), nd) if len(x) else None


def analyse(chunks, use, fit, offset=0.0, synced=True):
    """chunks: chunk summaries (with per-stride rows); use: which chunks count (main activity);
    offset: add to stride times to get watch time (0 for phone-recorded runs)."""
    gs = grade_series(fit)
    if gs is None:
        return None
    rows = {"L": [], "R": []}
    for ch, u in zip(chunks, use):
        if not u:
            continue
        for side in ("L", "R"):
            sd = ch.get("sides", {}).get(side)
            if sd and sd.get("stride_rows"):
                rows[side] += sd["stride_rows"]
    sides = [s for s in ("L", "R") if rows[s]]
    if not sides:
        return None
    per = {}
    for side in sides:
        r = np.array([[np.nan if v is None else v for v in row] for row in rows[side]], float)
        r = r[np.argsort(r[:, 0])]
        tm = r[:, 0] + offset + r[:, 1] / 2
        g = np.interp(tm, gs["t"], gs["grade"], left=np.nan, right=np.nan)
        sp = np.interp(tm, gs["t"], gs["speed"], left=np.nan, right=np.nan)
        per[side] = {"r": r, "grade": g, "speed": sp, "start": r[:, 0] + offset}
    out = []
    for lo, hi, key, label in BINS:
        b = {"key": key, "label": label, "sides": {}}
        for side in sides:
            P = per[side]
            m = (P["grade"] >= lo) & (P["grade"] < hi)
            if m.sum() < MIN_STRIDES:
                continue
            r = P["r"][m]
            b["sides"][side] = {"strides": int(m.sum()), "cadence": _med(120 / r[:, 1]),
                                "thigh_swing": _med(r[:, 2]), "calf_swing": _med(r[:, 3]),
                                "knee_range": _med(r[:, 4]), "knee_peak": _med(r[:, 5])}
            if "minutes" not in b:
                b["minutes"] = round(float(np.sum(r[:, 1])) / 60, 1)
                b["grade"] = _med(P["grade"][m])
                spd = _med(P["speed"][m], 3)
                b["pace_s_per_mi"] = round(M_PER_MILE / spd, 1) if spd and spd > 0.5 else None
                b["cadence"] = b["sides"][side]["cadence"]
        if not b["sides"]:
            continue
        L, R = b["sides"].get("L"), b["sides"].get("R")
        if L and R:
            b["cadence"] = _med([L["cadence"], R["cadence"]])
            b["sym"] = {k: _si(L[k], R[k]) for k in ("thigh_swing", "calf_swing", "knee_range", "knee_peak")}
            if synced:
                mr = (per["R"]["grade"] >= lo) & (per["R"]["grade"] < hi)
                ev_r = per["R"]["start"]
                ev_l = per["L"]["start"]
                # left events whose enclosing right stride is in this bin
                j = np.searchsorted(ev_r, ev_l)
                keep = (j > 0) & (j < len(ev_r))
                keep[keep] = mr[j[keep] - 1]
                b["sym"]["timing"] = _phase_offset(ev_r, ev_l[keep])
        out.append(b)
    return {"bins": out} if out else None

"""gait.py — per-minute running metrics from synced IMU streams, for the public website.

Only summary metrics and averaged stride shapes leave this module; no raw samples.
Works for any limb segment (thigh, shank, ankle, wrist): it finds each node's dominant
(sagittal) rotation axis, then measures each stride on that axis.
"""
import math
from datetime import datetime

import numpy as np
from scipy.signal import butter, filtfilt, find_peaks

WIN_S = 60.0
RUN_MIN_SPM = 140      # below this a window is walking/stopped, not running


def _lp(x, fc, fs):
    b, a = butter(4, fc / (fs / 2))
    return filtfilt(b, a, x)


def _hp(x, fc, fs):
    b, a = butter(2, fc / (fs / 2), "high")
    return filtfilt(b, a, x)


def _stride_freq(x, fs):
    x = x - x.mean()
    n = len(x)
    F = np.abs(np.fft.rfft(x * np.hanning(n), 8 * n))
    f = np.fft.rfftfreq(8 * n, 1 / fs)
    m = (f > 0.5) & (f < 2.2)
    return float(f[m][np.argmax(F[m])])


def sagittal(node):
    """Unit vector of the leg's main rotation axis, signed so the biggest peaks are positive.

    Found by PCA on the gyro band-passed to gait frequencies (0.5-3 Hz), so it works
    however the board sits on the leg (strap, pocket, tilted)."""
    fs = node.fs
    b, a = butter(4, [0.5 / (fs / 2), 3.0 / (fs / 2)], "band")
    gb = np.vstack([filtfilt(b, a, node.gyro[:, i]) for i in range(3)]).T
    act = np.linalg.norm(gb, axis=1) > 30             # moving samples only
    sel = gb[act] if act.sum() > 10 * fs else gb
    w, v = np.linalg.eigh(np.cov(sel.T))
    vec = v[:, -1]
    x = node.gyro @ vec
    if np.percentile(x, 99.5) < -np.percentile(x, 0.5):
        vec = -vec
    return vec


def node_windows(node, t0, n_win):
    """Per-minute metrics and stride events for one node."""
    vec = sagittal(node)
    fs = node.fs
    gsag = node.gyro @ vec
    out = []
    for w in range(n_win):
        a, b = t0 + w * WIN_S, t0 + (w + 1) * WIN_S
        i0, i1 = np.searchsorted(node.t, [a, b])
        rec = {"moving": False}
        if i1 - i0 < 0.8 * WIN_S * fs:
            out.append(None)
            continue
        t = node.t[i0:i1]
        gy = gsag[i0:i1]
        am = np.linalg.norm(node.acc[i0:i1], axis=1)
        rms = float(np.sqrt(np.mean((gy - gy.mean()) ** 2)))
        if rms < 60 or np.std(am) < 0.3:
            out.append(rec)
            continue
        f = _stride_freq(gy, fs)
        if 120.0 * f < RUN_MIN_SPM:
            out.append(rec)
            continue
        g8 = _lp(gy, 8, fs)
        span = np.percentile(g8, 99) - np.percentile(g8, 1)
        pk, _ = find_peaks(g8, distance=max(1, int(0.6 / f * fs)), prominence=0.3 * span)
        ang = np.cumsum(_hp(gy, 0.5, fs)) / fs
        strides, profiles = [], []
        for p, q in zip(pk[:-1], pk[1:]):
            dur = (q - p) / fs
            if not (0.6 / f < dur < 1.5 / f):
                continue
            seg = slice(p, q)
            strides.append((dur, float(np.ptp(ang[seg])), float(np.max(np.abs(gy[seg]))), float(np.max(am[seg]))))
            profiles.append(np.interp(np.linspace(0, q - p, 101), np.arange(q - p + 1), g8[p:q + 1]))
        if len(strides) < 10:
            out.append(rec)
            continue
        s = np.array(strides)
        rec.update(
            moving=True,
            cadence=round(120.0 * f, 1),                          # steps/min = 2 x stride freq
            swing_deg=round(float(np.median(s[:, 1])), 1),
            peak_dps=round(float(np.median(s[:, 2])), 0),
            impact_g=round(float(np.median(s[:, 3])), 2),
            stride_cv=round(float(100 * np.std(s[:, 0]) / np.mean(s[:, 0])), 2),
            events=t[pk],
            profile=np.mean(profiles, axis=0),
        )
        out.append(rec)
    return out


def _phase_offset(ev_r, ev_l):
    """Where left-side events fall within the right stride, as % offset from 50 %.
    0 = perfectly alternating; positive = left side comes late."""
    ph = []
    for tl in ev_l:
        j = np.searchsorted(ev_r, tl)
        if 0 < j < len(ev_r):
            T = ev_r[j] - ev_r[j - 1]
            if T > 0:
                ph.append((tl - ev_r[j - 1]) / T)
    if len(ph) < 10:
        return None
    return round(float((np.median(ph) - 0.5) * 100), 1)


def _clean(v):
    if v is None:
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def process_run(run_id, nodes, start=None, synced=True, title=None):
    nodes = [n for n in nodes if n is not None and len(n.t) > 0]
    t0 = start if start is not None else min(n.t[0] for n in nodes)
    t_end = max(n.t[-1] for n in nodes)
    n_win = int(math.ceil((t_end - t0) / WIN_S))
    per = {n.location: node_windows(n, t0, n_win) for n in nodes}

    def series(loc, key):
        return [_clean(w.get(key)) if (w and w.get("moving")) else None for w in per[loc]]

    # cadence: median across nodes per minute
    cad = []
    for w in range(n_win):
        vals = [per[l][w]["cadence"] for l in per if per[l][w] and per[l][w].get("moving")]
        cad.append(round(float(np.median(vals)), 1) if vals else None)
    moving = [c is not None for c in cad]

    node_out = []
    for n in nodes:
        w = per[n.location]
        mv = [x for x in w if x and x.get("moving")]
        q = max(1, len(mv) // 5)
        prof = {}
        if len(mv) >= 2:
            prof = {"early": np.round(np.mean([x["profile"] for x in mv[:q]], axis=0), 1).tolist(),
                    "late": np.round(np.mean([x["profile"] for x in mv[-q:]], axis=0), 1).tolist()}
        cover = sum(1 for x in w if x is not None) / max(1, n_win)
        node_out.append({
            "location": n.location, "name": n.name,
            "fs_hz": round(n.fs, 2), "sync_ms": round(n.sync_ms, 1) if synced else None,
            "coverage_pct": round(100 * cover, 1),
            "battery_v": [round(n.battery_v[0][1], 2), round(n.battery_v[-1][1], 2)] if n.battery_v else None,
            "swing_deg": series(n.location, "swing_deg"),
            "peak_dps": series(n.location, "peak_dps"),
            "impact_g": series(n.location, "impact_g"),
            "stride_cv": series(n.location, "stride_cv"),
            "profile": prof,
        })

    pairs = []
    segs = {}
    for loc in per:
        if len(loc) > 2 and loc[1] == "-" and loc[0] in "LR":
            segs.setdefault(loc[2:], {})[loc[0]] = loc
    for seg, d in segs.items():
        if "L" not in d or "R" not in d:
            continue
        L, R = per[d["L"]], per[d["R"]]
        swing_si, timing = [], []
        for a, b in zip(L, R):
            if a and b and a.get("moving") and b.get("moving"):
                m = (a["swing_deg"] + b["swing_deg"]) / 2
                swing_si.append(round(100 * (a["swing_deg"] - b["swing_deg"]) / m, 1) if m else None)
                timing.append(_phase_offset(b["events"], a["events"]) if synced else None)
            else:
                swing_si.append(None)
                timing.append(None)
        pairs.append({"segment": seg, "swing_asym_pct": swing_si, "timing_offset_pct": timing})

    def med(xs):
        xs = [x for x in xs if x is not None]
        return round(float(np.median(xs)), 1) if xs else None

    def change(xs):
        xs = [x for x in xs if x is not None]
        if len(xs) < 5:
            return None
        q = max(1, len(xs) // 5)
        a, b = np.mean(xs[:q]), np.mean(xs[-q:])
        return round(float(100 * (b - a) / a), 1) if a else None

    # Public files carry the date only, not the exact start time.
    date = datetime.fromtimestamp(t0).strftime("%Y-%m-%d")
    summary = {
        "duration_min": round((t_end - t0) / 60, 1),
        "moving_min": int(sum(moving)),
        "cadence_spm": med(cad),
        "swing_asym_pct": med(pairs[0]["swing_asym_pct"]) if pairs else None,
        "timing_offset_pct": med(pairs[0]["timing_offset_pct"]) if pairs else None,
        "swing_change_pct": {n["location"]: change(n["swing_deg"]) for n in node_out},
    }
    detail = {
        "id": run_id, "title": title, "date": date, "synced": synced,
        "minutes": list(range(n_win)), "cadence_spm": cad,
        "nodes": node_out, "pairs": pairs, "summary": summary,
    }
    index_entry = {"id": run_id, "title": title, "date": date, "locations": [n.location for n in nodes],
                   "synced": synced, **summary}
    return index_entry, detail

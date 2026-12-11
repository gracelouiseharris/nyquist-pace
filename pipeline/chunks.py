"""chunks.py — run processing in 60-second chunks: segment angles, knee angle, symmetry.

Designed so the same steps can later run on the phone during a run:
  1. per node, once: main rotation axis (PCA of gait-band gyro) and a standing
     calibration (gravity direction while still), kept as state;
  2. per node, streaming: sagittal segment angle from a complementary filter
     (integrated gyro, slowly corrected toward the accelerometer's tilt);
  3. per 60-s chunk: strides (from the shank if worn, else the thigh), and per stride
     segment swing range, peak rotation speed, impact, and knee angle = thigh - shank;
  4. per chunk summary: medians per node/side and left-right symmetry indices.

Only the chunk summaries (a few KB per minute) are needed afterwards; the raw samples
can be discarded once a run is processed.
"""
import math
from datetime import datetime

import numpy as np
from scipy.signal import butter, filtfilt, find_peaks, lfilter

CHUNK_S = 60.0
RUN_MIN_SPM = 140
WALK_MIN_SPM = 70
COMP_TAU_S = 2.0          # complementary filter time constant without a bias estimate
COMP_TAU_CAL_S = 10.0     # with the gyro bias measured during the standing calibration
SIDES = ("L", "R")


# ---------------------------------------------------------------- per-node state
def _lp(x, fc, fs, order=4):
    b, a = butter(order, fc / (fs / 2))
    return filtfilt(b, a, x, axis=0)


def rotation_axis(gyro, fs):
    """Unit main rotation axis, signed so the largest peaks (forward swing) are positive."""
    b, a = butter(4, [0.5 / (fs / 2), 3.0 / (fs / 2)], "band")
    gb = filtfilt(b, a, gyro, axis=0)
    act = np.linalg.norm(gb, axis=1) > 30
    sel = gb[act] if act.sum() > 10 * fs else gb
    w, v = np.linalg.eigh(np.cov(sel.T))
    vec = v[:, -1]
    x = gyro @ vec
    if np.percentile(x, 99.5) < -np.percentile(x, 0.5):
        vec = -vec
    return vec


def calibration_gravity(t, gyro, acc, fs, min_still_s=3.0):
    """Gravity direction (board frame) and gyro bias during the first still period
    (the standing calibration). Returns (unit vector, gyro bias or None, calibrated?)."""
    gn = np.linalg.norm(gyro, axis=1)
    an = np.linalg.norm(acc, axis=1)
    still = (gn < 10) & (np.abs(an - 1) < 0.06)
    n = int(min_still_s * fs)
    run = 0
    for i, s in enumerate(still):
        run = run + 1 if s else 0
        if run >= n:
            g = acc[i - n + 1:i + 1].mean(axis=0)
            return g / np.linalg.norm(g), gyro[i - n + 1:i + 1].mean(axis=0), True
    g = np.median(_lp(acc, 0.3, fs, 2), axis=0)
    return g / np.linalg.norm(g), None, False


def segment_angle(gyro, acc, fs, axis, g0, bias=None):
    """Sagittal segment angle (deg, forward positive, 0 = calibration posture)."""
    u = g0 - (g0 @ axis) * axis
    u /= np.linalg.norm(u)
    v = np.cross(axis, u)
    gl = _lp(acc, 1.0, fs, 2)
    th_acc = -np.degrees(np.arctan2(gl @ v, gl @ u))
    th_acc = np.degrees(np.unwrap(np.radians(th_acc)))
    w = (gyro - bias) @ axis if bias is not None else gyro @ axis
    dt = 1.0 / fs
    tau = COMP_TAU_CAL_S if bias is not None else COMP_TAU_S
    alpha = tau / (tau + dt)
    x = alpha * w * dt + (1 - alpha) * th_acc
    zi = [alpha * th_acc[0]]
    th, _ = lfilter([1.0], [1.0, -alpha], x, zi=zi)
    return th, w


class Seg:
    """One node prepared for chunk processing."""

    def __init__(self, node):
        self.node = node
        self.loc = node.location
        self.side = node.location[0] if node.location[:2] in ("L-", "R-") else None
        self.part = node.location[2:] if self.side else node.location
        self.fs = node.fs
        self.axis = rotation_axis(node.gyro, node.fs)
        self.g0, self.bias, self.calibrated = calibration_gravity(node.t, node.gyro, node.acc, node.fs)
        self.amag = np.linalg.norm(node.acc, axis=1)
        self.t = node.t
        self._angles()

    def _angles(self):
        self.theta, self.w = segment_angle(self.node.gyro, self.node.acc, self.fs, self.axis, self.g0, self.bias)
        self.w8 = _lp(self.w, 8, self.fs)

    def flip(self):
        self.axis = -self.axis
        self._angles()


def check_labels(segs):
    """If a leg's 'thigh' rotates faster than its 'calf' while moving, the two labels were
    swapped (the calf swings ~2-3x faster in running and walking): swap them back.
    Returns the sides that were corrected."""
    by = {s.loc: s for s in segs}
    fixed = []
    for side in SIDES:
        th, sh = by.get(f"{side}-thigh"), by.get(f"{side}-shank")
        if th is None or sh is None:
            continue
        p_th = np.percentile(np.abs(th.w8), 99)
        p_sh = np.percentile(np.abs(sh.w8), 99)
        if p_th > 1.2 * p_sh:
            for seg, new in ((th, f"{side}-shank"), (sh, f"{side}-thigh")):
                seg.loc = seg.node.location = new
                seg.part = new[2:]
            fixed.append(side)
    return fixed


def align_signs(segs):
    """Pick each leg's thigh/calf rotation directions from anatomy: from the standing
    calibration (knee straight = 0), the knee bends but barely hyperextends. Of the four
    direction combinations, only the right one keeps knee angle mostly >= 0 while moving.
    Thigh-only setups keep the peak rule from rotation_axis."""
    by = {s.loc: s for s in segs}
    for side in SIDES:
        th = by.get(f"{side}-thigh")
        sh = by.get(f"{side}-shank") or by.get(f"{side}-calf")
        if th is None or sh is None:
            continue
        thS = np.interp(th.t, sh.t, sh.theta)
        moving = np.abs(th.w) > 30
        if moving.sum() < 5 * th.fs:
            continue
        best, score = (1, 1), -1.0
        for st in (1, -1):
            for ss in (1, -1):
                k = (st * th.theta - ss * thS)[moving]
                sc = float(np.mean(k >= -10)) + 1e-3 * float(np.mean(k))
                if sc > score:
                    best, score = (st, ss), sc
        if best[0] < 0:
            th.flip()
        if best[1] < 0:
            sh.flip()


def _strides(t, w8, fs, t0, t1):
    i0, i1 = np.searchsorted(t, [t0, t1])
    if i1 - i0 < 10 * fs:
        return []
    pk, _ = find_peaks(w8[i0:i1], distance=int(0.45 * fs), height=60, prominence=80)
    pk = pk + i0
    out = []
    for p, q in zip(pk[:-1], pk[1:]):
        T = t[q] - t[p]
        if 0.45 < T < 1.6:
            out.append((p, q, T))
    keep = []
    for i, (p, q, T) in enumerate(out):
        nb = [x for x in out[max(0, i - 2):i + 3] if abs(t[x[0]] - t[p]) < 4]
        Ts = np.array([x[2] for x in nb])
        keep.append(len(nb) >= 4 and np.std(Ts) / np.mean(Ts) < 0.15)
    return [s for s, k in zip(out, keep) if k]


def _si(a, b):
    """Symmetry index (left - right) / mean, %."""
    if a is None or b is None:
        return None
    m = (a + b) / 2
    return round(100 * (a - b) / m, 1) if m else None


def _phase_offset(ev_r, ev_l):
    ph = []
    for tl in ev_l:
        j = np.searchsorted(ev_r, tl)
        if 0 < j < len(ev_r):
            T = ev_r[j] - ev_r[j - 1]
            if T > 0:
                ph.append((tl - ev_r[j - 1]) / T)
    return round(float((np.median(ph) - 0.5) * 100), 1) if len(ph) >= 10 else None


def _med(xs, nd=1):
    xs = [x for x in xs if x is not None and not (isinstance(x, float) and math.isnan(x))]
    return round(float(np.median(xs)), nd) if xs else None


def _resample(y, p, q):
    return np.interp(np.linspace(0, q - p, 101), np.arange(q - p + 1), y[p:q + 1])


# ---------------------------------------------------------------- chunk
def process_chunk(segs, t0, t1, synced=True):
    """Summary of one chunk [t0, t1). segs: list of Seg. Returns a small dict."""
    by = {s.loc: s for s in segs}
    out = {"t0": t0, "nodes": {}, "sides": {}, "pairs": {}}
    events = {}
    for side in SIDES:
        ref = by.get(f"{side}-shank") or by.get(f"{side}-calf") or by.get(f"{side}-thigh")
        if ref is None:
            continue
        thigh = by.get(f"{side}-thigh")
        shank = by.get(f"{side}-shank") or by.get(f"{side}-calf")
        st = _strides(ref.t, ref.w8, ref.fs, t0, t1)
        if len(st) < 10:
            continue
        T = np.array([s[2] for s in st])
        if np.median(120.0 / T) >= RUN_MIN_SPM:          # a running minute: drop walking strides at stops
            st = [s for s in st if 120.0 / s[2] >= RUN_MIN_SPM]
            if len(st) < 10:
                continue
            T = np.array([s[2] for s in st])
        cad = 120.0 / np.mean(T)
        events[side] = ref.t[[s[0] for s in st]]
        side_out = {"strides": len(st), "cadence": round(float(cad), 1),
                    "stride_cv": round(float(100 * T.std() / T.mean()), 2),
                    "activity": "run" if cad >= RUN_MIN_SPM else ("walk" if cad >= WALK_MIN_SPM else None)}
        # per-stride table (kept in the private summaries, e.g. for hills vs flats):
        # [start time, stride s, thigh swing, calf swing, knee range, knee peak flexion]
        rows = [[round(float(ref.t[p]), 3), round(float(Tq), 4), None, None, None, None] for p, q, Tq in st]
        # per-segment stride metrics, on each segment's own samples between the ref events
        for seg in (thigh, shank):
            if seg is None:
                continue
            col = 2 if seg is thigh else 3
            roms, pks, imps, prof = [], [], [], []
            for i, (p, q, _) in enumerate(st):
                a, b = np.searchsorted(seg.t, [ref.t[p], ref.t[q]])
                if b - a < 10:
                    continue
                rows[i][col] = round(float(np.ptp(seg.theta[a:b])), 1)
                roms.append(float(np.ptp(seg.theta[a:b])))
                pks.append(float(np.max(seg.w8[a:b])))
                imps.append(float(np.max(seg.amag[a:b])))
                prof.append(_resample(seg.w8, a, b))
            out["nodes"][seg.loc] = {"swing_deg": _med(roms), "peak_dps": _med(pks, 0), "impact_g": _med(imps, 2),
                                     "cadence": side_out["cadence"], "stride_cv": side_out["stride_cv"],
                                     "profile": np.mean(prof, axis=0) if prof else None, "n": len(roms)}
        # knee angle = thigh - shank, on the thigh's time base
        if thigh is not None and shank is not None and synced:
            ranges, peaks, mins, kprof = [], [], [], []
            for i, (p, q, _) in enumerate(st):
                a, b = np.searchsorted(thigh.t, [ref.t[p], ref.t[q]])
                if b - a < 10:
                    continue
                tt = thigh.t[a:b + 1]
                knee = thigh.theta[a:b + 1] - np.interp(tt, shank.t, shank.theta)
                rows[i][4] = round(float(np.ptp(knee)), 1)
                rows[i][5] = round(float(np.max(knee)), 1)
                ranges.append(float(np.ptp(knee)))
                peaks.append(float(np.max(knee)))
                mins.append(float(np.min(knee)))
                kprof.append(np.interp(np.linspace(0, len(knee) - 1, 101), np.arange(len(knee)), knee))
            side_out["knee"] = {"range_deg": _med(ranges), "peak_flex_deg": _med(peaks), "min_flex_deg": _med(mins),
                                "profile": np.mean(kprof, axis=0) if kprof else None}
        side_out["stride_rows"] = rows
        out["sides"][side] = side_out
    # symmetry
    if "L" in out["sides"] and "R" in out["sides"]:
        L, R = out["sides"]["L"], out["sides"]["R"]
        for part in ("thigh", "shank"):
            a, b = out["nodes"].get(f"L-{part}"), out["nodes"].get(f"R-{part}")
            if a and b:
                out["pairs"][f"{part}_swing"] = _si(a["swing_deg"], b["swing_deg"])
                out["pairs"][f"{part}_impact"] = _si(a["impact_g"], b["impact_g"])
        if "knee" in L and "knee" in R:
            out["pairs"]["knee_range"] = _si(L["knee"]["range_deg"], R["knee"]["range_deg"])
            out["pairs"]["knee_peak"] = _si(L["knee"]["peak_flex_deg"], R["knee"]["peak_flex_deg"])
        if synced:
            out["pairs"]["timing"] = _phase_offset(events["R"], events["L"])
    return out


# ---------------------------------------------------------------- whole run -> website JSON
SYM_SERIES = [
    ("thigh_swing", "Thigh swing range"),
    ("shank_swing", "Calf swing range"),
    ("knee_range", "Knee range of motion"),
    ("knee_peak", "Peak knee flexion"),
    ("timing", "Step timing offset"),
]


def process_run(run_id, nodes, start=None, synced=True, title=None, chunk_starts=None):
    nodes = [n for n in nodes if n is not None and len(n.t) > 0]
    segs = [Seg(n) for n in nodes]
    relabeled = check_labels(segs)
    align_signs(segs)
    t0 = start if start is not None else min(n.t[0] for n in nodes)
    t_end = max(n.t[-1] for n in nodes)
    if chunk_starts is None:
        chunk_starts = [t0 + k * CHUNK_S for k in range(int(math.ceil((t_end - t0) / CHUNK_S)))]
    chunks = [process_chunk(segs, c, c + CHUNK_S, synced) for c in chunk_starts]
    minutes = [int(round((c - t0) / 60)) for c in chunk_starts]

    activity = []
    for ch in chunks:
        acts = [s["activity"] for s in ch["sides"].values() if s.get("activity")]
        activity.append("run" if "run" in acts else ("walk" if acts else None))
    running = any(a == "run" for a in activity)
    main = "run" if running else "walk"
    use = [a == main for a in activity]
    cad = [_med([s["cadence"] for s in ch["sides"].values() if s.get("activity") == main]) if u else None
           for ch, u in zip(chunks, use)]

    node_out = []
    for s in segs:
        ser = {k: [] for k in ("swing_deg", "peak_dps", "impact_g", "stride_cv")}
        profs = []
        for ch, u in zip(chunks, use):
            d = ch["nodes"].get(s.loc) if u else None
            for k in ser:
                ser[k].append(d[k] if d else None)
            if d and d["profile"] is not None:
                profs.append(d["profile"])
        q = max(1, len(profs) // 5)
        node_out.append({
            "location": s.loc, "name": s.node.name, "fs_hz": round(s.fs, 2),
            "sync_ms": round(s.node.sync_ms, 1) if synced else None, "calibrated": s.calibrated,
            "coverage_pct": round(100 * sum(1 for x in ser["swing_deg"] if x is not None) / max(1, len(chunks)), 1),
            "battery_v": [round(s.node.battery_v[0][1], 2), round(s.node.battery_v[-1][1], 2)] if s.node.battery_v else None,
            **ser,
            "profile": {"early": np.round(np.mean(profs[:q], axis=0), 1).tolist(),
                        "late": np.round(np.mean(profs[-q:], axis=0), 1).tolist()} if len(profs) >= 2 else {},
        })

    knees = []
    for side in SIDES:
        rng, pk, mn, profs = [], [], [], []
        for ch, u in zip(chunks, use):
            k = ch["sides"].get(side, {}).get("knee") if u else None
            rng.append(k["range_deg"] if k else None)
            pk.append(k["peak_flex_deg"] if k else None)
            mn.append(k["min_flex_deg"] if k else None)
            if k and k["profile"] is not None:
                profs.append(k["profile"])
        if any(x is not None for x in rng):
            q = max(1, len(profs) // 5)
            cal = all(s.calibrated for s in segs if s.side == side)
            knees.append({"side": side, "range_deg": rng, "peak_flex_deg": pk, "min_flex_deg": mn, "calibrated": cal,
                          "profile": {"early": np.round(np.mean(profs[:q], axis=0), 1).tolist(),
                                      "late": np.round(np.mean(profs[-q:], axis=0), 1).tolist()} if len(profs) >= 2 else {}})

    sym = []
    for key, label in SYM_SERIES:
        vals = [ch["pairs"].get(key) if u else None for ch, u in zip(chunks, use)]
        if any(v is not None for v in vals):
            sym.append({"key": key, "label": label, "values": vals})

    # legacy-compatible pairs list (thigh first)
    pairs = []
    for part in ("thigh", "shank"):
        sw = next((x["values"] for x in sym if x["key"] == f"{part}_swing"), None)
        if sw:
            pairs.append({"segment": part, "swing_asym_pct": sw,
                          "timing_offset_pct": next((x["values"] for x in sym if x["key"] == "timing"), [None] * len(chunks))})

    def change(xs):
        xs = [x for x in xs if x is not None]
        if len(xs) < 5:
            return None
        q = max(1, len(xs) // 5)
        a, b = np.mean(xs[:q]), np.mean(xs[-q:])
        return round(float(100 * (b - a) / a), 1) if a else None

    def sym_med(key):
        v = next((x["values"] for x in sym if x["key"] == key), None)
        return _med(v) if v else None

    date = datetime.fromtimestamp(t0).strftime("%Y-%m-%d")
    summary = {
        "duration_min": round((t_end - t0) / 60, 1),
        "moving_min": int(sum(1 for a in activity if a)),
        "running_min": int(sum(1 for a in activity if a == "run")),
        "activity": main,
        "cadence_spm": _med([c for c, u in zip(cad, use) if u]),
        "swing_asym_pct": sym_med("thigh_swing"),
        "timing_offset_pct": sym_med("timing"),
        "knee_asym_pct": sym_med("knee_range"),
        "knee_range_deg": {k["side"]: _med(k["range_deg"]) for k in knees},
        "swing_change_pct": {n["location"]: change(n["swing_deg"]) for n in node_out},
        "knee_change_pct": {k["side"]: change(k["range_deg"]) for k in knees},
    }
    detail = {"id": run_id, "title": title, "date": date, "synced": synced, "relabeled_sides": relabeled, "minutes": minutes,
              "activity": activity, "cadence_spm": cad, "nodes": node_out, "knees": knees,
              "symmetry": sym, "pairs": pairs, "summary": summary}
    index_entry = {"id": run_id, "title": title, "date": date, "locations": [s.loc for s in segs], "synced": synced, **summary}
    return index_entry, detail, chunks


def chunk_record(ch):
    """Compact JSON-safe chunk summary for private storage (what replaces the raw data)."""
    def clean(o):
        if isinstance(o, np.ndarray):
            return np.round(o, 1).tolist()
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, (np.floating,)):
            return float(o)
        return o
    return clean(ch)

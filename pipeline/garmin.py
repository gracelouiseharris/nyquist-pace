"""garmin.py — read Garmin .fit files and line them up with IMU runs, minute by minute.

Publishes per-minute pace, heart rate, elevation, Garmin cadence and running dynamics
(ground-contact balance, vertical oscillation, step length) when the watch records them.
GPS positions are never read.
"""
import io
import zipfile

import numpy as np

M_PER_MILE = 1609.344


def fit_bytes(data: bytes) -> bytes:
    """Garmin's 'original' download is a .zip holding the .fit; accept either."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".fit"))
            return z.read(name)
    return data


def read_fit(data: bytes) -> dict:
    import fitdecode
    raw = fit_bytes(data)
    rec = {k: [] for k in ("t", "hr", "speed", "alt", "dist", "cad", "gct_bal", "gct", "vo", "step", "lat", "lon")}
    sport = None
    with fitdecode.FitReader(io.BytesIO(raw)) as fit:
        for fr in fit:
            if fr.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            if fr.name == "session" and sport is None:
                sport = fr.get_value("sport", fallback=None)
            if fr.name != "record":
                continue
            ts = fr.get_value("timestamp", fallback=None)
            if ts is None:
                continue

            def v(*names):
                for n in names:
                    x = fr.get_value(n, fallback=None)
                    if x is not None:
                        return float(x)
                return np.nan
            rec["t"].append(ts.timestamp())
            rec["hr"].append(v("heart_rate"))
            rec["speed"].append(v("enhanced_speed", "speed"))
            rec["alt"].append(v("enhanced_altitude", "altitude"))
            rec["dist"].append(v("distance"))
            c, fc = v("cadence"), v("fractional_cadence")
            rec["cad"].append(2 * (c + (0 if np.isnan(fc) else fc)) if not np.isnan(c) else np.nan)
            rec["gct_bal"].append(v("stance_time_balance"))
            rec["gct"].append(v("stance_time"))
            rec["vo"].append(v("vertical_oscillation"))
            rec["step"].append(v("step_length"))
            # GPS positions: kept in memory for private analysis only, never published
            la, lo = v("position_lat"), v("position_long")
            rec["lat"].append(la * 180 / 2**31 if abs(la) > 180 else la)
            rec["lon"].append(lo * 180 / 2**31 if abs(lo) > 180 else lo)
    out = {k: np.array(x, dtype=float) for k, x in rec.items()}
    o = np.argsort(out["t"])
    out = {k: x[o] for k, x in out.items()}
    out["sport"] = str(sport) if sport is not None else None
    out["start"] = float(out["t"][0]) if len(out["t"]) else None
    out["end"] = float(out["t"][-1]) if len(out["t"]) else None
    return out


def overlap(fit, t0, t1):
    if fit.get("start") is None:
        return 0.0
    return max(0.0, min(fit["end"], t1) - max(fit["start"], t0))


def best_match(fits, t0, t1, min_overlap_s=120):
    """The .fit whose recording overlaps [t0, t1] the most."""
    best, bo = None, 0.0
    for f in fits:
        o = overlap(f, t0, t1)
        if o > bo:
            best, bo = f, o
    return best if bo >= min_overlap_s else None


def _nanmean(x):
    x = x[~np.isnan(x)]
    return float(np.mean(x)) if len(x) else None


def per_minute(fit, chunk_starts, chunk_s=60.0):
    """Per-chunk Garmin series aligned to the IMU chunks (same absolute start times)."""
    t = fit["t"]
    alt = fit["alt"]
    if np.isfinite(alt).sum() > 10:                      # smooth altitude before summing gains
        good = np.isfinite(alt)
        alt = np.interp(t, t[good], alt[good])
        k = 15
        alt = np.convolve(np.pad(alt, k, mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), mode="valid")
    keys = ("pace_s_per_mi", "speed_mps", "hr_bpm", "elev_m", "elev_gain_m", "garmin_cadence_spm",
            "gct_balance_left_pct", "gct_ms", "vertical_osc_mm", "step_length_mm")
    out = {k: [] for k in keys}
    for c in chunk_starts:
        m = (t >= c) & (t < c + chunk_s)
        if m.sum() < 10:
            for k in keys:
                out[k].append(None)
            continue
        d = fit["dist"][m]
        if np.isfinite(d).sum() >= 2:
            dd = d[np.isfinite(d)]
            tt = t[m][np.isfinite(d)]
            spd = (dd[-1] - dd[0]) / max(1.0, tt[-1] - tt[0])
        else:
            spd = _nanmean(fit["speed"][m]) or 0.0
        out["speed_mps"].append(round(spd, 3))
        out["pace_s_per_mi"].append(round(M_PER_MILE / spd, 1) if spd > 0.5 else None)
        hr = _nanmean(fit["hr"][m])
        out["hr_bpm"].append(round(hr, 1) if hr else None)
        a = alt[m]
        out["elev_m"].append(round(float(np.mean(a)), 1) if np.isfinite(a).all() else None)
        out["elev_gain_m"].append(round(float(np.sum(np.clip(np.diff(a), 0, None))), 1) if np.isfinite(a).all() else None)
        for k, src, nd in (("garmin_cadence_spm", "cad", 1), ("gct_balance_left_pct", "gct_bal", 2),
                           ("gct_ms", "gct", 0), ("vertical_osc_mm", "vo", 1), ("step_length_mm", "step", 0)):
            x = _nanmean(fit[src][m])
            out[k].append(round(x, nd) if x is not None else None)
    # drop series the watch didn't record
    return {k: v for k, v in out.items() if any(x is not None for x in v)}


def summary(fit, series, use=None):
    """Run totals from the .fit, over the IMU run's time span."""
    def med(key):
        xs = series.get(key) or []
        xs = [x for x, u in zip(xs, use or [True] * len(xs)) if x is not None and u]
        return round(float(np.median(xs)), 1) if xs else None
    gain = sum(x for x in series.get("elev_gain_m", []) if x)
    dist = None
    d = fit["dist"][np.isfinite(fit["dist"])]
    if len(d) >= 2:
        dist = round((d[-1] - d[0]) / M_PER_MILE, 2)
    return {"distance_mi": dist, "pace_s_per_mi": med("pace_s_per_mi"), "hr_bpm": med("hr_bpm"),
            "elev_gain_ft": round(gain * 3.28084) if series.get("elev_gain_m") else None,
            "gct_balance_left_pct": med("gct_balance_left_pct")}


def attach(detail, entry, fit, chunk_starts, chunk_list=None, offset=0.0):
    """Add Garmin series, totals and (with chunk summaries) hills vs flats to a run's
    website JSON, in place. offset maps IMU time to watch time (0 for phone runs)."""
    series = per_minute(fit, chunk_starts)
    use = [a is not None for a in detail.get("activity", [None] * len(chunk_starts))]
    s = summary(fit, series, use)
    detail["garmin"] = series
    detail["summary"]["garmin"] = s
    entry["garmin"] = s
    if chunk_list is not None:
        import hills
        main = detail["summary"].get("activity", "run")
        use_main = [a == main for a in detail.get("activity", [])]
        h = hills.analyse(chunk_list, use_main, fit, offset=offset, synced=detail.get("synced", True))
        if h:
            detail["hills"] = h
    return detail, entry


def align_offset(imu_cadence, imu_starts, fit, search=(-3600, 3600)):
    """For runs recorded without a clock (the first logger): find the time offset that
    makes the IMU's per-window cadence (and its stops) line up with the watch.
    imu_starts are seconds on the IMU's own clock; returns offset so that
    absolute time = imu_time + offset."""
    t = fit["t"]
    cad = fit["cad"]
    spd = fit["speed"]
    valid = [(s, c) for s, c in zip(imu_starts, imu_cadence)]
    lo = fit["start"] - min(imu_starts) + search[0]
    hi = fit["end"] - max(imu_starts) + search[1]

    def score(off):
        err, n = 0.0, 0
        for s, c in valid:
            m = (t >= s + off) & (t < s + off + 60)
            if m.sum() < 20:
                continue
            gc = _nanmean(cad[m])
            gs = _nanmean(spd[m]) or 0.0
            moving_g = gs > 1.5 and gc is not None and gc > 140
            if c is None:
                err += 15.0 if moving_g else 0.0       # IMU says stopped/walking
            else:
                err += min(abs(c - gc), 30.0) if gc is not None else 30.0
            n += 1
        return err / n if n >= max(5, len(valid) // 2) else np.inf

    coarse = np.arange(lo, hi, 10.0)
    sc = [score(o) for o in coarse]
    o0 = coarse[int(np.argmin(sc))]
    fine = np.arange(o0 - 15, o0 + 15, 1.0)
    sf = [score(o) for o in fine]
    return float(fine[int(np.argmin(sf))]), float(np.min(sf))

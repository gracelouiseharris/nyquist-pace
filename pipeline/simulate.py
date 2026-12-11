"""simulate.py — build a fake phone run from real logger CSV data to test the pipeline.

Two nodes with different crystal rates, BLE latency, a 3-minute dropout with backfill,
and duplicate records. Node L is node R mirrored and delayed by 0.55 stride, so the
pipeline should report a timing offset of about +5 %.

    python simulate.py first_leg.csv ./raw_sim
"""
import json
import struct
import sys
import zlib
from pathlib import Path

import numpy as np
import pandas as pd

from rlog import ENTRY_DT, SPR

EPOCH = 1_764_500_000.0
rng = np.random.default_rng(1)


def header(name, loc, start):
    h = b"RLOG" + struct.pack("<HHd", 1, 64, start) + name.encode().ljust(16, b"\0") + loc.encode().ljust(16, b"\0")
    return h.ljust(64, b"\0")


def make_node(src_t, src, fs, delay, mirror, dur, drop=None, dups=30):
    n = int(dur * fs) // SPR * SPR
    tau = np.arange(n) / fs                              # physical time of each sample
    vals = np.stack([np.interp(tau - delay, src_t, src[:, c]) for c in range(6)], 1)
    if mirror:
        vals[:, :3] *= -1
    raw = np.round(vals / np.array([0.070] * 3 + [0.000488] * 3)).clip(-32768, 32767).astype("<i2")
    recs = np.zeros(n // SPR, dtype=ENTRY_DT)
    recs["first"] = np.arange(0, n, SPR)
    recs["session"] = 3
    recs["batt"] = 200
    recs["s"] = raw.reshape(-1, SPR, 6)
    t_last = tau[SPR - 1::SPR]
    lat = 0.012 + rng.exponential(0.02, len(recs))
    arrive = t_last + lat
    if drop:                                              # out of range: arrive on reconnect, fast
        a, b = drop
        m = (t_last > a) & (t_last < b)
        arrive[m] = b + np.arange(m.sum()) * 0.004
    recs["t"] = EPOCH + arrive
    out = recs[np.argsort(recs["t"], kind="stable")]
    if dups:                                              # app relaunch rewrites a few records
        k = len(out) // 2
        out = np.concatenate([out[:k], out[k - dups:k], out[k:]])
    return out


def main():
    src_csv, outdir = sys.argv[1], Path(sys.argv[2])
    df = pd.read_csv(src_csv)
    cols = ["gx_dps", "gy_dps", "gz_dps", "ax_g", "ay_g", "az_g"]
    run = [w for w in df.window.unique() if df[df.window == w].gz_dps.std() > 100][:20]
    src = np.concatenate([df[df.window == w][cols].values[50:-50] for w in run])
    src_t = np.arange(len(src)) / 100.0
    dur = src_t[-1] - 2
    T = 60 / 90.5                                         # ~181 spm -> stride period
    d = outdir / "20261130-070000"
    d.mkdir(parents=True, exist_ok=True)
    a = make_node(src_t, src, 103.62, 0.0, False, dur, drop=(600, 780))
    b = make_node(src_t, src, 104.31, 0.55 * T, True, dur)
    (d / "IMU-AAAA.rlog.z").write_bytes(
        zlib.compress(header("IMU-AAAA", "R-thigh", EPOCH) + a.tobytes(), 9)[2:-4])  # raw deflate like iOS
    (d / "IMU-BBBB.rlog").write_bytes(header("IMU-BBBB", "L-thigh", EPOCH) + b.tobytes())
    (d / "run.json").write_text(json.dumps({
        "id": d.name, "start": EPOCH, "end": EPOCH + dur, "uploaded": True,
        "nodes": [{"name": "IMU-AAAA", "location": "R-thigh", "file": "IMU-AAAA.rlog", "records": len(a)},
                  {"name": "IMU-BBBB", "location": "L-thigh", "file": "IMU-BBBB.rlog", "records": len(b)}]}))
    print("wrote", d, "minutes:", round(dur / 60, 1))


if __name__ == "__main__":
    main()

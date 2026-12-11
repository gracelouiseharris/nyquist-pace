"""rlog.py — read phone run files (.rlog or .rlog.z) and put every node on one clock.

File: 64-byte header, then 136-byte entries = f64 phone time + 128-byte node record
Record: u32 firstSample, u16 session, u8 flags, u8 batt, i16[10][6] (gx gy gz ax ay az)
"""
import struct
import zlib
from dataclasses import dataclass, field

import numpy as np

GYRO_DPS = 0.070       # dps per LSB at +-2000 dps
ACC_G = 0.000488       # g per LSB at +-16 g
NOMINAL_FS = 104.0
SPR = 10               # samples per record
HEADER = 64
ENTRY = 136

ENTRY_DT = np.dtype([("t", "<f8"), ("first", "<u4"), ("session", "<u2"), ("flags", "u1"),
                     ("batt", "u1"), ("s", "<i2", (SPR, 6))])
assert ENTRY_DT.itemsize == ENTRY


@dataclass
class NodeStream:
    name: str
    location: str
    t: np.ndarray            # unix seconds on the phone clock, one per sample
    gyro: np.ndarray         # N x 3, deg/s
    acc: np.ndarray          # N x 3, g
    fs: float                # estimated true sample rate (Hz)
    sync_ms: float           # spread of the clock fit (lower-envelope residual), ms
    battery_v: list = field(default_factory=list)   # [(t, volts)]
    sessions: int = 1
    gaps: int = 0


def read_file(path_or_bytes):
    raw = path_or_bytes if isinstance(path_or_bytes, (bytes, bytearray)) else open(path_or_bytes, "rb").read()
    if raw[:4] != b"RLOG":
        raw = zlib.decompress(raw, -15)          # iOS NSData .zlib = raw DEFLATE
    if raw[:4] != b"RLOG":
        raise ValueError("not an RLOG file")
    _ver, hlen = struct.unpack_from("<HH", raw, 4)
    run_start = struct.unpack_from("<d", raw, 8)[0]
    name = raw[16:32].split(b"\0")[0].decode(errors="replace")
    loc = raw[32:48].split(b"\0")[0].decode(errors="replace")
    n = (len(raw) - hlen) // ENTRY
    entries = np.frombuffer(raw, dtype=ENTRY_DT, count=n, offset=hlen)
    return {"name": name, "location": loc, "run_start": run_start, "entries": entries}


def _lower_hull(x, y):
    h = []
    for p in zip(x, y):
        while len(h) >= 2 and (h[-1][0] - h[-2][0]) * (p[1] - h[-2][1]) - (h[-1][1] - h[-2][1]) * (p[0] - h[-2][0]) <= 0:
            h.pop()
        h.append(p)
    return np.array(h)


def fit_clock(first, t, nominal_fs=NOMINAL_FS, tol=0.03):
    """Map node sample index -> phone time.

    Records sent live arrive a few ms to ~100 ms after their last sample; records
    backfilled after a dropout (or the pre-Start data pulled in at Start) arrive late.
    Arrival can never be earlier than the true time, so the true line is a support
    line under all points: take the lower convex hull, use the length-weighted median
    slope of hull edges that look like a real clock (within +-3 % of nominal), and
    place the line under the earliest arrivals.
    Returns (seconds per sample, offset, 90th-percentile live latency spread in ms).
    """
    idx = first.astype(np.float64) + (SPR - 1)        # record is sent after its last sample
    o = np.argsort(idx)
    x, y = idx[o], t[o]
    H = _lower_hull(x, y)
    slope = 1.0 / nominal_fs
    if len(H) >= 2:
        sl = np.diff(H[:, 1]) / np.diff(H[:, 0])
        w = np.diff(H[:, 0])
        ok = np.abs(sl * nominal_fs - 1) < tol
        if ok.any():
            s_, w_ = sl[ok], w[ok]
            k = np.argsort(s_)
            cw = np.cumsum(w_[k])
            slope = float(s_[k][np.searchsorted(cw, cw[-1] / 2)])
    r = y - slope * x
    off = float(np.min(r))
    lat = r - off
    live = lat < 1.0
    spread_ms = float(np.percentile(lat[live], 90) * 1000) if live.any() else 0.0
    return slope, off, spread_ms


def load_node(path_or_bytes, location_override=None):
    f = read_file(path_or_bytes)
    e = f["entries"]
    if len(e) == 0:
        return None
    ts, gs, accs, batt = [], [], [], []
    rates, spreads, gaps = [], [], 0
    sessions = np.unique(e["session"])
    for s in sessions:
        es = e[e["session"] == s]
        # dedupe (resends after reconnect / app relaunch) and sort
        _, keep = np.unique(es["first"], return_index=True)
        es = es[keep]
        if len(es) < 5:
            continue
        slope, off, spread = fit_clock(es["first"], es["t"])
        rates.append(1.0 / slope)
        spreads.append(spread)
        gaps += int(np.sum(np.diff(es["first"].astype(np.int64)) != SPR))
        smp = (es["first"][:, None].astype(np.float64) + np.arange(SPR)[None, :]).ravel()
        ts.append(off + slope * smp)
        s6 = es["s"].reshape(-1, 6).astype(np.float64)
        gs.append(s6[:, :3] * GYRO_DPS)
        accs.append(s6[:, 3:] * ACC_G)
        bv = es["batt"].astype(float) * 0.01 + 2.0
        bt = off + slope * es["first"].astype(float)
        stride = max(1, len(es) // 50)
        batt += [(float(a), float(b)) for a, b in zip(bt[::stride], bv[::stride]) if b > 2.0]
    if not ts:
        return None
    t = np.concatenate(ts)
    order = np.argsort(t)
    return NodeStream(
        name=f["name"], location=location_override or f["location"],
        t=t[order], gyro=np.concatenate(gs)[order], acc=np.concatenate(accs)[order],
        fs=float(np.median(rates)), sync_ms=float(np.median(spreads)),
        battery_v=batt, sessions=len(sessions), gaps=gaps,
    )

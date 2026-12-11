"""import_legacy.py — publish a run recorded with the first (windowed, unsynced) logger.

    python import_legacy.py first_leg.csv:R-thigh second_leg.csv:L-thigh \
        --id 2026-11-long --date 2026-11-29 --title "4-hour long run" --out site_data

The logger recorded 60 s every 10 min and the two boards had no shared clock, so the
run gets one point per 10 min and no left/right timing metric.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import chunks
from process import write_outputs
from rlog import NodeStream


def load_csv(path, loc):
    df = pd.read_csv(path)
    t = df.t_ms.values / 1000.0
    return NodeStream(name=Path(path).stem, location=loc, t=t,
                      gyro=df[["gx_dps", "gy_dps", "gz_dps"]].values,
                      acc=df[["ax_g", "ay_g", "az_g"]].values, fs=100.0, sync_ms=0.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", help="csv:location")
    ap.add_argument("--id", required=True)
    ap.add_argument("--date", required=True, help="YYYY-MM-DD (or YYYY-MM)")
    ap.add_argument("--title", default=None)
    ap.add_argument("--out", type=Path, default=Path("site_data"))
    ap.add_argument("--fit", type=Path, help="the run's Garmin .fit/.zip; time-aligned automatically from cadence and stops")
    a = ap.parse_args()
    nodes = [load_csv(*f.rsplit(":", 1)) for f in a.files]
    # one chunk per recording window: window starts are where the time jumps
    starts = set()
    for nd in nodes:
        first = nd.t[np.r_[0, np.where(np.diff(nd.t) > 5)[0] + 1]]
        starts |= {float(np.floor(x / 60) * 60) for x in first}
    starts = sorted(starts)
    entry, detail, chs = chunks.process_run(a.id, nodes, start=0.0, synced=False, title=a.title, chunk_starts=starts)
    for n in detail["nodes"]:
        n["coverage_pct"] = None
    if a.fit:
        import garmin
        f = garmin.read_fit(a.fit.read_bytes())
        off, err = garmin.align_offset(detail["cadence_spm"], starts, f)
        print(f"aligned to the watch: offset {off:.0f} s, cadence mismatch {err:.1f} steps/min")
        garmin.attach(detail, entry, f, [s_ + off for s_ in starts], [chunks.chunk_record(c) for c in chs], offset=off)
    detail["date"] = entry["date"] = a.date
    detail["sampling"] = entry["sampling"] = "60 s every 10 min"
    entry["moving_min"] = detail["summary"]["moving_min"]
    a.out.mkdir(parents=True, exist_ok=True)
    existing = json.loads((a.out / "index.json").read_text()) if (a.out / "index.json").exists() else None
    write_outputs([(entry, detail)], a.out, existing)
    print(json.dumps(entry, indent=1))


if __name__ == "__main__":
    main()

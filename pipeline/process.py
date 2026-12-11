"""process.py — turn uploaded runs into the website's summary files.

Local folders:
    python process.py --raw ./raw --out ./site_data
        ./raw/<runId>/run.json + <node>.rlog(.z)   ->   ./site_data/index.json, runs/<id>.json

Supabase (downloads new runs from the private "raw" bucket, uploads to the public "site" bucket):
    export SUPABASE_URL=https://xxxx.supabase.co
    export SUPABASE_SERVICE_KEY=...        # secret key (sb_secret_...) or legacy service_role key; never in the app or site
    python process.py --supabase
    python process.py --push --out ./site_data     # upload local summaries (e.g. imported old runs)

Only per-minute metrics and averaged stride shapes are published. Raw data never leaves
the private bucket and your computer.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rlog  # noqa: E402
import chunks  # noqa: E402
import garmin  # noqa: E402


# ------------------------------------------------------------------ Garmin .fit files
def fit_start_from_name(name):
    """Files from garmin_sync are named <startGMT>_<id>.fit; other names return None."""
    try:
        return dt.datetime.strptime(name[:17], "%Y-%m-%dT%H%M%S").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


class FitSource:
    """Garmin .fit files from a folder and/or the private bucket, parsed only when a run
    starts within a day of them (or when the name has no start time)."""

    def __init__(self, folder=None, st=None, cache=None):
        self.items = []                                   # (name, start or None, loader)
        if folder and Path(folder).exists():
            for p in sorted(Path(folder).iterdir()):
                if p.suffix.lower() in (".fit", ".zip"):
                    self.items.append((p.name, fit_start_from_name(p.name), lambda p=p: p.read_bytes()))
        if st is not None:
            try:
                names = [f["name"] for f in st.list("raw", "_garmin/") if f["name"].lower().endswith((".fit", ".zip"))]
            except Exception:
                names = []
            for n in names:
                def load(n=n):
                    c = Path(cache) / "_garmin" / n if cache else None
                    if c and c.exists():
                        return c.read_bytes()
                    data = st.get("raw", f"_garmin/{n}")
                    if c:
                        c.parent.mkdir(parents=True, exist_ok=True)
                        c.write_bytes(data)
                    return data
                self.items.append((n, fit_start_from_name(n), load))
        self.parsed = {}

    def match(self, t0, t1):
        fits = []
        for name, start, load in self.items:
            if start is not None and not (t0 - 86400 < start < t1 + 3600):
                continue
            if name not in self.parsed:
                try:
                    self.parsed[name] = garmin.read_fit(load())
                except Exception as e:
                    print("could not read", name, e)
                    self.parsed[name] = {"start": None}
            fits.append(self.parsed[name])
        return garmin.best_match(fits, t0, t1)


def add_garmin(entry, detail, starts, fits, chunk_list=None):
    if fits is None or not starts:
        return False
    f = fits.match(starts[0], starts[-1] + chunks.CHUNK_S)
    if f is None:
        return False
    garmin.attach(detail, entry, f, starts, chunk_list)
    return True


def public_id(run_id):
    """Date plus a short hash, so the exact start time isn't in the public URL."""
    return f"{run_id[:8]}-{hashlib.sha1(run_id.encode()).hexdigest()[:4]}"


def process_folder(run_dir: Path, fits=None):
    meta = json.loads((run_dir / "run.json").read_text())
    nodes = []
    for n in meta["nodes"]:
        p = run_dir / n["file"]
        if not p.exists():
            p = run_dir / (n["file"] + ".z")
        if p.exists():
            nodes.append(rlog.load_node(str(p), location_override=n.get("location")))
    nodes = [n for n in nodes if n is not None]
    if not nodes:
        return None
    entry, detail, chs = chunks.process_run(public_id(meta["id"]), nodes, start=meta.get("start"))
    if add_garmin(entry, detail, [c["t0"] for c in chs], fits, [chunks.chunk_record(c) for c in chs]):
        print("  + Garmin data")
    # chunk summaries: everything needed later once the raw files are deleted (kept private)
    (run_dir / "chunks.json").write_text(json.dumps({"id": meta["id"], "chunk_s": chunks.CHUNK_S,
        "nodes": [{"location": n.location, "name": n.name, "fs": n.fs} for n in nodes],
        "chunks": [chunks.chunk_record(c) for c in chs]}, separators=(",", ":")))
    return entry, detail


def write_outputs(results, out: Path, existing_index=None):
    (out / "runs").mkdir(parents=True, exist_ok=True)
    index = {r["id"]: r for r in (existing_index or {}).get("runs", [])}
    for entry, detail in results:
        (out / "runs" / f"{entry['id']}.json").write_text(json.dumps(detail, separators=(",", ":")))
        index[entry["id"]] = entry
    runs = sorted(index.values(), key=lambda r: (r.get("date") or "", r["id"]), reverse=True)
    (out / "index.json").write_text(json.dumps({"runs": runs}, indent=1))
    return runs


# ------------------------------------------------------------------ Supabase storage REST
class Storage:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _req(self, method, path, body=None, ctype=None, extra=None):
        req = urllib.request.Request(f"{self.url}/storage/v1/{path}", data=body, method=method)
        # Legacy service_role keys are JWTs ("eyJ..."), sent as Bearer too.
        # New secret keys ("sb_secret_...") go only in the apikey header.
        if self.key.startswith("eyJ"):
            req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("apikey", self.key)
        if ctype:
            req.add_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()

    def list(self, bucket, prefix=""):
        body = json.dumps({"prefix": prefix, "limit": 1000, "offset": 0}).encode()
        return json.loads(self._req("POST", f"object/list/{bucket}", body, "application/json"))

    def get(self, bucket, path):
        return self._req("GET", f"object/{bucket}/{path}")

    def delete(self, bucket, paths):
        body = json.dumps({"prefixes": paths}).encode()
        return self._req("DELETE", f"object/{bucket}", body, "application/json")

    def put(self, bucket, path, data, ctype):
        return self._req("POST", f"object/{bucket}/{path}", data, ctype, {"x-upsert": "true",
                                                                         "Cache-Control": "max-age=60"})


def run_age_days(run_id):
    try:
        t = dt.datetime.strptime(run_id[:15], "%Y%m%d-%H%M%S")
    except ValueError:
        return 0.0
    return (dt.datetime.now() - t).total_seconds() / 86400


def prune_raw(st, retain_days):
    """Delete raw sensor files of processed runs older than retain_days, unless the run
    was recorded with "Keep raw data" on. run.json and chunks.json (the per-minute
    summaries) stay, so the run's metrics survive; only re-processing needs the raw."""
    freed = 0
    for folder in st.list("raw"):
        rid = folder["name"]
        if folder.get("id") is not None or run_age_days(rid) < retain_days:
            continue
        files = {f["name"]: f for f in st.list("raw", rid + "/")}
        if "chunks.json" not in files or "run.json" not in files:
            continue
        meta = json.loads(st.get("raw", f"{rid}/run.json"))
        if meta.get("keepRaw"):
            continue
        raw = [n for n in files if n.endswith((".rlog", ".rlog.z"))]
        if raw:
            st.delete("raw", [f"{rid}/{n}" for n in raw])
            freed += sum((files[n].get("metadata") or {}).get("size", 0) for n in raw)
            print(f"deleted raw files of {rid} ({len(raw)} files)")
    if freed:
        print(f"freed {freed / 1e6:.1f} MB")


def supabase_sync(cache: Path, out: Path, reprocess=False, retain_days=14):
    st = Storage(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    try:
        existing = json.loads(st.get("site", "index.json"))
    except Exception:
        existing = {"runs": []}
    done = {r["id"] for r in existing["runs"]}
    fits = FitSource(st=st, cache=cache)
    results = []
    for folder in st.list("raw"):
        rid = folder["name"]
        if folder.get("id") is not None:          # a file at the top level, not a run folder
            continue
        if public_id(rid) in done and not reprocess:
            continue
        files = {f["name"] for f in st.list("raw", rid + "/")}
        if "run.json" not in files:              # upload still in progress
            continue
        if not any(n.endswith((".rlog", ".rlog.z")) for n in files):
            continue                             # raw already deleted: keep its published summary
        d = cache / rid
        d.mkdir(parents=True, exist_ok=True)
        for name in files:
            p = d / name
            if not p.exists():
                p.write_bytes(st.get("raw", f"{rid}/{name}"))
        print("processing", rid)
        r = process_folder(d, fits)
        if r:
            results.append(r)
            st.put("raw", f"{rid}/chunks.json", (d / "chunks.json").read_bytes(), "application/json")
    # runs published earlier whose watch data has arrived since
    published = {r["id"]: r for r in existing["runs"]}
    for folder in st.list("raw"):
        rid = folder["name"]
        pid = public_id(rid)
        if folder.get("id") is not None or pid not in published or published[pid].get("garmin"):
            continue
        if any(e["id"] == pid for e, _ in results):
            continue
        try:
            ch = json.loads(st.get("raw", f"{rid}/chunks.json"))
            detail = json.loads(st.get("site", f"runs/{pid}.json"))
        except Exception:
            continue
        entry = published[pid]
        if add_garmin(entry, detail, [c["t0"] for c in ch["chunks"]], fits, ch["chunks"]):
            print("added Garmin data to", rid)
            results.append((entry, detail))
    runs = write_outputs(results, out, existing)
    for entry, _ in results:
        p = out / "runs" / f"{entry['id']}.json"
        st.put("site", f"runs/{entry['id']}.json", p.read_bytes(), "application/json")
    st.put("site", "index.json", (out / "index.json").read_bytes(), "application/json")
    print(f"published {len(results)} new run(s); {len(runs)} total")
    if retain_days >= 0:
        prune_raw(st, retain_days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", type=Path, default=Path("raw"))
    ap.add_argument("--out", type=Path, default=Path("site_data"))
    ap.add_argument("--supabase", action="store_true")
    ap.add_argument("--garmin", type=Path, help="folder of Garmin .fit/.zip files (local mode)")
    ap.add_argument("--reprocess", action="store_true")
    ap.add_argument("--retain-days", type=int, default=14,
                    help="delete raw files of processed runs older than this (runs marked keepRaw are kept); -1 = never")
    ap.add_argument("--push", action="store_true", help="upload everything in --out to the public site bucket")
    a = ap.parse_args()
    if a.push:
        st = Storage(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        for p in sorted(a.out.rglob("*.json")):
            st.put("site", p.relative_to(a.out).as_posix(), p.read_bytes(), "application/json")
            print("pushed", p.relative_to(a.out))
        return
    if a.supabase:
        supabase_sync(a.raw, a.out, a.reprocess, a.retain_days)
        return
    existing = json.loads((a.out / "index.json").read_text()) if (a.out / "index.json").exists() else None
    fits = FitSource(folder=a.garmin) if a.garmin else None
    results = []
    for d in sorted(a.raw.iterdir()):
        if (d / "run.json").exists():
            print("processing", d.name)
            r = process_folder(d, fits)
            if r:
                results.append(r)
    runs = write_outputs(results, a.out, existing)
    print(f"wrote {len(results)} run(s); {len(runs)} in index")


if __name__ == "__main__":
    main()

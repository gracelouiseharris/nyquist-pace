"""garmin_sync.py — download the original .fit file of each new Garmin run automatically.

Uses the unofficial garminconnect library (Garmin has no public API for individuals):
it signs in as you, so it can break when Garmin changes their login. Your password is
used once, on your Mac; after that a saved login token is used (valid for months and
refreshed automatically).

One time, on your Mac:
    pip install garminconnect fitdecode
    python garmin_sync.py login                # email, password, and the code Garmin emails/texts you
    python garmin_sync.py token | pbcopy       # copy the token; paste it as GitHub secret GARMIN_TOKENS

Then automatically (the GitHub job does this every 3 hours):
    python garmin_sync.py sync --supabase      # new runs -> private bucket raw/_garmin/<start>_<id>.fit

Or locally, into a folder:
    python garmin_sync.py sync --out ./garmin --days 30

Fallback if Garmin blocks it: export a run from Garmin Connect (gear icon -> Export Original)
and put the .zip/.fit in that folder, or upload it to raw/_garmin/ in Supabase.
"""
import argparse
import datetime as dt
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from garmin import fit_bytes  # noqa: E402

TOKEN_FILE = Path.home() / ".nyquist-garmin" / "tokens.json"
TOKEN_OBJ = "_garmin/tokens.json"          # newest token kept in the private bucket


def storage():
    from process import Storage
    return Storage(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])


def client(st=None):
    from garminconnect import Garmin
    token = None
    if st is not None:                                   # newest token, saved by the last run
        try:
            token = st.get("raw", TOKEN_OBJ).decode()
        except Exception:
            token = None
    token = token or os.environ.get("GARMIN_TOKENS")
    if not token and TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text()
    if not token:
        sys.exit("No Garmin token. Run: python garmin_sync.py login")
    g = Garmin()
    g.login(token)
    new = g.client.dumps()                               # tokens may have been refreshed: keep the newest
    if st is not None and new != token:
        st.put("raw", TOKEN_OBJ, new.encode(), "application/json")
    if st is None:
        TOKEN_FILE.parent.mkdir(exist_ok=True)
        TOKEN_FILE.write_text(new)
        os.chmod(TOKEN_FILE, 0o600)
    return g


def cmd_login():
    from garminconnect import Garmin
    email = input("Garmin email: ").strip()
    pw = getpass.getpass("Garmin password: ")
    g = Garmin(email, pw, prompt_mfa=lambda: input("Code Garmin sent you: ").strip())
    g.login()
    TOKEN_FILE.parent.mkdir(exist_ok=True)
    TOKEN_FILE.write_text(g.client.dumps())
    os.chmod(TOKEN_FILE, 0o600)
    print(f"Logged in. Token saved to {TOKEN_FILE} (readable only by you).")
    print("Next: python garmin_sync.py token | pbcopy   and paste it as GitHub secret GARMIN_TOKENS")


def is_run(a):
    return "run" in ((a.get("activityType") or {}).get("typeKey") or "")


def cmd_sync(days, out, use_supabase):
    st = storage() if use_supabase else None
    g = client(st)
    start = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    acts = [a for a in g.get_activities_by_date(start, dt.date.today().isoformat()) if is_run(a)]
    have = set()
    if st is not None:
        have = {f["name"] for f in st.list("raw", "_garmin/")}
    if out:
        out.mkdir(parents=True, exist_ok=True)
        have |= {p.name for p in out.glob("*.fit")}
    new = 0
    for a in acts:
        aid = a["activityId"]
        stamp = (a.get("startTimeGMT") or "").replace(" ", "T").replace(":", "")
        name = f"{stamp}_{aid}.fit"
        if name in have:
            continue
        data = fit_bytes(g.download_activity(aid, dl_fmt=g.ActivityDownloadFormat.ORIGINAL))
        if st is not None:
            st.put("raw", f"_garmin/{name}", data, "application/octet-stream")
        if out:
            (out / name).write_bytes(data)
        new += 1
        print("downloaded", name)
    print(f"{len(acts)} run(s) in the last {days} days, {new} new")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["login", "token", "sync"])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--supabase", action="store_true")
    a = ap.parse_args()
    if a.cmd == "login":
        cmd_login()
    elif a.cmd == "token":
        if not TOKEN_FILE.exists():
            sys.exit("No token yet. Run: python garmin_sync.py login")
        print(TOKEN_FILE.read_text())
    else:
        if not a.supabase and not a.out:
            sys.exit("Give --supabase and/or --out FOLDER")
        cmd_sync(a.days, a.out, a.supabase)


if __name__ == "__main__":
    main()

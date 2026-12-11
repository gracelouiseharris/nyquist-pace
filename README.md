# Nyquist Pace — log every run, publish the metrics

```
IMU nodes ──BLE──> iPhone app ──upload──> Supabase "raw" (private)
 (104 Hz, flash ring                            │
  buffer for dropouts)              process.py (GitHub Actions, every 3 h)
                                                │
                     website  <── reads ── Supabase "site" (public: per-minute metrics only)
```

## Why streaming (the data budget)

| | |
|---|---|
| One node, gyro + accel, 104 Hz | 1.25 kB/s = 4.5 MB per hour |
| Node flash (2 MB) | ~26 min. Running data barely compresses (1.1–1.2× on your long run), so flash alone can't hold a long run |
| BLE needed | ~1.3 kB/s per node; the link can do 10–30× that, so backfill after a dropout catches up in a minute or two |
| Phone | a 4-hour run with 4 nodes is ~75 MB raw, ~65 MB uploaded |
| Supabase free storage (1 GB) | ~230 node-hours of raw data. Upgrade or archive older raw runs to your Mac later |

So each node streams live to the phone and keeps the last ~26 min in its flash. If the phone
drops out (body blocking, out of range), the node resends whatever the phone hasn't confirmed.
Every record is timestamped by the phone, which puts all nodes on one clock: in testing, nodes
lined up to within 0.1 ms of each other. That gives you real left/right timing, which the
old logger couldn't.

## 1. Node firmware (`firmware/imu_stream_node`)

Same board package and libraries as the logger. Upload as before (double-tap reset if needed).

- First boot formats the flash (LED purple for a few seconds; old logger data is erased, so dump it first if you need it).
- LED: blue blink = waiting for the phone, green blink = streaming, solid red = IMU or flash error.
- Set each node's location once, from the app (tap the location) or over USB:
  `python firmware/node_usb.py location L-thigh`
- Recovery over USB: `node_usb.py info`, `node_usb.py dump node.csv` (last ~26 min), `node_usb.py erase`.
- Sample rate is now 104 Hz from the IMU's own FIFO (no missed samples during flash erases or BLE).
- Battery voltage is estimated from the XIAO's divider; check it once against your multimeter.

## 2. iPhone app (`ios/RunLog`)

A native app is required: Safari on iPhone has no Bluetooth access, and only a native app keeps
receiving with the screen locked.

1. Xcode → New Project → iOS App, name `RunLog`, interface SwiftUI, minimum iOS 17.
2. Delete Xcode's generated `ContentView.swift` and `RunLogApp.swift`; drag in the five `.swift` files.
3. Target → Signing & Capabilities → **+ Capability → Background Modes** → tick **Uses Bluetooth LE accessories**.
4. Target → Info → add **Privacy – Bluetooth Always Usage Description**: "Records your running sensors."
5. If Xcode reports concurrency errors, Build Settings → Swift Language Version → Swift 5.
6. Plug in the iPhone, pick it as the run destination, Run. On the phone, enable Developer Mode
   (Settings → Privacy & Security) and trust the developer profile.
   - Free Apple ID: the app expires after 7 days; press Run again to reinstall (runs are kept).
   - Apple Developer Program ($99/yr): one-year installs, TestFlight.

Using it: switch the nodes on → they appear under Sensors → **Start run** → lock the phone →
run → **Stop run**. The app uploads on Wi-Fi (setting) and retries until it succeeds.
Only data from after you press Start is recorded, however long the sensors were on before.

## 3. Supabase (cloud storage)

1. Create a free project at supabase.com.
2. SQL Editor → paste `cloud/supabase_setup.sql` → Run.
3. Authentication → Users → **Add user** (email + password for the phone).
   Then turn **off** "Allow new users to sign up" so only you can upload.
4. Project Settings → API: copy the **Project URL** and **anon public** key into the app's Settings,
   with the email/password from step 3.
5. Keep the **service_role** key secret: only in GitHub secrets / your Mac, never in the app or site.

## 4. Processing + website

1. Make a GitHub repo containing this folder (`pipeline/`, `website/`, `.github/`).
2. Repo Settings → Secrets → Actions: add `SUPABASE_URL` and `SUPABASE_SERVICE_KEY`.
3. Repo Settings → Pages → Source: **GitHub Actions**.
4. In `website/index.html`, set
   `const DATA_URL = "https://<project>.supabase.co/storage/v1/object/public/site";`
5. Publish your first (logger) run once, from your Mac:
   ```
   cd pipeline
   python import_legacy.py first_leg.csv:R-thigh second_leg.csv:L-thigh \
       --id 2026-11-long --date 2026-11-DD --title "4-hour long run" --out site_data
   SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python process.py --push --out site_data
   ```
6. Push to `main`. The workflow runs every 3 hours (or Actions → publish → Run workflow) and
   the site lives at `https://<you>.github.io/<repo>/`.

Test without hardware: `python simulate.py first_leg.csv raw_sim && python process.py --raw raw_sim --out site_test`.

## Four sensors: knee angle and symmetry

Wear one node on each thigh and one on each calf (outer side, strapped firmly; a loose
sensor ruins angles).

**Locations:** tap *Identify sensors* in the app. It tells you (out loud) to stand on one foot
and kick your left heel back 5 times, then the right. The sensors that move are that leg's;
the one that rotates more is the calf. Check the result and tap Save; each sensor remembers
its location. The processing also swaps thigh/calf back if they were mislabeled (the calf
swings 2-3x faster when running).

**Start:** tap Start run. The app guides you:
1. stand still with straight legs for 10 seconds (calibration: 0 deg for every segment and
   each gyro's bias; the count restarts if anyone moves);
2. jump once with both feet (all sensors feel the landing: checks the clock sync);
3. "Recording. Go run." Recording starts at step 1, so both are in the data.

Processing (pipeline/chunks.py), per 60-second chunk:
- each segment's sagittal angle = gyro integration corrected slowly toward gravity
  (complementary filter, 10 s time constant after the bias calibration);
- knee angle = thigh angle - calf angle; thigh/calf directions are fixed from anatomy
  (the knee barely hyperextends);
- strides from the calf's swing peak; per stride: swing ranges, peak speeds, impact,
  knee range of motion, peak knee flexion;
- symmetry index = (left - right) / mean, for thigh swing, calf swing, knee range,
  peak knee flexion, plus left/right step timing.
On a synthetic run with known angles: knee range within 0.3 deg, knee symmetry within
0.1 points, absolute knee angle within 3-5 deg.

## Training calendar (website home page)

`website/plan.csv` has one row per day from the test days (Dec 12-13) to Boston (Apr 19, 2027):
`date, week, type, workout, miles, notes`, filled from the Daily Log of Boston_2027_Training_Plan.xlsx. To change a day, edit it
(open plan.csv in a spreadsheet, save as CSV, commit and push). The type sets the
colour: long, medium-long, lactate threshold / LT / tempo, VO2 / intervals, recovery,
general aerobic, rest, race. Runs appear on their date automatically with a check mark
and link to that run's charts; the cartoon runner marks today.

## Garmin watch data (pace, heart rate, elevation, running dynamics)

`pipeline/garmin_sync.py` downloads the original .fit file of each new Garmin run.
Garmin has no public API for individuals, so it uses the unofficial `garminconnect`
library: it signs in as you and can break when Garmin changes its login. Your password
is used once, on your Mac; after that a saved token is used and refreshed automatically.

One time, on your Mac:
```
pip install garminconnect fitdecode
cd pipeline
python garmin_sync.py login            # email, password, and the code Garmin sends you
python garmin_sync.py token | pbcopy   # then GitHub -> Settings -> Secrets -> GARMIN_TOKENS, paste
```
The GitHub job then fetches new runs every 3 hours into the private bucket (`raw/_garmin/`),
matches each .fit to the IMU run it overlaps, and adds per-minute pace, heart rate,
elevation, Garmin cadence and, if your watch records it, ground-contact balance.
Watch data that syncs after the phone upload is attached on a later pass.
GPS positions are never read or published. The token is a secret: it gives access to
your Garmin account, so keep it out of the repo.

If Garmin blocks the login: export the run from Garmin Connect (gear icon -> Export
Original) and upload the .zip/.fit to `raw/_garmin/` in Supabase, or locally:
`python process.py --raw raw --out site_data --garmin ./garmin`.

The first logger run has no clock; give it its .fit and it is aligned automatically from
cadence and stops: `python import_legacy.py ... --fit run.zip`.

## Data reduction

- Raw data: ~4.8 MB per sensor-hour. Chunk summaries: ~1.7 KB per minute per sensor pair,
  about 90x smaller.
- process.py stores `chunks.json` (the summaries) next to each run in the private bucket,
  then deletes raw sensor files of runs older than 14 days (`--retain-days`).
- In the app, "Keep raw data (research run)" before Start marks a run to keep its raw files
  everywhere. The phone also deletes uploaded raw files after 14 days unless kept.
- Once raw files are gone the run can't be re-processed with improved algorithms; its
  published metrics stay. Keep raw for runs you may want in a paper.
- Next step: run the same chunk code on the phone during the run (live feedback and
  summary-only uploads), once it's validated on real four-sensor runs.

## What's published

Per-minute cadence, swing range, peak swing speed, impact, stride-time variability, left/right
asymmetry and timing, plus averaged stride shapes (early vs late). Dates only, no start times;
public run ids are hashed. Raw files stay in the private bucket.

## Not yet verified on hardware

The firmware and the app could not be compiled here. Expect a few compile fixes on first build,
then check on the bench: green LED, about 10 pkt/s per node in the app, "0 s behind", and a run that uploads.
The pipeline was tested end to end on a simulated run built from your real thigh data, with clock
drift, a 3-minute dropout and duplicate records.

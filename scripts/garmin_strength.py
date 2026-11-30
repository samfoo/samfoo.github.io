#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "garminconnect>=0.3.6",
#   "fit-tool>=0.9.13",
# ]
# ///
"""
Log a completed strength session to Garmin Connect.

Garmin's watch doesn't see barbell work, so the weekly logs record it by hand
(the "## Lifts" section of training/logs/YYYY-Www.md). This script reads that
section, builds a FIT *activity* file with one `set` message per working set
(exercise, reps, weight), and uploads it — so Garmin tracks the lifting too and
folds it into training load / recovery.

Tokens are cached at ~/.garth from scripts/garmin_sync.py; run that first if you
haven't authenticated.

Usage:
    ./scripts/garmin_strength.py --week 2026-W48 --day A           # upload Day A
    ./scripts/garmin_strength.py --week 2026-W48 --day B --date 2026-11-27
    ./scripts/garmin_strength.py --week 2026-W48 --day A --dry-run  # build only, no upload

The log line it parses looks like:
    - **Day A (Mon):** squat 3×5 @ 105 · bench 3×5 @ 67.5 (RPE7–8)
Multiple set-groups per lift are fine ("1×5 @ 70 then 1×3 @ 75"); unknown lifts
are skipped with a warning.
"""
import argparse
import datetime as dt
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "training" / "logs"

# lift keyword -> (ExerciseCategory name, exercise-name enum class, name-enum member)
EXERCISE_MAP = {
    "squat":     ("SQUAT",          "SquatExerciseName",         "BARBELL_BACK_SQUAT"),
    "bench":     ("BENCH_PRESS",    "BenchPressExerciseName",    "BARBELL_BENCH_PRESS"),
    "deadlift":  ("DEADLIFT",       "DeadliftExerciseName",      "BARBELL_DEADLIFT"),
    "ohp":       ("SHOULDER_PRESS", "ShoulderPressExerciseName", "BARBELL_SHOULDER_PRESS"),
    "overhead":  ("SHOULDER_PRESS", "ShoulderPressExerciseName", "BARBELL_SHOULDER_PRESS"),
    "press":     ("SHOULDER_PRESS", "ShoulderPressExerciseName", "BARBELL_SHOULDER_PRESS"),
}

# a set group like "3×5 @ 105" or "1x5 @ 70kg"
SET_RE = re.compile(r"(\d+)\s*[×x]\s*(\d+)\s*@\s*([\d.]+)", re.IGNORECASE)


def iso_week_monday(week: str) -> date:
    """'2026-W48' -> the Monday date of that ISO week."""
    year, wk = week.split("-W")
    return date.fromisocalendar(int(year), int(wk), 1)


_WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def find_lift_line(week: str, day: str) -> str:
    """Return the raw '- **Day A ...:** ...' line for the given day (A/B)."""
    path = LOGS / f"{week}.md"
    if not path.exists():
        sys.exit(f"No log file: {path}")
    want = day.upper()
    for line in path.read_text().splitlines():
        m = re.match(r"\s*-\s*\*\*(?:Test\s+)?Day\s+([AB])\b", line)
        if m and m.group(1).upper() == want:
            return line
    sys.exit(f"No 'Day {want}' lift line found in {path.name}")


def parse_lifts(line: str):
    """-> (weekday_hint|None, [(lift_key, [(sets,reps,weight), ...]), ...])."""
    # weekday hint from "Day A (Mon)"
    hint = None
    mh = re.search(r"\((Mon|Tue|Wed|Thu|Fri|Sat|Sun)\)", line, re.IGNORECASE)
    if mh:
        hint = _WEEKDAY[mh.group(1).lower()[:3]]
    # strip the "- **Day A (...):**" label and any trailing "(RPE..)" note
    body = re.sub(r"^\s*-\s*\*\*.*?:\*\*", "", line)
    body = re.sub(r"\((?:RPE|climb)[^)]*\)", "", body, flags=re.IGNORECASE)
    results = []
    for chunk in body.split("·"):
        chunk = chunk.strip()
        if not chunk or "___" in chunk:
            continue
        sets = [(int(s), int(r), float(w)) for s, r, w in SET_RE.findall(chunk)]
        if not sets:
            continue
        lead = chunk[: chunk.find(re.search(r"\d", chunk).group())].strip().lower()
        key = next((k for k in EXERCISE_MAP if k in lead), None)
        if key is None:
            print(f"  ! skipping unrecognised lift: {chunk!r}", file=sys.stderr)
            continue
        results.append((key, sets))
    return hint, results


def build_fit(session_dt: dt.datetime, exercises) -> bytes:
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.set_message import SetMessage
    from fit_tool.profile.messages.session_message import SessionMessage
    from fit_tool.profile.messages.lap_message import LapMessage
    from fit_tool.profile.messages.activity_message import ActivityMessage
    import fit_tool.profile.profile_type as pt

    def ms(d):
        return round(d.timestamp() * 1000)

    builder = FitFileBuilder(auto_define=True, min_string_size=50)

    fid = FileIdMessage()
    fid.type = pt.FileType.ACTIVITY
    fid.manufacturer = pt.Manufacturer.DEVELOPMENT.value
    fid.product = 0
    fid.serial_number = 0x12345678
    fid.time_created = ms(session_dt)
    builder.add(fid)

    ACTIVE_SECS, REST_SECS = 40, 120
    cursor = session_dt
    idx = 0
    for key, sets in exercises:
        cat_name, name_cls, name_member = EXERCISE_MAP[key]
        category = getattr(pt.ExerciseCategory, cat_name)
        subtype = getattr(getattr(pt, name_cls), name_member)
        for (s, r, w) in sets:
            for _ in range(s):
                start = cursor
                end = start + timedelta(seconds=ACTIVE_SECS)
                sm = SetMessage()
                sm.message_index = idx
                sm.set_type = pt.SetType.ACTIVE
                sm.start_time = ms(start)
                sm.timestamp = ms(end)
                sm.duration = float(ACTIVE_SECS)
                sm.repetitions = r
                sm.weight = float(w)
                sm.category = [category.value]
                sm.category_subtype = [subtype.value]
                builder.add(sm)
                idx += 1
                cursor = end + timedelta(seconds=REST_SECS)

    end_dt = cursor
    elapsed = (end_dt - session_dt).total_seconds()

    lap = LapMessage()
    lap.message_index = 0
    lap.timestamp = ms(end_dt)
    lap.start_time = ms(session_dt)
    lap.total_elapsed_time = elapsed
    lap.total_timer_time = elapsed
    lap.sport = pt.Sport.TRAINING
    lap.sub_sport = pt.SubSport.STRENGTH_TRAINING
    builder.add(lap)

    ses = SessionMessage()
    ses.message_index = 0
    ses.timestamp = ms(end_dt)
    ses.start_time = ms(session_dt)
    ses.total_elapsed_time = elapsed
    ses.total_timer_time = elapsed
    ses.sport = pt.Sport.TRAINING
    ses.sub_sport = pt.SubSport.STRENGTH_TRAINING
    ses.first_lap_index = 0
    ses.num_laps = 1
    builder.add(ses)

    act = ActivityMessage()
    act.timestamp = ms(end_dt)
    act.total_timer_time = elapsed
    act.num_sessions = 1
    act.type = pt.Activity.MANUAL
    builder.add(act)

    return builder.build().to_bytes()


def main() -> None:
    ap = argparse.ArgumentParser(description="Upload a strength session to Garmin from a week log")
    ap.add_argument("--week", required=True, help="ISO week, e.g. 2026-W48")
    ap.add_argument("--day", required=True, choices=["A", "B", "a", "b"], help="Lift day A or B")
    ap.add_argument("--date", help="Session date YYYY-MM-DD (default: inferred from the log)")
    ap.add_argument("--time", default="18:00", help="Session start time HH:MM (default 18:00)")
    ap.add_argument("--dry-run", action="store_true", help="Build the FIT and summarise; do not upload")
    args = ap.parse_args()

    line = find_lift_line(args.week, args.day)
    hint, exercises = parse_lifts(line)
    if not exercises:
        sys.exit("No parseable lifts on that day (nothing logged yet?).")

    if args.date:
        d = date.fromisoformat(args.date)
    else:
        offset = hint if hint is not None else (0 if args.day.upper() == "A" else 3)
        d = iso_week_monday(args.week) + timedelta(days=offset)
    hh, mm = map(int, args.time.split(":"))
    session_dt = dt.datetime(d.year, d.month, d.day, hh, mm)

    total_sets = sum(len(s) for _, s in exercises for s in [s])  # groups
    print(f"Session: {session_dt:%Y-%m-%d %H:%M}  (week {args.week}, Day {args.day.upper()})")
    for key, sets in exercises:
        pretty = " + ".join(f"{s}×{r} @ {w:g}kg" for s, r, w in sets)
        print(f"  {key:9s} {pretty}")

    fit_bytes = build_fit(session_dt, exercises)
    n_sets = sum(s for _, sets in exercises for (s, _, _) in sets)
    print(f"Built FIT: {len(fit_bytes)} bytes, {n_sets} working sets.")

    # round-trip sanity check
    from fit_tool.fit_file import FitFile
    FitFile.from_bytes(fit_bytes)
    print("FIT round-trip parse: OK")

    if args.dry_run:
        print("Dry run — not uploading.")
        return

    with tempfile.NamedTemporaryFile(suffix=".fit", delete=False) as tf:
        tf.write(fit_bytes)
        fit_path = tf.name

    from garminconnect import Garmin
    api = Garmin()
    api.login(str(Path.home() / ".garth"))
    resp = api.upload_activity(fit_path)
    try:
        detail = resp.json() if hasattr(resp, "json") else resp
    except Exception:
        detail = getattr(resp, "status_code", resp)
    print("Uploaded →", detail)
    print("Check Garmin Connect; rename the activity there if you like.")


if __name__ == "__main__":
    main()

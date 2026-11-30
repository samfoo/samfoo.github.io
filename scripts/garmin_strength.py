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

Parsing notes:
  - Only the four main barbell lifts (squat/bench/deadlift/OHP) are uploaded;
    accessories (RDL, rows, curls, pull-ups, climbing…) are treated as segment
    boundaries and ignored.
  - Exercises are split by keyword, not delimiter, so both the new "·"-style
    ("squat 3×5 @ 105 · bench 3×5 @ 67.5") and the old space-separated style
    ("squat 4×5 @ 95kg  bench 4×5 @ 62.5kg") parse.
  - Comma groups sharing one weight work ("1×7, 1×6, 1×5, 1×3 @ 60kg" = four
    sets @60), as do per-group weights ("2×6 @ 100kg, 2×4 @ 100kg").
  - When a week has both a prescription line and an actual line for a day, the
    line yielding the most real sets (weights present) wins.
"""
import argparse
import datetime as dt
import re
import sys
import tempfile
from collections import OrderedDict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "training" / "logs"

# lift keyword -> (ExerciseCategory name, exercise-name enum class, name-enum member)
EXERCISE_MAP = {
    "squat":    ("SQUAT",          "SquatExerciseName",         "BARBELL_BACK_SQUAT"),
    "bench":    ("BENCH_PRESS",    "BenchPressExerciseName",    "BARBELL_BENCH_PRESS"),
    "deadlift": ("DEADLIFT",       "DeadliftExerciseName",      "BARBELL_DEADLIFT"),
    "ohp":      ("SHOULDER_PRESS", "ShoulderPressExerciseName", "BARBELL_SHOULDER_PRESS"),
}

# Keywords that mark a new exercise segment. Target lifts map to an EXERCISE_MAP
# key; accessories map to None (they bound a segment but aren't uploaded).
# Order matters: more specific phrases first so they mask shorter ones.
BOUNDARY = [
    ("front squat", None), ("overhead squat", None),
    ("back squat", "squat"), ("squat", "squat"),
    ("bench", "bench"),
    ("romanian deadlift", None), ("single leg", None),
    ("deadlift", "deadlift"), ("rdl", None),
    ("overhead press", "ohp"), ("shoulder press", "ohp"),
    ("military press", "ohp"), ("ohp", "ohp"),
    ("incline", None), ("row", None), ("pull-up", None), ("pullup", None),
    ("pull up", None), ("chin", None), ("lunge", None), ("core", None),
    ("curl", None), ("hammer", None), ("plank", None), ("dip", None),
    ("climb", None), ("kettlebell", None), ("fly", None), ("raise", None),
    ("extension", None), ("warm", None),
]

# "S×R" with an optional "@ W"
SET_RE = re.compile(r"(\d+)\s*[×x]\s*(\d+)(?:\s*@\s*([\d.]+))?", re.IGNORECASE)

_WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def iso_week_monday(week: str) -> date:
    year, wk = week.split("-W")
    return date.fromisocalendar(int(year), int(wk), 1)


def find_lift_lines(week: str, day: str) -> list[str]:
    """All raw '- **Day A ...:** ...' lines for the given day (there can be a
    prescription line and an actual line)."""
    path = LOGS / f"{week}.md"
    if not path.exists():
        sys.exit(f"No log file: {path}")
    want = day.upper()
    out = []
    for line in path.read_text().splitlines():
        m = re.match(r"\s*-\s*\*\*(?:Test\s+)?Day\s+([AB])\b", line)
        if m and m.group(1).upper() == want:
            out.append(line)
    return out


def parse_set_groups(text: str):
    """Parse 'S×R @ W' groups from a segment, back-filling a shared trailing
    weight to earlier comma groups. Returns [(sets, reps, weight_kg), ...]."""
    groups = [[int(s), int(r), (float(w) if w else None)]
              for s, r, w in SET_RE.findall(text)]
    last = None
    for g in reversed(groups):
        if g[2] is None:
            g[2] = last
        else:
            last = g[2]
    return [(s, r, w) for s, r, w in groups if w is not None]


def parse_lifts(line: str):
    """-> (weekday_hint|None, [(lift_key, [(sets,reps,weight), ...]), ...])."""
    hint = None
    mh = re.search(r"\((Mon|Tue|Wed|Thu|Fri|Sat|Sun)\)", line, re.IGNORECASE)
    if mh:
        hint = _WEEKDAY[mh.group(1).lower()[:3]]
    body = re.sub(r"^\s*-\s*\*\*.*?:\*\*", "", line)       # drop the "Day A:" label
    body = re.sub(r"\([^)]*\)", "", body)                  # drop notes: (warmups…), (RPE…), (didn't have plates…)

    low = body.lower()
    masked = [False] * len(low)
    marks = []  # (start, end, target_key_or_None)
    for kw, target in BOUNDARY:
        for m in re.finditer(re.escape(kw), low):
            if not any(masked[m.start():m.end()]):
                marks.append((m.start(), m.end(), target))
                for i in range(m.start(), m.end()):
                    masked[i] = True
    marks.sort()

    results = OrderedDict()
    for i, (s, e, target) in enumerate(marks):
        if target is None:
            continue
        seg_end = marks[i + 1][0] if i + 1 < len(marks) else len(body)
        sets = parse_set_groups(body[e:seg_end])
        if sets:
            results.setdefault(target, []).extend(sets)
    return hint, list(results.items())


def select_day(week: str, day: str):
    """Pick the lift line with the most real sets (actual beats prescription)."""
    best = (None, [])
    best_sets = -1
    for line in find_lift_lines(week, day):
        hint, ex = parse_lifts(line)
        n = sum(s for _, groups in ex for (s, _, _) in groups)
        if n > best_sets:
            best, best_sets = (hint, ex), n
    return best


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


def session_datetime(week, day, exercises, hint, date_arg, time_arg):
    if date_arg:
        d = date.fromisoformat(date_arg)
    else:
        offset = hint if hint is not None else (0 if day.upper() == "A" else 3)
        d = iso_week_monday(week) + timedelta(days=offset)
    hh, mm = map(int, time_arg.split(":"))
    return dt.datetime(d.year, d.month, d.day, hh, mm)


def main() -> None:
    ap = argparse.ArgumentParser(description="Upload a strength session to Garmin from a week log")
    ap.add_argument("--week", required=True, help="ISO week, e.g. 2026-W48")
    ap.add_argument("--day", required=True, choices=["A", "B", "a", "b"], help="Lift day A or B")
    ap.add_argument("--date", help="Session date YYYY-MM-DD (default: inferred from the log)")
    ap.add_argument("--time", default="18:00", help="Session start time HH:MM (default 18:00)")
    ap.add_argument("--dry-run", action="store_true", help="Build the FIT and summarise; do not upload")
    args = ap.parse_args()

    hint, exercises = select_day(args.week, args.day)
    if not exercises:
        print(f"{args.week} Day {args.day.upper()}: no parseable lifts — skipping.")
        return

    session_dt = session_datetime(args.week, args.day, exercises, hint, args.date, args.time)

    print(f"Session: {session_dt:%Y-%m-%d %H:%M}  (week {args.week}, Day {args.day.upper()})")
    for key, sets in exercises:
        pretty = " + ".join(f"{s}×{r} @ {w:g}kg" for s, r, w in sets)
        print(f"  {key:9s} {pretty}")

    fit_bytes = build_fit(session_dt, exercises)
    n_sets = sum(s for _, sets in exercises for (s, _, _) in sets)
    print(f"Built FIT: {len(fit_bytes)} bytes, {n_sets} working sets.")

    from fit_tool.fit_file import FitFile
    FitFile.from_bytes(fit_bytes)  # round-trip sanity check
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
        result = resp.json()["detailedImportResult"] if hasattr(resp, "json") else resp
        failures = result.get("failures", []) if isinstance(result, dict) else []
        print("Uploaded →", result.get("uploadId") if isinstance(result, dict) else result,
              "FAILURES:" if failures else "ok", failures or "")
    except Exception:
        print("Uploaded →", resp)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Pull workouts from the Hevy API and write static/data/lifting.json for the /body page.

Read-only: this only ever makes GET requests. Needs HEVY_API_KEY in the environment
(locally: `set -a; . ~/.config/blog/hevy.env; set +a`; in CI: a repository secret).
Optionally uses GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN
(locally: `set -a; . ~/.config/blog/google-health.env; set +a`; in CI: repository
secrets) to infer the local timezone where each workout took place from Apple Watch /
iPhone data in Google Health, falling back to BODY_TZ when unavailable.

The output keeps exact daily values but leaves out workout titles, descriptions and
notes. If the data hasn't changed, the file isn't rewritten, so the nightly job only
commits when there's a new or edited workout.

Standard library only, Python 3.9+.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.hevyapp.com"
GOOGLE_API = "https://health.googleapis.com/v4/users/me/dataTypes"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
OUT = Path(__file__).resolve().parent.parent / "static" / "data" / "lifting.json"
TZ = ZoneInfo(os.environ.get("BODY_TZ", "America/Los_Angeles"))
KG_TO_LB = 2.2046226218
SCHEMA_VERSION = 1

# Hevy's 20 muscle tags, folded into the page's display groups.
GROUPS = {
    "chest": "Chest",
    "lats": "Back", "upper_back": "Back", "traps": "Back", "lower_back": "Back",
    "quadriceps": "Legs", "hamstrings": "Legs", "glutes": "Legs", "calves": "Legs",
    "abductors": "Legs", "adductors": "Legs",
    "shoulders": "Shoulders", "neck": "Shoulders",
    "biceps": "Arms", "triceps": "Arms", "forearms": "Arms",
    "abdominals": "Core",
}
GROUP_ORDER = ["Chest", "Back", "Legs", "Shoulders", "Arms", "Core", "Other"]

# For the muscle map: a working set counts fully toward its primary muscle and half toward
# each secondary muscle, the usual way to estimate per-muscle training volume.
SECONDARY_WEIGHT = 0.5

# Epley is only trustworthy for low-rep sets; above this, a set counts as "best set" only.
E1RM_MAX_REPS = 12

# Hevy logs these as exercises, but they aren't training: left out of sets, volume and tables.
EXCLUDE_TITLES = {"warm up", "cool down", "stretching"}

# Where the compound guess (2+ secondary muscles) is wrong. Exact Hevy titles.
COMPOUND = {"Shoulder Press (Dumbbell)", "Overhead Press (Barbell)", "Overhead Press (Dumbbell)", "Seated Shoulder Press (Machine)"}
ISOLATION = set()


def get(path, params=None, retries=4):
    key = os.environ.get("HEVY_API_KEY")
    if not key:
        sys.exit("HEVY_API_KEY is not set")
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"api-key": key, "accept": "application/json"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if err.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            # Never echo the request headers; they contain the key.
            sys.exit(f"Hevy API error {err.code} on {path}")
        except (urllib.error.URLError, TimeoutError) as err:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"Could not reach Hevy API ({path}): {err}")


def paged(path, key, page_size):
    page, items = 1, []
    while True:
        data = get(path, {"page": page, "pageSize": page_size})
        items.extend(data.get(key, []))
        if page >= data.get("page_count", 1):
            return items
        page += 1


def parse_iso(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def utc_rfc3339(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_offset(interval):
    """Extract (start_utc, tz) from a Google Health interval dict, or None."""
    if not isinstance(interval, dict):
        return None
    start_str = interval.get("startTime")
    if not isinstance(start_str, str):
        return None
    try:
        start_dt = parse_iso(start_str)
    except ValueError:
        return None
    if start_dt.tzinfo is None:
        return None
    start_utc = start_dt.astimezone(timezone.utc)

    offset_str = interval.get("startUtcOffset")
    if isinstance(offset_str, str) and offset_str.endswith("s"):
        try:
            secs = round(float(offset_str[:-1]))
            return start_utc, timezone(timedelta(seconds=secs))
        except (ValueError, TypeError):
            pass

    civil = interval.get("civilStartTime")
    if isinstance(civil, dict):
        d = civil.get("date")
        t = civil.get("time")
        if isinstance(d, dict) and isinstance(t, dict):
            try:
                civil_dt = datetime(
                    int(d["year"]),
                    int(d["month"]),
                    int(d["day"]),
                    int(t["hours"]),
                    int(t["minutes"]),
                    int(t.get("seconds", 0)),
                )
                diff_secs = round((civil_dt - start_utc.replace(tzinfo=None)).total_seconds() / 60) * 60
                if -12 * 3600 <= diff_secs <= 14 * 3600:
                    return start_utc, timezone(timedelta(seconds=diff_secs))
            except (KeyError, ValueError, TypeError):
                pass
    return None


def closest_offset(target_utc, samples, max_gap_seconds):
    """Return tz of the sample closest to target_utc within max_gap_seconds, else None."""
    best_tz = None
    best_gap = None
    for sample_utc, tz in samples:
        gap = abs((sample_utc - target_utc).total_seconds())
        if gap <= max_gap_seconds and (best_gap is None or gap < best_gap):
            best_gap = gap
            best_tz = tz
    return best_tz


def google_access_token():
    env = {k: os.environ.get(k) for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN")}
    if not all(env.values()):
        return None
    body = urllib.parse.urlencode({
        "client_id": env["GOOGLE_CLIENT_ID"],
        "client_secret": env["GOOGLE_CLIENT_SECRET"],
        "refresh_token": env["GOOGLE_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(GOOGLE_TOKEN_URL, data=body), timeout=30) as resp:
            return json.load(resp)["access_token"]
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Could not get a Google access token ({err.code})") from err
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as err:
        raise RuntimeError(f"Could not get a Google access token: {err}") from err


def google_datapoints(token, path, filter_expr=None, page_size=1000, max_pages=10, retries=4, stop_if=None):
    points = []
    page = None
    for _ in range(max_pages):
        params = {"pageSize": page_size}
        if filter_expr:
            params["filter"] = filter_expr
        if page:
            params["pageToken"] = page
        url = f"{GOOGLE_API}/{path}/dataPoints?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        data = None
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.load(resp)
                    break
            except urllib.error.HTTPError as err:
                if err.code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"Google Health API error {err.code} on {path}") from err
            except (urllib.error.URLError, TimeoutError, ValueError) as err:
                if attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"Could not reach Google Health API ({path}): {err}") from err
        page_points = data.get("dataPoints", [])
        points.extend(page_points)
        if stop_if and stop_if(page_points):
            break
        page = data.get("nextPageToken")
        if not page:
            break
    return points


def source_package(point):
    return ((point.get("dataSource") or {}).get("application") or {}).get("packageName") or ""


def resolve_workout_timezones(workouts):
    """Infer each workout's local timezone from Google Health exercise and step intervals."""
    if not workouts:
        return {}
    try:
        token = google_access_token()
    except RuntimeError as err:
        print(f"Warning: {err}; falling back to {TZ}.", file=sys.stderr)
        return {}
    if not token:
        return {}

    times = [(s, parse_iso(s).astimezone(timezone.utc)) for s in sorted({wk["start_time"] for wk in workouts})]
    offsets = {}

    cutoff = min(t for _, t in times) - timedelta(days=7)

    def older_than_cutoff(page_points):
        start_utcs = [
            parsed[0]
            for p in page_points
            if (parsed := parse_utc_offset((p.get("exercise") or {}).get("interval") or {})) is not None
        ]
        return bool(start_utcs) and max(start_utcs) < cutoff

    hevy_samples, apple_samples = [], []
    try:
        ex_points = google_datapoints(token, "exercise", page_size=1000, stop_if=older_than_cutoff)
        for p in ex_points:
            parsed = parse_utc_offset((p.get("exercise") or {}).get("interval") or {})
            if parsed is None:
                continue
            pkg = source_package(p)
            if pkg == "com.hevyapp.hevy":
                hevy_samples.append(parsed)
            elif pkg == "com.apple.health":
                apple_samples.append(parsed)
    except RuntimeError as err:
        print(f"Warning: {err}; skipping Google Health exercise lookup.", file=sys.stderr)

    for s, t in times:
        tz = closest_offset(t, hevy_samples, 2 * 3600)
        if tz is None:
            tz = closest_offset(t, apple_samples, 2 * 3600)
        if tz is not None:
            offsets[s] = tz

    step_samples = []
    for s, t in times:
        if s in offsets:
            continue
        tz = closest_offset(t, step_samples, 2 * 3600)
        if tz is not None:
            offsets[s] = tz
            continue
        try:
            for hours in (2, 12, 24):
                w_lo = utc_rfc3339(t - timedelta(hours=hours))
                w_hi = utc_rfc3339(t + timedelta(hours=hours))
                step_filter = f'steps.interval.start_time >= "{w_lo}" AND steps.interval.start_time < "{w_hi}"'
                page_size = 200 if hours == 2 else 1000
                pts = google_datapoints(token, "steps", step_filter, page_size=page_size)
                hk_samples, all_samples = [], []
                for p in pts:
                    parsed = parse_utc_offset((p.get("steps") or {}).get("interval") or {})
                    if parsed is None:
                        continue
                    all_samples.append(parsed)
                    if (p.get("dataSource") or {}).get("platform") == "HEALTH_KIT":
                        hk_samples.append(parsed)
                window_samples = hk_samples or all_samples
                step_samples.extend(window_samples)
                if window_samples:
                    tz = closest_offset(t, window_samples, hours * 3600)
                    if tz is not None:
                        offsets[s] = tz
                        break
        except RuntimeError as err:
            print(f"Warning: {err}; remaining workouts fall back to {TZ}.", file=sys.stderr)
            break

    return offsets


def local_date(iso, tz=TZ):
    return parse_iso(iso).astimezone(tz).date().isoformat()


def lb(kg):
    return round(kg * KG_TO_LB, 1)


def measure_for(template):
    """Which single number best describes progress on this exercise."""
    kind = template.get("type")
    title = template.get("title")
    if kind == "weight_reps" and title in COMPOUND:
        return "e1rm"
    if kind == "weight_reps" and title in ISOLATION:
        return "best_set"
    if kind == "weight_reps":
        # Hevy has no compound/isolation flag; exercises that work 2+ secondary muscles
        # (bench, squat, rows, presses) get an estimated 1RM, isolation lifts get their best set.
        return "e1rm" if len(template.get("secondary_muscle_groups") or []) >= 2 else "best_set"
    return {
        "reps_only": "reps",
        "bodyweight_reps": "reps",
        "bodyweight_assisted_reps": "assisted_reps",
        "duration": "time",
        "weight_duration": "time",
        "distance_duration": "distance",
        "short_distance_weight": "carry",
    }.get(kind, "reps")


def session_value(measure, sets):
    """Best value for one exercise in one workout, from its working (non-warm-up) sets."""
    def w(s):
        return s.get("weight_kg") or 0

    def r(s):
        return s.get("reps") or 0

    if measure == "e1rm":
        scored = [(w(s) * (1 + r(s) / 30), s) for s in sets if w(s) > 0 and 1 <= r(s) <= E1RM_MAX_REPS]
        if scored:
            value, s = max(scored, key=lambda x: x[0])
            return {"value": lb(value), "weight": lb(w(s)), "reps": r(s)}
        measure = "best_set"  # only high-rep sets this time
    if measure == "best_set":
        s = max((s for s in sets if w(s) > 0), key=lambda s: (w(s), r(s)), default=None)
        return s and {"value": lb(w(s)), "weight": lb(w(s)), "reps": r(s)}
    if measure in ("reps", "assisted_reps"):
        s = max(sets, key=lambda s: (r(s), -w(s)), default=None)
        if not s or not r(s):
            return None
        out = {"value": r(s), "reps": r(s)}
        if w(s):
            out["weight"] = lb(w(s))  # added weight, or assistance for assisted reps
        return out
    if measure == "time":
        s = max(sets, key=lambda s: s.get("duration_seconds") or 0, default=None)
        return s and s.get("duration_seconds") and {"value": s["duration_seconds"], **({"weight": lb(w(s))} if w(s) else {})}
    if measure == "distance":
        s = max(sets, key=lambda s: s.get("distance_meters") or 0, default=None)
        return s and s.get("distance_meters") and {"value": s["distance_meters"], "seconds": s.get("duration_seconds")}
    if measure == "carry":
        s = max(sets, key=lambda s: (w(s), s.get("distance_meters") or 0), default=None)
        return s and w(s) and {"value": lb(w(s)), "weight": lb(w(s)), "meters": s.get("distance_meters")}
    return None


def build(workouts, templates, offsets=None):
    by_id = {t["id"]: t for t in templates}
    days = defaultdict(lambda: {"sessions": 0, "minutes": 0, "working_sets": 0, "volume_lb": 0.0,
                                "groups": defaultdict(int), "muscles": defaultdict(float)})
    series = defaultdict(dict)  # template id -> date -> best value that day

    for wk in sorted(workouts, key=lambda w: w["start_time"]):
        tz = (offsets or {}).get(wk["start_time"], TZ)
        date = local_date(wk["start_time"], tz)
        day = days[date]
        day["sessions"] += 1
        if wk.get("end_time"):
            start = datetime.fromisoformat(wk["start_time"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(wk["end_time"].replace("Z", "+00:00"))
            day["minutes"] += max(0, round((end - start).total_seconds() / 60))
        for ex in wk.get("exercises", []):
            tpl = by_id.get(ex.get("exercise_template_id"), {"type": "weight_reps", "primary_muscle_group": "other"})
            if (tpl.get("title") or ex.get("title") or "").strip().lower() in EXCLUDE_TITLES:
                continue
            working = [s for s in ex.get("sets", []) if s.get("type") != "warmup"]
            if not working:
                continue
            group = GROUPS.get(tpl.get("primary_muscle_group"), "Other")
            day["working_sets"] += len(working)
            day["groups"][group] += len(working)
            primary = tpl.get("primary_muscle_group")
            if primary in GROUPS:
                day["muscles"][primary] += len(working)
            for muscle in tpl.get("secondary_muscle_groups") or []:
                if muscle in GROUPS and muscle != primary:
                    day["muscles"][muscle] += len(working) * SECONDARY_WEIGHT
            if tpl.get("type") == "weight_reps":
                day["volume_lb"] += sum((s.get("weight_kg") or 0) * KG_TO_LB * (s.get("reps") or 0) for s in working)
            best = session_value(measure_for(tpl), working)
            if best:
                prev = series[ex["exercise_template_id"]].get(date)
                if not prev or best["value"] > prev["value"]:
                    series[ex["exercise_template_id"]][date] = best

    daily = [
        {
            "date": d,
            "sessions": v["sessions"],
            "minutes": v["minutes"],
            "working_sets": v["working_sets"],
            "volume_lb": round(v["volume_lb"]),
            "groups": {g: v["groups"][g] for g in GROUP_ORDER if v["groups"].get(g)},
            "muscles": {m: round(n, 1) for m, n in sorted(v["muscles"].items())},
        }
        for d, v in sorted(days.items())
    ]
    exercises = []
    for tid, by_date in series.items():
        tpl = by_id.get(tid, {})
        exercises.append({
            "id": tid,
            "title": tpl.get("title") or "Unknown exercise",
            "equipment": tpl.get("equipment") or "other",
            "group": GROUPS.get(tpl.get("primary_muscle_group"), "Other"),
            "type": tpl.get("type") or "weight_reps",
            "measure": measure_for(tpl) if tpl else "best_set",
            "sessions": [{"date": d, **v} for d, v in sorted(by_date.items())],
        })
    exercises.sort(key=lambda e: (GROUP_ORDER.index(e["group"]), -len(e["sessions"]), e["title"]))

    has_offsets = bool(offsets)
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "Hevy",
        "units": "lb",
        "timezone": "local" if has_offsets else str(TZ),
        "coverage": {
            "first_date": daily[0]["date"] if daily else None,
            "last_date": daily[-1]["date"] if daily else None,
            "workouts": sum(d["sessions"] for d in daily),
        },
        "methodology": {
            "working_sets": "Warm-up sets are excluded everywhere.",
            "e1rm": f"Estimated 1RM uses the Epley formula (weight x (1 + reps/30)) on the best working set with 1-{E1RM_MAX_REPS} reps.",
            "best_set": "Isolation lifts show the heaviest working set instead of an estimated 1RM.",
            "compound": "Hevy has no compound flag; exercises with 2+ secondary muscle groups are treated as compound.",
            "volume": "Volume is weight x reps across working sets of weighted exercises; bodyweight work is not counted.",
            "muscles": f"Muscle map: each working set counts 1 toward its primary muscle and {SECONDARY_WEIGHT} toward each secondary muscle.",
            "dates": f"Dates use the local timezone where each workout took place (from Apple Watch via Google Health; fallback {TZ})." if has_offsets else f"Dates are local to {TZ}.",
            "excluded": "Warm-up, cool-down and stretching entries are not counted as training.",
            "privacy": "Workout titles, descriptions and notes are not published.",
        },
        "daily": daily,
        "exercises": exercises,
    }


def main():
    workouts = paged("/v1/workouts", "workouts", 10)
    templates = paged("/v1/exercise_templates", "exercise_templates", 100)
    offsets = resolve_workout_timezones(workouts)
    data = build(workouts, templates, offsets)

    if OUT.exists():
        try:
            old = json.loads(OUT.read_text())
            if {k: v for k, v in old.items() if k != "generated_at"} == data:
                print(f"No changes ({data['coverage']['workouts']} workouts). Left {OUT.name} as is.")
                return
        except ValueError:
            pass  # unreadable old file: replace it

    data["generated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, OUT)  # atomic: a failed run never leaves a half-written file
    print(f"Wrote {OUT.relative_to(OUT.parent.parent.parent)}: {data['coverage']['workouts']} workouts, {len(data['exercises'])} exercises.")


if __name__ == "__main__":
    main()

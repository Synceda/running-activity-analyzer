"""Bridge between the app and the Python engine.

Step 3.2: checks the plan and that the FIT file can be read, and returns a
status for each problem. The actual analysis is added in steps 3.3 and 3.4.
"""
import math
import re
from datetime import datetime, timezone

from clean_lite import clean, load_records, mmss
from detect import (HALF, MIN_CONTRAST, _rep_count_findings, build_segments,
                    detect_reps, no_clear_intervals, rep_check)
from engine_version import ENGINE_VERSION
from fit_input import FitInputError
from segments import (DISTANCE_TOLERANCE, MIN_REP_SECONDS, describe,
                      distance_readings, read_watch_summary, split_at_pauses,
                      watch_odometer)
from report import label_stretches
from workout_plan import (UnsupportedForPathError, plan_from_fields,
                          to_detect_args, to_segments_args)


def _issue_dict(code, field, severity):
    return {"code": code, "field": field, "severity": severity}


def _plan_error(issues):
    return {"status": "planError", "engineVersion": ENGINE_VERSION,
            "issues": [_issue_dict(i.code, i.field, i.severity) for i in issues]}


def analyze(fit_path, plan):
    if not isinstance(plan, dict) or plan.get("kind") not in ("distance", "time"):
        return {"status": "planError", "engineVersion": ENGINE_VERSION,
                "issues": [_issue_dict("unknown_kind", "kind", "error")]}
    if plan["kind"] == "distance":
        fields = {"reps": plan.get("reps"), "work_distance_m": plan.get("target"),
                  "recovery_duration_s": plan.get("rest")}
    else:
        fields = {"reps": plan.get("reps"), "work_duration_s": plan.get("target"),
                  "recovery_duration_s": plan.get("rest")}
    result = plan_from_fields(**fields)
    if not result.ok:
        return _plan_error(result.issues)
    try:
        if plan["kind"] == "distance":
            adapted = to_segments_args(result.plan)
        else:
            adapted = to_detect_args(result.plan)
    except UnsupportedForPathError as e:
        return {"status": "planError", "engineVersion": ENGINE_VERSION,
                "issues": [_issue_dict(e.code, e.field, "error")]}
    try:
        rows = load_records(fit_path)
    except FitInputError:
        return {"status": "unreadable", "engineVersion": ENGINE_VERSION}
    if plan["kind"] == "distance":
        return _analyze_distance(fit_path, rows, plan, adapted.args)
    return _analyze_time(fit_path, rows, plan, adapted.args)


_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def started_at_utc(rows):
    ts = rows[0]["timestamp"]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    else:
        ts = ts.astimezone(timezone.utc)
    return ts.replace(microsecond=0).isoformat()


def display_date(started_at):
    d = datetime.fromisoformat(started_at).date()
    return f"{d.day} {_MONTHS[d.month - 1]} {d.year}"


def _finite_1dp(v):
    if v is None or not math.isfinite(v):
        return None
    return round(v, 1)


def build_samples(c):
    n = int(round(c["t"][-1])) + 1
    t, pace, hr = list(range(n)), [None] * n, [None] * n
    for i, sec in enumerate(c["t"]):
        s = int(round(sec))
        pace[s] = _finite_1dp(c["pace"][i])
        hr[s] = _finite_1dp(c["hr_filled"][i])
    return {"t": t, "pace": pace, "hr": hr}


def _rep_values_ok(rep):
    for key in ("timeS", "distM", "paceSKm"):
        v = rep[key]
        if v is None or not math.isfinite(v) or (key == "distM" and v <= 0):
            return False
    return True


def _rep_names(nums):
    names = [f"Rep {n}" for n in nums]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


_BOUNDARY_FLAG = re.compile(r"^Rep (\d+) (start|end): (.*)$")
_REP_FLAG = re.compile(r"^Rep (\d+): (.*)$")
_GAP_FLAG = re.compile(r"^records are missing from (\S+) to (\S+) ")


def _flag_note(flag):
    """App wording for one detect.py flag; unrecognised flags pass through."""
    m = _BOUNDARY_FLAG.match(flag)
    if m:
        what = f"Rep {m.group(1)} {m.group(2)}"
        rest = m.group(3)
        if "no clear speed change found" in rest:
            return f"{what} uses the plan timing: no clear speed change."
        if "sits at the edge of the search window" in rest:
            return f"{what} is uncertain: the moment of change is not clear."
        if "weak speed change" in rest:
            return f"{what} is uncertain: the speed change is small."
        if "recording begins while already running" in rest:
            return f"{what} may be earlier: the recording begins during a run."
        if "recording ends while still running" in rest:
            return f"{what} may be later: the recording ends during a run."
    else:
        m = _REP_FLAG.match(flag)
        if m:
            g = _GAP_FLAG.match(m.group(2))
            if g:
                return (f"Rep {m.group(1)}: data is missing from "
                        f"{g.group(1)} to {g.group(2)}.")
    return flag


def _rep_count_note(extra, missing, n_reps):
    if extra:
        word = "stretch" if extra == 1 else "stretches"
        verb = "follows" if extra == 1 else "follow"
        return f"{extra} more fast {word} {verb} Rep {n_reps}."
    if missing:
        return f"No fast stretch found for {_rep_names([int(m.split()[1]) for m in missing])}."
    return None


def _method_notes(has_est, has_laps, from_pauses):
    notes = []
    if has_est:
        notes.append("Distances marked est. are estimates.")
    if not has_laps:
        notes.append("Distances come from GPS, because the file has no lap data.")
    if from_pauses:
        notes.append("Rep times come from your watch pauses.")
    else:
        notes.append("Rep start and end times are estimated from your speed.")
    return notes


def _ok_result(rows, plan, c, contract_reps, notes, rep_check):
    samples = build_samples(c)
    started = started_at_utc(rows)
    return {
        "status": "ok",
        "engineVersion": ENGINE_VERSION,
        "title": "Workout report",
        "startedAt": started,
        "date": display_date(started),
        "plan": dict(plan),
        "durationS": len(samples["t"]) - 1,
        "samples": samples,
        "reps": contract_reps,
        "notes": notes,
        "baseNotes": list(notes),
        "repCheck": rep_check,
    }


def _analyze_time(fit_path, rows, plan, args):
    c = clean(rows)
    n, work, rest = args
    no_intervals = {"status": "noIntervals", "engineVersion": ENGINE_VERSION}
    if all(v is None for v in c["speed"]):
        return no_intervals
    work_i = int(round(work))
    rest_i = int(round(rest))
    total = n * work_i + (n - 1) * rest_i
    length = int(round(c["t"][-1])) + 1
    if total > length:
        return {"status": "planError", "engineVersion": ENGINE_VERSION,
                "issues": [{"code": "plan_longer_than_recording", "field": "plan",
                            "severity": "error"}]}
    try:
        reps, t0, fast, slow = detect_reps(c, n, work, rest)
    except SystemExit:
        raise RuntimeError(
            "the engine stopped on an input the bridge did not expect") from None
    if no_clear_intervals(reps):
        return no_intervals
    _, laps = read_watch_summary(fit_path)
    odo = watch_odometer(c, laps) if laps else None
    segs = build_segments(c, reps, odo)

    contract = []
    for k, (s, raw) in enumerate(zip(segs, reps)):
        rep = {
            "n": k + 1,
            "startS": s["start_s"],
            "endS": s["end_s"],
            "timeS": s["duration_s"],
            "distM": s["best_m"],
            "distEst": s["est_distance_m"] is not None,
            "paceSKm": s["pace_s_km"],
            "avgHr": s["avg_hr"],
            "endHr": s["end_hr"],
            "maxHr": s["max_hr"],
            "restBeforeS": s["rest_before_s"],
            "edited": False,
        }
        if not _rep_values_ok(rep):
            return no_intervals
        parts = []
        if raw["start_contrast"] is not None and raw["start_contrast"] < MIN_CONTRAST:
            parts.append("the speed change at the start is weak "
                         f"({raw['start_contrast']:.1f} m/s)")
        if raw["end_contrast"] is not None and raw["end_contrast"] < MIN_CONTRAST:
            parts.append("the speed change at the end is weak "
                         f"({raw['end_contrast']:.1f} m/s)")
        for a, b in c["gaps"]:
            if a < raw["end"] + HALF and b > raw["start"] - HALF:
                parts.append(f"records are missing from {mmss(a)} to {mmss(b)}")
        rep["uncertain"] = bool(parts)
        rep["evidence"] = "; ".join(parts)
        rep["uncertain0"] = rep["uncertain"]
        contract.append(rep)

    notes = []
    extra, missing = _rep_count_findings(c, reps, work, rest, fast, slow)
    count_note = _rep_count_note(extra, missing, len(reps))
    if count_note:
        notes.append(count_note)
    for raw in reps:
        notes += [_flag_note(f) for f in raw["flags"]]
    notes += _method_notes(any(r["distEst"] for r in contract), bool(laps), False)
    base_notes = list(notes)

    return _ok_result(rows, plan, c, contract, notes,
                      rep_check=rep_check(c, reps, work, rest, fast, slow))


def _analyze_distance(fit_path, rows, plan, args):
    reps_planned, target_m, planned_rest = args
    c = clean(rows)
    no_intervals = {"status": "noIntervals", "engineVersion": ENGINE_VERSION}
    _, laps = read_watch_summary(fit_path)
    odo = watch_odometer(c, laps) if laps else None
    segs = [describe(c, a, b, odo) for a, b in split_at_pauses(c["t"])]
    rep_no = label_stretches(segs)
    if rep_no == 0:
        return no_intervals
    rep_segs = [s for s in segs if s["label"].startswith("Rep")]

    contract = []
    prev_end = None
    for k, s in enumerate(rep_segs):
        rep = {
            "n": k + 1,
            "startS": s["start_s"],
            "endS": s["end_s"],
            "timeS": s["duration_s"],
            "distM": s["best_m"],
            "distEst": (s["est_distance_m"] is not None
                        or distance_readings(s) is not None),
            "paceSKm": s["pace_s_km"],
            "avgHr": s["avg_hr"],
            "endHr": s["end_hr"],
            "maxHr": s["max_hr"],
            "restBeforeS": (None if k == 0 else s["start_s"] - prev_end),
            "edited": False,
            "uncertain": False,
            "uncertain0": False,
            "evidence": "",
        }
        if not _rep_values_ok(rep):
            return no_intervals
        contract.append(rep)
        prev_end = s["end_s"]

    notes = []
    if rep_no != reps_planned:
        notes.append(
            f"The plan has {reps_planned:g} "
            f"{'rep' if reps_planned == 1 else 'reps'}. The file has {rep_no} "
            f"{'stretch' if rep_no == 1 else 'stretches'} of {MIN_REP_SECONDS} s or more.")
    if target_m:
        for s in rep_segs:
            if abs(s["best_m"] - target_m) > DISTANCE_TOLERANCE * target_m:
                notes.append(f"{s['label']}: about {s['best_m']:.0f} m. "
                             f"Plan: {target_m:g} m.")
    if planned_rest:
        for s in rep_segs:
            r = s["rest_before_s"]
            if r is not None and abs(r - planned_rest) > 15:
                notes.append(f"Rest before {s['label']}: {mmss(r)}. "
                             f"Plan: {mmss(planned_rest)}.")
    for s in rep_segs:
        readings = distance_readings(s)
        if readings:
            parts = ", ".join(
                f"{name} {v:.0f} m"
                for name, v in (("GPS", readings["gps_m"]),
                                ("speed readings", readings["speed_m"]),
                                ("watch laps", readings["laps_m"]))
                if v is not None)
            notes.append(f"{s['label']}: distance is uncertain. {parts}.")
        k = s["last_index"] - s["first_index"] + 1
        if s["no_gps"] > 0.05 * k:
            notes.append(f"{s['label']}: GPS position is missing for part of this rep.")
        if s["gps_jumps"]:
            notes.append(f"{s['label']}: some GPS points were ignored.")
    notes += _method_notes(segs[0]["est_distance_m"] is not None, bool(laps), True)
    found = len(contract)
    rep_check = ("more" if found > reps_planned
                 else "fewer" if found < reps_planned else None)
    return _ok_result(rows, plan, c, contract, notes, rep_check=rep_check)

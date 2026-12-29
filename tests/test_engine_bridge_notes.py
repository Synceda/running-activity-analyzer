"""Tests for the app's reliability notes wording (engine_bridge.analyze)."""
import re

import pytest

import engine_bridge
from clean_lite import mmss
from fit_builder import build_fit, square_wave

PLAN_D = {"kind": "distance", "reps": 2, "target": 1000, "rest": 180}
PLAN_T = {"kind": "time", "reps": 15, "target": 60, "rest": 60}


def dist_fit(tmp_path, name="w.fit", **kw):
    kw.setdefault("n", 200)
    kw.setdefault("speed", 3.0)
    kw.setdefault("hr", 150)
    kw.setdefault("pauses", [(100, 180)])
    kw.setdefault("laps", [(100, 300), (100, 300)])
    return build_fit(tmp_path / name, **kw)


def time_fit(tmp_path, name="w.fit", **kw):
    kw.setdefault("n", 1800)
    kw.setdefault("speed", square_wave())
    kw.setdefault("hr", 150)
    return build_fit(tmp_path / name, **kw)


# ---------- distance path: plan comparison ----------

def test_plan_count_note_distance(paused_fit):
    r = engine_bridge.analyze(paused_fit, dict(PLAN_D, reps=6))
    assert ("The plan has 6 reps. The file has 2 stretches of 30 s or more."
            in r["notes"])


def test_plan_count_note_singular(paused_fit, tmp_path):
    r = engine_bridge.analyze(paused_fit, dict(PLAN_D, reps=1))
    assert ("The plan has 1 rep. The file has 2 stretches of 30 s or more."
            in r["notes"])
    fit = dist_fit(tmp_path, n=40, pauses=[], laps=[])
    r = engine_bridge.analyze(fit, {"kind": "distance", "reps": 2,
                                    "target": 100, "rest": None})
    assert ("The plan has 2 reps. The file has 1 stretch of 30 s or more."
            in r["notes"])


def test_rep_distance_vs_plan(paused_fit):
    r = engine_bridge.analyze(paused_fit, PLAN_D)
    assert any(re.fullmatch(r"Rep \d: about \d+ m\. Plan: 1000 m\.", n)
               for n in r["notes"])


def test_rest_vs_plan(paused_fit):
    r = engine_bridge.analyze(paused_fit, dict(PLAN_D, rest=60))
    rest = r["reps"][1]["restBeforeS"]
    assert f"Rest before Rep 2: {mmss(rest)}. Plan: 1:00." in r["notes"]


# ---------- distance path: uncertainty ----------

def test_distance_uncertain_lists_all_readings(tmp_path):
    fit = dist_fit(tmp_path, laps=[(100, 300), (100, 420)])
    r = engine_bridge.analyze(fit, PLAN_D)
    note = next(n for n in r["notes"]
                if n.startswith("Rep 2: distance is uncertain."))
    assert re.search(r"GPS \d+ m, speed readings \d+ m, watch laps \d+ m\.",
                     note)


def test_distance_uncertain_omits_missing_reading(tmp_path):
    fit = dist_fit(tmp_path, laps=[], no_gps=set(range(20, 80)))
    r = engine_bridge.analyze(fit, PLAN_D)
    note = next(n for n in r["notes"]
                if n.startswith("Rep 1: distance is uncertain."))
    assert "watch laps" not in note
    assert re.search(r"GPS \d+ m, speed readings \d+ m\.", note)


def test_gps_position_missing_note(tmp_path):
    fit = dist_fit(tmp_path, laps=[], no_gps=set(range(20, 80)))
    r = engine_bridge.analyze(fit, PLAN_D)
    assert ("Rep 1: GPS position is missing for part of this rep." in r["notes"])


def test_gps_points_ignored_note(tmp_path):
    speed = lambda i: 20.0 if i == 10 else 3.0  # one impossible GPS step
    fit = dist_fit(tmp_path, speed=speed)
    r = engine_bridge.analyze(fit, PLAN_D)
    assert "Rep 1: some GPS points were ignored." in r["notes"]


# ---------- distance path: method ----------

def test_method_notes_distance(paused_fit):
    r = engine_bridge.analyze(paused_fit, PLAN_D)
    assert "Distances marked est. are estimates." in r["notes"]
    assert "Rep times come from your watch pauses." in r["notes"]


def test_method_notes_distance_no_laps(tmp_path):
    fit = dist_fit(tmp_path, laps=[])
    r = engine_bridge.analyze(fit, PLAN_D)
    assert ("Distances come from GPS, because the file has no lap data."
            in r["notes"])
    assert "Distances marked est. are estimates." not in r["notes"]


# ---------- time path ----------

def test_more_fast_stretches_note(tmp_path):
    fit = time_fit(tmp_path)
    r = engine_bridge.analyze(fit, dict(PLAN_T, reps=12))
    assert "3 more fast stretches follow Rep 12." in r["notes"]


def test_no_fast_stretch_note(tmp_path):
    fit = time_fit(tmp_path, n=1200, pauses=[(600, 600)])
    r = engine_bridge.analyze(fit, PLAN_T)
    assert "No fast stretch found for Rep 6, Rep 7 and Rep 8." in r["notes"]


def test_rep_count_note_grammar():
    assert (engine_bridge._rep_count_note(1, [], 8)
            == "1 more fast stretch follows Rep 8.")
    assert (engine_bridge._rep_count_note(0, ["Rep 7", "Rep 8"], 15)
            == "No fast stretch found for Rep 7 and Rep 8.")
    assert engine_bridge._rep_count_note(0, [], 15) is None


def test_flag_note_mappings():
    cases = [
        ("Rep 2 start: weak speed change (1.0 m/s)",
         "Rep 2 start is uncertain: the speed change is small."),
        ("Rep 2 end: sits at the edge of the search window",
         "Rep 2 end is uncertain: the moment of change is not clear."),
        ("Rep 2 start: no clear speed change found, plan timing used",
         "Rep 2 start uses the plan timing: no clear speed change."),
        ("Rep 1 start: the recording begins while already running, "
         "so the true start may be earlier",
         "Rep 1 start may be earlier: the recording begins during a run."),
        ("Rep 8 end: the recording ends while still running, "
         "so the true end may be later",
         "Rep 8 end may be later: the recording ends during a run."),
        ("Rep 3: records are missing from 4:05 to 4:20 (a 0:15 gap), "
         "so this rep's boundaries and measurements are less certain",
         "Rep 3: data is missing from 4:05 to 4:20."),
    ]
    for flag, expected in cases:
        assert engine_bridge._flag_note(flag) == expected


def test_flag_note_unknown_passes_through():
    flag = "Rep 2 start: some future flag wording"
    assert engine_bridge._flag_note(flag) == flag
    assert engine_bridge._flag_note("Rep 2: something else entirely") == \
        "Rep 2: something else entirely"


def test_time_uncertainty_notes_integration(tmp_path):
    fit = time_fit(tmp_path, n=1200, pauses=[(600, 600)])
    r = engine_bridge.analyze(fit, PLAN_T)
    assert any(n.endswith("is uncertain: the speed change is small.")
               for n in r["notes"])
    assert any(n.endswith("uses the plan timing: no clear speed change.")
               for n in r["notes"])
    assert any(re.fullmatch(r"Rep \d: data is missing from \S+ to \S+\.", n)
               for n in r["notes"])


def test_time_method_notes(tmp_path):
    fit = time_fit(tmp_path, laps=[(1800, 5000)])
    r = engine_bridge.analyze(fit, PLAN_T)
    assert "Distances marked est. are estimates." in r["notes"]
    assert "Rep start and end times are estimated from your speed." in r["notes"]


def test_time_recording_edges_notes(tmp_path):
    fit = time_fit(tmp_path)
    r = engine_bridge.analyze(fit, PLAN_T)
    assert ("Rep 1 start may be earlier: the recording begins during a run."
            in r["notes"])


# ---------- removed wording ----------

@pytest.mark.parametrize("fit_kwargs,plan", [
    ({"pauses": [(100, 180)], "laps": [(100, 300), (100, 300)]}, PLAN_D),
    ({}, PLAN_T),
])
def test_old_wording_removed(tmp_path, fit_kwargs, plan):
    if plan["kind"] == "distance":
        fit = dist_fit(tmp_path, **fit_kwargs)
    else:
        fit = time_fit(tmp_path, **fit_kwargs)
    r = engine_bridge.analyze(fit, plan)
    assert r["status"] == "ok"
    joined = "\n".join(r["notes"])
    assert "Heart rate" not in joined
    assert "manual correction" not in joined
    assert "watch reports" not in joined.lower()
    assert "no lap data, so distances come from the GPS track only" not in joined

import engine_bridge
from fit_builder import build_fit, square_wave

PLAN_T = {"kind": "time", "reps": 15, "target": 60, "rest": 60}
PLAN_D = {"kind": "distance", "reps": 2, "target": 1000, "rest": 180}


def time_fit(tmp_path, name="workout.fit", **kw):
    kw.setdefault("speed", square_wave())
    kw.setdefault("hr", 150)
    return build_fit(tmp_path / name, 1800, **kw)


def dist_fit(tmp_path, name="workout.fit"):
    return build_fit(tmp_path / name, 200, speed=3.0, hr=150,
                     pauses=[(100, 180)], laps=[(100, 300), (100, 300)])


def test_time_rep_check_more(tmp_path):
    r = engine_bridge.analyze(time_fit(tmp_path), dict(PLAN_T, reps=12))
    assert r["status"] == "ok"
    assert r["repCheck"] == "more"


def test_time_rep_check_fewer(tmp_path):
    base = square_wave()
    fit = time_fit(tmp_path, speed=lambda i: base(i) if i < 1380 else 1.0)
    r = engine_bridge.analyze(fit, dict(PLAN_T))
    assert r["status"] == "ok"
    assert r["repCheck"] == "fewer"


def test_time_rep_check_null(tmp_path):
    r = engine_bridge.analyze(time_fit(tmp_path), dict(PLAN_T))
    assert r["status"] == "ok"
    assert r["repCheck"] is None


def test_distance_rep_check_more(tmp_path):
    r = engine_bridge.analyze(dist_fit(tmp_path),
                              dict(PLAN_D, reps=1, rest=None))
    assert r["status"] == "ok"
    assert r["repCheck"] == "more"


def test_distance_rep_check_fewer(tmp_path):
    r = engine_bridge.analyze(dist_fit(tmp_path), dict(PLAN_D, reps=6))
    assert r["status"] == "ok"
    assert r["repCheck"] == "fewer"


def test_distance_rep_check_null(tmp_path):
    r = engine_bridge.analyze(dist_fit(tmp_path), dict(PLAN_D))
    assert r["status"] == "ok"
    assert r["repCheck"] is None

"""Трёхточечная относительная шкала; эмуляция не подтверждает физические углы."""
from copy import deepcopy
from decimal import Decimal
import json
import math
from pathlib import Path

import pytest

from flexglove.calib_wizard import CalibrationWizard
from flexglove.dsp.calibration import Calibration, THREE_POINT, TWO_POINT
from flexglove.dsp.normalize import bend
from test_six_sensors import Rig, OPEN, FIST


@pytest.mark.parametrize("points", [(100, 220, 900), (900, 780, 100)])
def test_knots_continuity_polarities_and_clamping(points):
    o, m, f = points
    c = Calibration(o, f, m, THREE_POINT)
    assert c.valid
    xs = [o - (f-o), o, (o+m)/2, m, (m+f)/2, f, f+(f-o)]
    assert [bend(x, c) for x in xs] == pytest.approx([0, 0, .25, .5, .75, 1, 1], abs=1e-14)
    assert bend(m - 1e-8, c) == pytest.approx(.5, abs=1e-9)
    assert bend(m + 1e-8, c) == pytest.approx(.5, abs=1e-9)
    assert bend(m, Calibration(o, f)) != pytest.approx(.5)


def capture(w, target, values, start, *, noise=0, missing=False):
    w.start(target, len(values), start)
    for k in range(1, 61):
        if missing and 25 <= k <= 30:
            continue
        for i, v in enumerate(values):
            raw = v + (noise if k % 2 else -noise)
            w.add(i, raw, raw + 123, start + k * .05)
    assert w.update(start + 3)


@pytest.mark.parametrize("points,noise,missing,grade", [
    ((100, 300, 900), 0, False, "good"),
    ((900, 300, 100), 0, False, "good"),
    ((100, 115, 160), 0, False, "weak"),
    ((100, 100, 900), 0, False, "non_monotonic"),
    ((100, 950, 900), 0, False, "non_monotonic"),
    ((900, 950, 100), 0, False, "non_monotonic"),
    ((100, 110, 900), 0, False, "short_segment"),
    ((100, 890, 900), 0, False, "short_segment"),
    ((100, 100, 100), 0, False, "flat"),
    ((100, 200, 900), 20, False, "noisy"),
    ((100, 200, 900), 0, True, "no_data"),
])
def test_measured_medians_quality_and_no_hidden_correction(points, noise, missing, grade):
    w = CalibrationWizard()
    for i, (target, value) in enumerate(zip(("open", "middle", "fist"), points)):
        capture(w, target, [value], i * 4, noise=noise, missing=missing and target == "middle")
    row, = w.summary()
    assert row["grade"] == grade
    assert row["open"] == points[0] and row["fist"] == points[2]
    assert row["middle"] == (None if missing else points[1])
    assert row["version"] == THREE_POINT
    assert row["poses"]["open"]["n"] == 60
    # Медиана сырых АЦП, не подставленная/округлённая точка и не смещённый filtered.
    if not missing:
        assert w.levels() == ([points[0]], [points[1]], [points[2]])


@pytest.mark.parametrize("middle,version", [(None, THREE_POINT), (float("nan"), THREE_POINT),
    (float("inf"), THREE_POINT), (100, THREE_POINT), (999, THREE_POINT), (200, "unknown")])
def test_invalid_persisted_calibration(middle, version):
    assert not Calibration(100, 900, middle, version).valid


def test_freshness_duplicates_end_gap_nonfinite_and_order():
    for problem in ("duplicate", "end_gap", "nonfinite", "early"):
        w = CalibrationWizard()
        w.start("open", 1, 100)
        with pytest.raises(RuntimeError):
            w.start("middle", 1, 100)
        for k in range(1, 61):
            t = 100 + k * .05
            if problem == "duplicate": t = 100.05
            if problem == "end_gap" and k > 55: continue
            if problem == "early": t = 99
            value = math.nan if problem == "nonfinite" else 200
            w.add(0, value, value, t)
        w.update(103)
        assert w.results["open"][0]["level"] is None
        with pytest.raises(RuntimeError):
            w.start("fist", 1, 104)


def test_restart_complete_wizard_without_cancel_has_consistent_snapshot():
    w = CalibrationWizard()
    for i, target in enumerate(("open", "middle", "fist")):
        capture(w, target, [100 + i * 200], i * 4)
    assert w.snapshot(12)["step"] == "review"
    w.start("open", 1, 20)
    assert w.snapshot(20)["summary"] == [] and w.capturing == "open"


def calibrate(r, opens, middles, fists):
    for target, values in zip(("open", "middle", "fist"), (opens, middles, fists)):
        r.feed(values, 10)
        r.e.wizard_start(target)
        r.feed(values, 60)


def test_mixed_versions_preserve_rejected_channels_and_restart(tmp_path):
    path = tmp_path / "cal.db"
    r = Rig(path)
    old = {"open": OPEN + [42], "fist": FIST + [142], "quality": ["good"] * 7}
    r.storage.put("calibration", old)
    mid = [OPEN[0] - 50, 650, 1250, 1900, 2300, 3200]
    try:
        calibrate(r, OPEN, mid, FIST)
        rows = r.e.wizard.summary()
        assert rows[0]["grade"] == "non_monotonic"
        r.e.wizard_save()
        saved = deepcopy(r.storage.get("calibration"))
        assert saved["open"] == old["open"] and saved["fist"] == old["fist"]
        assert saved["middle"] == [None] + mid[1:]
        assert saved["versions"] == [None] + [THREE_POINT] * 5
        assert saved["details"][1] == rows[1]
        assert r.e.channels[0].cal.context() == {"open": OPEN[0], "fist": FIST[0]}
        assert r.e.channels[1].cal.context()["middle"] == mid[1]
        with pytest.raises(RuntimeError, match="полный мастер"):
            r.e.start_calibration("open")
    finally:
        r.storage.close()
    r = Rig(path)
    try:
        r.feed([OPEN[0], *mid[1:]], 10)
        assert r.storage.get("calibration") == saved
        assert r.e.channels[0].cal.version == TWO_POINT
        assert [c.bend for c in r.e.channels] == pytest.approx([0] + [.5] * 5)
        assert r.e.gesture_input(r.clock())[1]["normalization"] == "fixed-piecewise-v1"
    finally:
        r.storage.close()


@pytest.mark.parametrize("phase", ["open", "middle", "fist", "review"])
@pytest.mark.parametrize("action", ["cancel", "disconnect", "restart"])
def test_incomplete_or_cancelled_measurements_never_write(tmp_path, phase, action):
    r = Rig(tmp_path / "cancel.db")
    old = {"open": OPEN, "fist": FIST, "middle": [300, 700, 1200, 2000, 2200, 3100],
           "versions": [THREE_POINT] * 6, "quality": ["good"] * 6}
    r.storage.put("calibration", old)
    try:
        for target, values in zip(("open", "middle", "fist"), (OPEN, old["middle"], FIST)):
            r.feed(values, 10)
            r.e.wizard_start(target)
            r.feed(values, 20 if target == phase else 60)
            if target == phase: break
        if action == "cancel": r.e.wizard_cancel()
        elif action == "disconnect": r.e.on_source_status(kind=None, connected=False)
        else:
            r.storage.close()
            r = Rig(tmp_path / "cancel.db")
        with pytest.raises(RuntimeError): r.e.wizard_save()
        assert r.storage.get("calibration") == old
    finally:
        r.storage.close()


def test_all_bad_save_is_noop(tmp_path):
    r = Rig(tmp_path / "bad.db")
    old = {"open": OPEN, "fist": FIST}
    r.storage.put("calibration", old)
    try:
        calibrate(r, OPEN, OPEN, FIST)
        with pytest.raises(RuntimeError, match="Нет качественных"):
            r.e.wizard_save()
        assert r.storage.get("calibration") == old
    finally:
        r.storage.close()


def test_old_reference_unchanged_new_scale_requires_explicit_retraining(tmp_path):
    path = tmp_path / "gestures.db"
    r = Rig(path)
    try:
        r.storage.put("calibration", {"open": OPEN, "fist": FIST})
        pose = [(o + f) / 2 for o, f in zip(OPEN, FIST)]
        id_ = r.train("Исходный эталон", pose, "none")
        old, = deepcopy(r.storage.gestures())
        assert old["context"]["normalization"] == "fixed-linear-v1"
        assert all(set(c["calibration"]) == {"open", "fist"} for c in old["context"]["channels"])
        assert r.e.gestures.compatible(old)
        mid = [o + .3 * (f - o) for o, f in zip(OPEN, FIST)]
        calibrate(r, OPEN, mid, FIST)
        r.e.wizard_save()
        r.feed(mid, 12)
        assert r.storage.gestures() == [old]
        assert not r.e.gestures.compatible(old)
        r.e.train_gesture("Переобучен явно", template_id=id_)
        r.feed(mid, 24)
        new, = r.storage.gestures()
        assert new["id"] == id_ and new["reference"] == pytest.approx([.5] * 6)
        assert new["context"]["normalization"] == "fixed-piecewise-v1"
        assert all(c["calibration"] == {"open": o, "middle": m, "fist": f, "version": THREE_POINT}
                   for c, o, m, f in zip(new["context"]["channels"], OPEN, mid, FIST))
    finally:
        r.storage.close()
    r = Rig(path)
    try:
        r.feed(mid, 12)
        assert r.storage.gestures() == [new] and r.e.gestures.compatible(new)
        changed = deepcopy(r.storage.get("calibration"))
        changed["middle"][0] += 1
        r.storage.put("calibration", changed)
        r.e._load_calibration()
        r.feed(mid)
        assert not r.e.gestures.compatible(new)
        assert r.storage.gestures() == [new]
    finally:
        r.storage.close()


def test_real_recording_calculation_regression_without_angle_claims():
    fixture = json.loads((Path(__file__).parent / "fixtures/lisa_recording.json").read_text(encoding="utf-8"))
    assert fixture["sha256"] == "20ee5271e8dc1fcba7d404c58084cb967df8c52106bd22be2725818de1334792"
    o, m, f = fixture["calibration_adc"]
    assert (o, m, f) == (0, 88.5, 259)  # Только конкретная запись; не настройки по умолчанию.
    c = Calibration(o, f, m, THREE_POINT)
    knots = [(Decimal(str(x)), Decimal(str(y))) for x, y in zip((o,m,f), (0,.5,1))]
    assert len(fixture["measurements"]) == 412
    for row in fixture["measurements"]:
        x = Decimal(str(row["adc_raw"]))
        if x <= knots[0][0]: expected = Decimal(0)
        elif x >= knots[-1][0]: expected = Decimal(1)
        else:
            (x0,y0),(x1,y1) = next((a,b) for a,b in zip(knots,knots[1:]) if a[0] <= x <= b[0])
            expected = y0 + (x-x0) * (y1-y0)/(x1-x0)
        assert bend(row["adc_raw"], c) == pytest.approx(float(expected), abs=1e-14)
    assert bend(m, c) == .5 and bend(m, Calibration(o, f)) == pytest.approx(88.5/259)

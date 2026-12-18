"""Шесть независимых сенсоров: API, сохранность данных, 20 Гц и реальные пути ядра.

Это эмуляция потока и звуковой очереди, без перчатки и звукового устройства.
"""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from flexglove.app import create_app
from flexglove.engine import Engine
from flexglove.sensor_profile import DEFAULT_JOINT_MAP, JOINT_VERSION, LEGACY_VERSION
from flexglove.storage import Storage
from serial_helpers import Clock

WEB = Path(__file__).resolve().parents[1] / "flexglove/web"
OPEN = [200, 500, 1000, 1700, 2500, 3300]
FIST = [900, 1100, 1800, 2300, 2000, 3000]  # включая две обратные полярности


class AudioStub:
    def __init__(self):
        self.jobs = []

    def stop(self):
        pass

    def available(self, audio):
        return False

    def snapshot(self):
        return {"queue": [], "results": []}

    def enqueue(self, gesture_id, audio):
        self.jobs.append((gesture_id, audio))
        return {"status": "unavailable", "message": "Без устройства"}


class Rig:
    def __init__(self, path):
        self.storage = Storage(path)
        self.clock = Clock()
        self.audio = AudioStub()
        self.e = Engine(self.storage, path.parent, clock=self.clock, audio=self.audio)
        self.e.set_pipeline("custom", [{"type": "ema", "alpha": 1}])
        self.e.on_source_status(kind="serial", connected=True)
        self.e.set_serial_format("esp32-timestamp")
        self.ms = 100000

    def feed(self, values, n=1):
        for _ in range(n):
            self.clock.now = round(self.clock.now + .05, 8)
            self.ms += 50
            self.e.on_raw(";".join(map(str, [self.ms, *values])) + "\r\n", serial_format="esp32-timestamp")
            self.e.tick(self.clock())
        return self

    def train(self, name, pose, effect):
        self.feed(pose, 12)
        self.e.train_gesture(name, effect=effect)
        self.feed(pose, 21)
        assert self.e.gestures.training_result["status"] == "saved"
        return self.e.gestures.training_result["id"]


def test_new_profile_and_existing_settings_are_distinct_after_restart(tmp_path):
    db = tmp_path / "new.db"
    with TestClient(create_app(db)) as c:
        s = c.get("/api/state").json()
        assert s["pose_version"] == JOINT_VERSION and s["joint_map"] == DEFAULT_JOINT_MAP
        assert s["channels"] == [] and s["n_channels"] == 0
    with TestClient(create_app(db)) as c:
        assert c.get("/api/state").json()["pose_version"] == JOINT_VERSION
    old = tmp_path / "old.db"
    storage = Storage(old)
    original_map = ["index", "middle", "thumb"]
    storage.put("finger_map", original_map)
    storage.put("calibration", {"open": OPEN, "fist": FIST})
    storage.set_binding("01", "light")
    storage.close()
    with TestClient(create_app(old)) as c:
        s = c.get("/api/state").json()
        assert s["pose_version"] == LEGACY_VERSION
        assert s["finger_map"][:3] == original_map
        assert c.post("/api/settings", json={"pose_version": JOINT_VERSION}).status_code == 200
    storage = Storage(old)
    assert storage.get("finger_map") == original_map
    assert storage.get("calibration") == {"open": OPEN, "fist": FIST}
    assert storage.bindings() == {"01": "light"}
    storage.close()


@pytest.mark.parametrize("bad", [
    [DEFAULT_JOINT_MAP[0]] * 6,
    DEFAULT_JOINT_MAP[:5],
    [{"finger": "ring", "joint": 1}] + [None] * 5,
    [{"finger": "thumb", "joint": True}] + [None] * 5,
    [{"finger": "thumb", "joint": 4}] + [None] * 5,
    [{"finger": "index", "joint": 1, "extra": 1}] + [None] * 5,
])
def test_assignment_api_rejects_bad_maps_without_partial_writes(tmp_path, bad):
    with TestClient(create_app(tmp_path / "api.db")) as c:
        assert c.post("/api/settings", json={"joint_map": bad, "effects_enabled": False}).status_code == 400
        state = c.get("/api/state").json()
        assert state["joint_map"] == DEFAULT_JOINT_MAP and state["effects_enabled"]


def test_assignment_and_effect_preferences_persist(tmp_path):
    db = tmp_path / "map.db"
    mapping = [{"finger": "thumb", "joint": 1}, None, *DEFAULT_JOINT_MAP[2:]]
    with TestClient(create_app(db)) as c:
        assert c.post("/api/settings", json={"joint_map": mapping, "effects_enabled": False}).status_code == 200
    with TestClient(create_app(db)) as c:
        s = c.get("/api/state").json()
        assert s["joint_map"] == mapping and s["effects_enabled"] is False


def test_calibration_six_independent_ranges_at_20hz(tmp_path):
    r = Rig(tmp_path / "cal.db")
    try:
        r.feed(OPEN, 10)
        r.e.wizard_start("open")
        r.feed(OPEN, 60)
        assert r.e.wizard.step == "open_done"
        assert all(x["n"] == 60 for x in r.e.wizard.results["open"])
        middle = [(o + f) / 2 for o, f in zip(OPEN, FIST)]
        r.feed(middle, 10)
        r.e.wizard_start("middle")
        r.feed(middle, 60)
        r.feed(FIST, 10)  # подготовка не входит в измерение
        r.e.wizard_start("fist")
        r.feed(FIST, 60)
        assert [x["grade"] for x in r.e.wizard.summary()] == ["good"] * 6
        assert r.e.wizard_save()["valid_channels"] == 6
        r.feed([o + (f - o) * p for o, f, p in zip(OPEN, FIST, [.1, .2, .3, .4, .5, .6])])
        assert [ch.bend for ch in r.e.channels] == pytest.approx([.1, .2, .3, .4, .5, .6])
        assert r.storage.get("calibration")["open"] == OPEN
        assert r.storage.get("calibration")["fist"] == FIST
    finally:
        r.storage.close()


@pytest.mark.parametrize("interruption", ["disconnect", "silence", "counter-reset", "layout"])
@pytest.mark.parametrize("phase", ["open", "middle", "fist"])
def test_interrupted_calibration_never_replaces_working_data(tmp_path, interruption, phase):
    r = Rig(tmp_path / "gap.db")
    saved = {"open": OPEN, "fist": FIST}
    r.storage.put("calibration", saved)
    try:
        r.feed(OPEN, 10)
        r.e.wizard_start("open")
        if phase != "open":
            middle = [(o + f) / 2 for o, f in zip(OPEN, FIST)]
            r.feed(OPEN, 60).feed(middle, 10)
            r.e.wizard_start("middle")
            if phase == "fist":
                r.feed(middle, 60).feed(FIST, 10)
                r.e.wizard_start("fist")
        r.feed(FIST if phase == "fist" else OPEN, 20)
        if interruption == "disconnect":
            r.e.on_source_status(kind=None, connected=False)
        elif interruption == "silence":
            r.clock.now += .2
            r.e.tick(r.clock())
        elif interruption == "counter-reset":
            r.ms = 0
            r.feed(OPEN)
        else:
            r.e.on_raw("1;2;3")
        assert r.e.wizard.step == "idle" and r.e.wizard.capture is None
        with pytest.raises(RuntimeError):
            r.e.wizard_save()
        assert r.storage.get("calibration") == saved
    finally:
        r.storage.close()


def test_partial_calibration_preserves_bad_and_disconnected_channel_levels(tmp_path):
    r = Rig(tmp_path / "partial.db")
    r.storage.put("calibration", {"open": OPEN + [42], "fist": FIST + [142]})
    try:
        r.feed(OPEN, 10)
        r.e.wizard_start("open")
        r.feed(OPEN, 60)
        pose = [OPEN[0], OPEN[1] + 30, *FIST[2:]]
        middle = [(o + f) / 2 for o, f in zip(OPEN, pose)]
        r.feed(middle, 10)
        r.e.wizard_start("middle")
        r.feed(middle, 60)
        r.feed(pose, 10)
        r.e.wizard_start("fist")
        r.feed(pose, 60)
        assert [x["grade"] for x in r.e.wizard.summary()][:2] == ["flat", "weak"]
        r.e.wizard_save()
        cal = r.storage.get("calibration")
        assert cal["fist"] == [FIST[0], OPEN[1] + 30, *FIST[2:], 142]
        assert cal["open"] == OPEN + [42]
        assert r.e.snapshot()["channels"][1]["quality"] == "weak"
    finally:
        r.storage.close()


def test_missing_assigned_channels_block_training_but_unused_do_not(tmp_path):
    r = Rig(tmp_path / "missing.db")
    try:
        r.storage.put("calibration", {"open": OPEN, "fist": FIST})
        r.feed(OPEN[:1])
        with pytest.raises(ValueError, match="S1–S6"):
            r.e.train_gesture("Не хватает данных")
        r.e.set_settings(joint_map=[DEFAULT_JOINT_MAP[0]] + [None] * 5)
        r.train("Один измеренный сустав", [OPEN[0]], "none")
        t, = r.storage.gestures()
        assert len(t["reference"]) == 1 and t["context"]["channels"][0]["joint"] == 1
        r.clock.now += 2
        assert r.e.snapshot()["channels"][0]["bend"] is None
    finally:
        r.storage.close()


def test_three_learned_poses_events_and_legacy_templates_after_restart(tmp_path):
    db = tmp_path / "poses.db"
    r = Rig(db)
    r.storage.put("calibration", {"open": OPEN, "fist": FIST})
    attention = OPEN[:3] + FIST[3:]
    talk, together = OPEN, FIST
    poses = [("Внимание", attention, "attention"), ("Говорим", talk, "talk"), ("Вместе", together, "together")]
    try:
        assert r.storage.gestures() == []
        for name, pose, effect in poses:
            r.train(name, pose, effect)
        templates = r.storage.gestures()
        legacy = deepcopy(templates[0])
        legacy["id"] = "legacy"
        legacy["context"].pop("pose_version")
        for c in legacy["context"]["channels"]:
            c.pop("joint")
        r.storage.save_gesture(legacy)
        r.e.gestures.reload()
        for name, pose, effect in poses:
            r.feed([o + .5 * (f - o) for o, f in zip(OPEN, FIST)], 22)
            r.feed(pose, 45)
            ev = r.e.gestures.last_event
            assert ev["effect"] == effect
            seq = ev["sequence"]
            r.feed(pose, 50)
            assert r.e.gestures.sequence == seq
        assert r.e.gestures.sequence == 3 and len(r.audio.jobs) == 3
        assert all(audio is None for _, audio in r.audio.jobs)
        r.e.on_source_status(kind=None, connected=False)
        r.e.on_source_status(kind="serial", connected=True)
        r.feed(together, 50)
        assert r.e.gestures.sequence == 3
        r.e.edit_gesture(templates[0]["id"], name="Переименован")
        assert r.storage.gestures()[0]["effect"] == "attention"
        r.e.edit_gesture(templates[0]["id"], effect="none")
        assert r.storage.gestures()[0]["effect"] == "none"
    finally:
        r.storage.close()
    storage = Storage(db)
    try:
        assert len(storage.gestures()) == 4
        e = Engine(storage, tmp_path, clock=Clock(), audio=AudioStub())
        assert e.pose_version == JOINT_VERSION
        assert storage.gestures()[-1] == legacy  # никакой миграции старого эталона
        assert e.gestures.last_event is None
    finally:
        storage.close()


def test_effect_cursor_and_chart_ranges_in_node():
    script = r"""
      const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
      global.window={};vm.runInThisContext(fs.readFileSync(process.argv[1]+'/effects.js','utf8'));
      const c=new window.GestureEventCursor();
      const state=(sequence,session='A',connected=true)=>({gesture_system:{session,triggered:sequence?{sequence,effect:'attention'}:null},source:{kind:'serial',connected}});
      assert.equal(c.accept(state(5)),null); // первый снимок не воспроизводит прошлое
      assert.equal(c.accept(state(5)),null);
      assert.equal(c.accept(state(6)).sequence,6);
      assert.equal(c.accept(state(6)),null);
      assert.equal(c.accept(state(4)),null); // запоздалый снимок не откатывает курсор
      assert.equal(c.accept(state(0)),null); // снимок без события тоже
      assert.equal(c.accept(state(6)),null);
      c.reset(); assert.equal(c.accept(state(7)),null); // переподключение WS
      assert.equal(c.accept(state(7,'B')),null); // перезапуск сервера
      assert.equal(c.accept(state(7,'B',false)),null);
      assert.equal(c.accept(state(8,'B')),null); // первый снимок нового источника
      assert.equal(c.accept(state(9,'B')).sequence,9);
      global.matchMedia=()=>({matches:false,addEventListener(){}});
      global.document={hidden:false,addEventListener(){},createElement:()=>({style:{setProperty(){}},addEventListener(){},remove(){}})};
      const host={append(){}}, fx=new window.GestureEffects(host);
      const frame=sequence=>({...state(sequence),effects_enabled:true});
      fx.update(frame(0));
      for(let i=1;i<20;i++)fx.update(frame(i));
      assert.equal(fx.particles.size,18); // быстро пришедшие события не раздувают DOM
      fx.clear(); assert.equal(fx.particles.size,0);
      fx.update({...frame(20),effects_enabled:false});
      fx.update(frame(20)); assert.equal(fx.particles.size,0); // включение не повторяет событие
      fx.motion.matches=true;fx.update(frame(21));assert.equal(fx.particles.size,0);
      fx.motion.matches=false;
      let previewSequence=30;
      for (const mode of ['reference_view','relative_view']) {
        const s=frame(++previewSequence);s.source[mode]=true;
        fx.update(s);assert.equal(fx.particles.size,0);
        delete s.source[mode];fx.update(s);assert.equal(fx.particles.size,0);
      }
      const none=frame(40);none.gesture_system.triggered.effect='none';
      fx.update(none);assert.equal(fx.particles.size,0);
      fx.update(frame(40));assert.equal(fx.particles.size,0); // назначение не повторяет эпизод
      vm.runInThisContext(fs.readFileSync(process.argv[1]+'/chart.js','utf8'));
      const h=Object.create(window.LaneChart.prototype);
      h.cal=[{open:200,fist:900},{open:500,fist:1100},{open:1000,fist:1800},
        {open:1700,fist:2300},{open:2500,fist:2000},{open:3300,fist:3000}];
      const expected=[[95,1005],[410,1190],[880,1920],[1610,2390],[1925,2575],[2955,3345]];
      for(let i=0;i<6;i++)assert.deepEqual(h.rawRange(i,[]),expected[i]);
      h.cal=[{open:200,fist:201},{}];
      assert.deepEqual(h.rawRange(0,[]),[0,4095]);
      assert.deepEqual(h.rawRange(1,[{raw:[null,220],filt:[null,221]}]),[0,4095]);
    """
    res = subprocess.run(["node", "-e", script, str(WEB)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("ble", [False, True])
def test_missing_tagged_channels_never_shift_joint_assignments(tmp_path, ble):
    r = Rig(tmp_path / "tagged.db")
    try:
        if ble:
            r.e.on_raw("500", tag=1)
        else:
            r.e.on_raw("S2:500")
        s = r.e.snapshot()
        assert s["n_channels"] == 6
        assert [c["raw"] for c in s["channels"]] == [None, 500, None, None, None, None]
        assert [c["bend"] for i, c in enumerate(s["channels"]) if i != 1] == [None] * 5
        assert all(c["bit"] is None for i, c in enumerate(s["channels"]) if i != 1)
        if ble:
            r.e.on_raw("200", tag=0)
        else:
            r.e.on_raw("S1:200")
        assert [c.raw for c in r.e.channels][:2] == [200, 500]
        assert r.e.joint_map == DEFAULT_JOINT_MAP
    finally:
        r.storage.close()


def test_insufficient_legacy_capture_does_not_replace_calibration(tmp_path):
    r = Rig(tmp_path / "short.db")
    saved = {"open": OPEN, "fist": FIST}
    r.storage.put("calibration", saved)
    try:
        r.feed(OPEN, 10)
        r.e.start_calibration("open")
        r.feed([500] * 6, 1)
        r.clock.now += 2
        r.e.tick(r.clock())
        assert r.storage.get("calibration") == saved
    finally:
        r.storage.close()


def test_default_demo_uses_six_channels_and_allows_training(tmp_path):
    with TestClient(create_app(tmp_path / "demo.db", demo=True)) as c:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            s = c.get("/api/state").json()
            if s["n_channels"] == 6 and s["orientation"] and not s["orientation"]["calibrating"]:
                break
            time.sleep(.05)
        assert s["pose_version"] == JOINT_VERSION and s["n_channels"] == 6
        assert c.post("/api/gestures/train", json={"name": "Шесть суставов", "effect": "none"}).status_code == 200
        assert c.post("/api/gestures/cancel").status_code == 200

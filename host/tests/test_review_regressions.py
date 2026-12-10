"""Регрессии проверки PR 14/15; только временные БД и имитированные источники."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sqlite3

import pytest
from fastapi.testclient import TestClient

from flexglove.app import create_app
from flexglove.engine import Engine
from flexglove.imu import MOUNT_PRESETS
from flexglove.sensor_profile import DEFAULT_JOINT_MAP
from flexglove.storage import Storage
from serial_helpers import Clock


def test_dialog_ignores_delayed_other_attempt_even_with_same_name():
    source = (Path(__file__).parents[1] / "flexglove/web/app.js").read_text(encoding="utf-8")
    function = source[source.index("  function updateGestureDialog("):source.index("  async function closeGestureDialog(")]
    script = """
      const assert=require('node:assert/strict');
      const elements=new Map();
      const $=key=>{if(!elements.has(key))elements.set(key,{});return elements.get(key);};
      const thumbnails=new Map(), thumbnailKey=t=>t.id;
      let disposed=0, stopGesturePreview=()=>disposed++;
      let gestureDialog={started:true,attemptId:'B'};
    """ + function + """
      const stale={training:{attempt_id:'A',name:'Одинаковое имя',progress:.5},training_result:null,templates:[]};
      updateGestureDialog(stale);
      updateGestureDialog({training:null,training_result:{attempt_id:'A',status:'saved',id:'template-A'},templates:[]});
      assert.equal(gestureDialog.saved,undefined);assert.equal(gestureDialog.started,true);
      assert.equal(gestureDialog.id,undefined);assert.equal(disposed,0);
      updateGestureDialog({training:null,training_result:{attempt_id:'B',status:'saved',id:'template-B'},templates:[]});
      assert.equal(gestureDialog.saved,true);assert.equal(gestureDialog.id,'template-B');
      assert.equal(disposed,1);
      // Поздний прогресс и ошибка A не отменяют уже полученный результат B.
      updateGestureDialog(stale);
      updateGestureDialog({training:null,training_result:{attempt_id:'A',status:'error',message:'old'},templates:[]});
      assert.equal(gestureDialog.id,'template-B');assert.equal(gestureDialog.started,false);
      console.log(JSON.stringify({id:gestureDialog.id,disposed}));
    """
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"id": "template-B", "disposed": 1}


def test_training_attempt_roundtrip_api_and_cancel_scope(tmp_path):
    db = tmp_path / "attempts.db"
    storage = Storage(db)
    storage.put("pose_version", "finger-bend-v1")
    storage.put("calibration", {"open": [100], "fist": [300]})
    storage.close()
    app = create_app(db)
    ids = []
    with TestClient(app) as c:
        e, clock = app.state.flex.engine, Clock()
        e.clock = clock
        e.set_pipeline("custom", [{"type": "ema", "alpha": 1}])
        e.on_source_status(kind="serial", connected=True)

        def feed(value, n=1):
            for _ in range(n):
                clock.now = round(clock.now + .02, 8)
                e.on_raw(str(value))
                e.tick(clock())

        for i, value in enumerate((120, 200, 280)):
            feed(value, 20)
            attempt = f"attempt-{i}"
            r = c.post("/api/gestures/train", json={"name": "Одинаковое имя", "attempt_id": attempt})
            assert r.status_code == 200 and r.json()["training"]["attempt_id"] == attempt
            assert c.get("/api/state").json()["gesture_system"]["training"]["attempt_id"] == attempt
            c.post("/api/gestures/cancel", json={"attempt_id": "previous-attempt"})
            assert e.gestures.training["attempt_id"] == attempt
            feed(value, 52)
            result = c.get("/api/state").json()["gesture_system"]["training_result"]
            assert result["status"] == "saved" and result["attempt_id"] == attempt
            ids.append(result["id"])
            saved = next(t for t in e.storage.gestures() if t["id"] == result["id"])
            assert saved["reference"] == pytest.approx([(value-100)/200], abs=1e-10)
        assert len(set(ids)) == 3
        c.post("/api/gestures/cancel", json={"attempt_id": "cancel-before-post"})
        rejected = c.post("/api/gestures/train", json={"name": "Отложенный", "attempt_id": "cancel-before-post"})
        assert rejected.status_code == 409 and rejected.json()["attempt_id"] == "cancel-before-post"
        assert e.gestures.training is None and len(e.storage.gestures()) == 3
        # Повторное обучение того же id имеет отдельную попытку, имя не меняется.
        feed(240, 20)
        r = c.post("/api/gestures/train", json={"name": "Одинаковое имя", "template_id": ids[0], "attempt_id": "retrain"})
        assert r.json()["training"]["attempt_id"] == "retrain"
        c.post("/api/gestures/cancel", json={"attempt_id": "retrain"})
        assert e.gestures.training_result["attempt_id"] == "retrain"
        assert e.gestures.training_result["status"] == "error"
        assert e.storage.gestures()[0]["reference"] == pytest.approx([.1])
        bad = c.post("/api/gestures/train", json={"name": " ", "attempt_id": "error-attempt"})
        assert bad.status_code == 409 and bad.json()["attempt_id"] == "error-attempt"
    with TestClient(create_app(db)) as c:
        templates = c.get("/api/state").json()["gesture_system"]["templates"]
        assert [t["id"] for t in templates] == ids
        assert [t["reference"] for t in templates] == [[.1], [.5], [.9]]


@pytest.mark.parametrize("invalid", [
    {"imu_mount": "not-a-mount"},
    {"joint_map": [None]},
    {"finger_map": ["not-a-finger"]},
    {"hand": "not-a-hand"},
    {"pose_version": "not-a-version"},
    {"debounce_ms": -1},
    {"channel_roles": [{"cmd": "not-a-bool"}]},
])
def test_rejected_settings_preserve_memory_database_and_imu(tmp_path, invalid):
    db = tmp_path / "settings.db"
    app = create_app(db)
    with TestClient(app) as c:
        # Реальное состояние IMU, которое нельзя сбросить отклонённым запросом.
        e = app.state.flex.engine
        e.imu_tracker.count = 37
        e.imu_tracker.bias = (.1, .2, .3)
        e.imu_tracker.heading0 = 12
        before = c.get("/api/state").json()
        imu = deepcopy(e.imu_tracker.__dict__)
        imu_filter, imu_clock, imu_rest = e.imu_tracker.filter, e.imu_tracker.clock, e.imu_tracker.rest
        roles = deepcopy(e._stored_roles)
        settings = list(e.storage._db.execute("SELECT key,value FROM settings ORDER BY key"))
        request = {"effects_enabled": False, "pose_version": "finger-bend-v1",
                   "joint_map": [None, *DEFAULT_JOINT_MAP[1:]], "finger_map": ["index"],
                   "debounce_ms": 123, "channel_roles": [{"cmd": False, "grip": False}],
                   "hand": "left", "imu_mount": next(iter(MOUNT_PRESETS))}
        request.update(invalid)
        assert c.post("/api/settings", json=request).status_code in (400, 422)
        after = c.get("/api/state").json()
        for key in ("effects_enabled", "pose_version", "joint_map", "finger_map", "debounce_ms", "hand"):
            assert after[key] == before[key], key
        assert e.imu_tracker.count == imu["count"]
        assert e.imu_tracker.bias == imu["bias"] and e.imu_tracker.heading0 == imu["heading0"]
        assert e.imu_tracker.mount == imu["mount"] and e.imu_tracker.matrix == imu["matrix"]
        assert e.imu_tracker.filter is imu_filter and e.imu_tracker.clock is imu_clock and e.imu_tracker.rest is imu_rest
        assert e._stored_roles == roles
        assert list(e.storage._db.execute("SELECT key,value FROM settings ORDER BY key")) == settings
    with TestClient(create_app(db)) as c:
        after = c.get("/api/state").json()
        for key in ("effects_enabled", "pose_version", "joint_map", "finger_map", "debounce_ms", "hand"):
            assert after[key] == before[key], key


def test_settings_transaction_rolls_back_sql_error_before_changing_memory(tmp_path):
    storage = Storage(tmp_path / "transaction.db")
    e = Engine(storage, tmp_path)
    before = e.snapshot()
    rows = list(storage._db.execute("SELECT key,value FROM settings ORDER BY key"))
    storage._db.execute("""CREATE TRIGGER reject_effects BEFORE INSERT ON settings
        WHEN NEW.key='effects_enabled' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test failure"):
        e.set_settings(joint_map=[None, *DEFAULT_JOINT_MAP[1:]], pose_version="finger-bend-v1", effects_enabled=False)
    assert list(storage._db.execute("SELECT key,value FROM settings ORDER BY key")) == rows
    assert e.joint_map == before["joint_map"] and e.pose_version == before["pose_version"]
    assert e.effects_enabled == before["effects_enabled"]
    storage.close()


def test_combined_valid_settings_survive_restart(tmp_path):
    db = tmp_path / "combined.db"
    request = {"effects_enabled": False, "pose_version": "finger-bend-v1", "hand": "left",
               "joint_map": [None, *DEFAULT_JOINT_MAP[1:]], "finger_map": ["index", "thumb", "middle", "ring", "pinky"],
               "debounce_ms": 123, "channel_roles": [{"cmd": False, "grip": False}],
               "imu_mount": next(iter(MOUNT_PRESETS))}
    app = create_app(db)
    with TestClient(app) as c:
        response = c.post("/api/settings", json=request)
        assert response.status_code == 200
        for key in request.keys() - {"channel_roles"}:
            assert response.json()[key] == request[key]
        # Ответ показывает роли только существующих входов. После смены профиля
        # новый кадр заново создаёт каналы; проверяем и сохранённую, и живую роль.
        e = app.state.flex.engine
        assert e._stored_roles[0] == request["channel_roles"][0]
        e.on_source_status(kind="serial", connected=True)
        e.on_raw("200")
        assert c.get("/api/state").json()["roles"][0] == request["channel_roles"][0]
    app = create_app(db)
    with TestClient(app) as c:
        app.state.flex.engine.on_source_status(kind="serial", connected=True)
        app.state.flex.engine.on_raw("200")
        state = c.get("/api/state").json()
        for key in request.keys() - {"imu_mount", "channel_roles"}:
            assert state[key] == request[key]
        assert state["roles"][0] == request["channel_roles"][0]
        assert app.state.flex.engine.imu_tracker.mount == request["imu_mount"]


@pytest.mark.parametrize("stream", ["text", "ble", "positional"])
def test_representation_roundtrip_rebuilds_channels_and_cancels_training(tmp_path, stream):
    storage = Storage(tmp_path / "channels.db")
    storage.put("pose_version", "finger-bend-v1")
    storage.put("finger_map", ["index", "thumb"])
    storage.put("calibration", {"open": [100, 150], "fist": [300, 450]})
    clock = Clock()
    e = Engine(storage, tmp_path, clock=clock)
    e.on_source_status(kind="ble" if stream == "ble" else "serial", connected=True)

    def feed():
        clock.now += .02
        if stream == "text":
            e.on_raw("S2:200")
        elif stream == "ble":
            e.on_raw("200", tag=1)
        else:
            e.on_raw("200;250")
        e.tick(clock())

    try:
        feed()
        before = deepcopy(e.gesture_input(clock())[1])
        e.train_gesture("A")
        e.set_settings(pose_version="joints-v1")
        assert e.gestures.training is None
        assert e.gestures.since is None and e.gestures.gated
        feed()
        assert len(e.channels) == (2 if stream == "positional" else 6)
        e.set_settings(pose_version="finger-bend-v1")
        feed()
        assert len(e.channels) == (2 if stream == "positional" else 1)
        assert e.tag_order == ([2] if stream == "text" else [1] if stream == "ble" else [])
        assert e.gesture_input(clock())[0] is not None
        assert e.gesture_input(clock())[1] == before
        assert not e.gestures.last_event
        assert e.audio.snapshot()["queue"] == []
        e.train_gesture("B")
        for _ in range(52):
            feed()
        result = e.gestures.training_result
        assert result["status"] == "saved"
        saved = next(t for t in storage.gestures() if t["id"] == result["id"])
        assert saved["name"] == "B" and saved["context"] == before
        assert len(saved["reference"]) == len(e.channels)
        # Удержанная сохранённая поза не срабатывает после ещё одного переключения.
        e.gestures.since = (saved["id"], clock())
        e.gestures.progress = .5
        e.set_settings(pose_version="joints-v1")
        assert e.gestures.since is None and e.gestures.progress == 0
        feed()
        e.set_settings(pose_version="finger-bend-v1")
        for _ in range(100):
            feed()
        assert not e.gestures.last_event and e.audio.snapshot()["queue"] == []
        assert storage.get("finger_map") == ["index", "thumb"]
        assert storage.get("calibration") == {"open": [100, 150], "fist": [300, 450]}
    finally:
        storage.close()

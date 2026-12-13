import time

import pytest
import serial

from fastapi.testclient import TestClient

from flexglove.app import create_app
from flexglove.storage import Storage


def wait(c, cond, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = c.get("/api/state").json()
        if cond(st):
            return st
        time.sleep(0.05)
    return st


def test_demo_flow(tmp_path):
    with_legacy = Storage(tmp_path / "t.db")
    with_legacy.put("pose_version", "finger-bend-v1")
    with_legacy.close()
    app = create_app(tmp_path / "t.db", demo=True)
    with TestClient(app) as c:
        assert c.get("/api/ping").json()["app"] == "flexglove"
        assert [a["id"] for a in c.get("/api/meta").json()["actions"]] == ["arm", "hold", "light"]
        assert c.post("/api/bindings", json={"combo": "00000", "action_id": "arm"}).status_code == 400
        c.post("/api/bindings", json={"combo": "01100", "action_id": "light"})
        st = wait(c, lambda s: s["n_channels"] == 5 and s["mode"] == "values")
        assert st["n_channels"] == 5
        time.sleep(0.8)                                   # автокалибровка: покой
        c.post("/api/mock", json={"bits": "01100"})
        st = wait(c, lambda s: s["combo"] == "01100")
        assert st["combo"] == "01100" and not st["actions"]["light"]
        assert not st["gesture_system"]["legacy_commands_enabled"]
        assert st["bindings"] == {"01100": "light"}
        # управление захватом: разрешить и сжать кисть
        c.post("/api/mock", json={"bits": "00000"})
        wait(c, lambda s: s["combo"] == "00000")
        c.post("/api/actions/arm/toggle")
        c.post("/api/mock", json={"bends": [1, 1, 1, 1, 1]})
        st = wait(c, lambda s: s["controller"]["command"] > 0.8)
        assert st["controller"]["state"] == "active" and st["controller"]["command"] <= 0.9 + 1e-6
        with c.websocket_connect("/ws") as ws:
            assert "controller" in ws.receive_json()


@pytest.mark.parametrize("n", range(1, 7))
def test_serial_format_api_and_persistence(tmp_path, monkeypatch, n):
    ports = []

    def open_port(port, baud, timeout):
        transport = serial.serial_for_url("loop://", baudrate=baud, timeout=timeout)
        ports.append(transport)
        return transport

    monkeypatch.setattr("flexglove.sources.serial_src.serial.Serial", open_port)
    db = tmp_path / "serial.db"
    params = {"kind": "serial", "port": "COM42"}
    values = [3759, 4095, 2000, 2500, 3000, 3500][:n]
    line = ("207250;" + ";".join(map(str, values)) + "\r\n").encode()
    with TestClient(create_app(db)) as c:
        assert c.get("/api/state").json()["serial_format"] == "sensors"
        assert c.post("/api/connect", json={**params, "serial_format": "guess"}).status_code == 422
        assert c.post("/api/connect", json={**params, "serial_format": "esp32-timestamp"}).status_code == 200
        assert c.post("/api/recording/start").status_code == 409
        ports[-1].write(line[:5])  # незавершённое время не становится сенсором
        assert c.get("/api/state").json()["n_channels"] == 0
        ports[-1].write(line[5:])
        st = wait(c, lambda s: s["n_channels"] == n)
        assert [ch["raw"] for ch in st["channels"]] == values
        assert st["stats"]["device_time_ms"] == 207250
        assert [ch["filtered"] for ch in st["channels"]] == values
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["serial_format"] == "esp32-timestamp"
        assert c.post("/api/recording/start").status_code == 200
        # Два отсчёта одной пачкой с обоими окончаниями строк; повреждённый кадр пропускается.
        payload = ";".join(map(str, values))
        ports[-1].write(f"207300;{payload}\n207325;;9\n207350;{payload}\r\n".encode())
        assert wait(c, lambda s: s["recording"]["rows"] == 2)["recording"]["rows"] == 2
        name = c.post("/api/recording/stop").json()["file"]
        header, *rows = c.get(f"/api/recordings/{name}").text.lstrip("\ufeff").splitlines()
        assert header == ";".join(["Time (s)", *[f"S{i+1} (ADC)" for i in range(n)]])
        assert len(rows) == 2
        for row in rows:
            assert row.split(";")[1:] == list(map(str, values))
            assert abs(float(row.split(";")[0].replace(",", "."))) < 3
        assert c.post("/api/connect", json={"kind": "replay", "recording": name}).status_code == 200
        st = wait(c, lambda s: s["n_channels"] == n)
        assert [ch["raw"] for ch in st["channels"]] == values
        assert st["stats"]["device_time_ms"] is None

    with TestClient(create_app(db)) as c:
        assert c.get("/api/state").json()["serial_format"] == "esp32-timestamp"
        assert c.post("/api/connect", json=params).status_code == 200
        ports[-1].write(b"200000;213\r\n")
        st = wait(c, lambda s: s["n_channels"] == 2)
        assert [ch["raw"] for ch in st["channels"]] == [200000, 213]
        assert st["stats"]["device_time_ms"] is None


def test_replay_and_recording(tmp_path):
    app = create_app(tmp_path / "t.db")
    csv_text = "Time (s);S1;S2\n" + "".join(f"{i * 0.02:.3f}".replace(".", ",") + ";213;300\n" for i in range(100))
    with TestClient(app) as c:
        r = c.post("/api/connect", json={"kind": "replay", "text": csv_text, "name": "t.csv"})
        assert r.status_code == 200
        st = wait(c, lambda s: s["n_channels"] == 2)
        assert st["channels"][1]["raw"] == 300
        c.post("/api/recording/start")
        time.sleep(0.3)
        name = c.post("/api/recording/stop").json()["file"]
        assert any(f["name"] == name for f in c.get("/api/recordings").json())
        assert c.get(f"/api/recordings/{name}").text.startswith("﻿Time (s);S1 (ADC);S2 (ADC)")
        assert c.post("/api/connect", json={"kind": "replay", "text": "nothing"}).status_code == 400


def test_channel_roles_api(tmp_path):
    with_legacy = Storage(tmp_path / "t.db")
    with_legacy.put("pose_version", "finger-bend-v1")
    with_legacy.close()
    app = create_app(tmp_path / "t.db", demo=True)
    with TestClient(app) as c:
        wait(c, lambda s: s["n_channels"] == 5)
        st = c.get("/api/state").json()
        assert st["roles"][-1] == {"grip": False, "cmd": True} and st["roles"][0] == {"grip": True, "cmd": True}
        roles = [{"grip": i < 4, "cmd": i == 0 or i == 4} for i in range(5)]
        r = c.post("/api/settings", json={"channel_roles": roles})
        assert r.status_code == 200 and r.json()["channel_roles"] == roles
        st = c.get("/api/state").json()
        assert st["roles"] == roles and "armed_bindings" in st["command"]

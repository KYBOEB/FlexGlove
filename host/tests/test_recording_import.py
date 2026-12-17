"""Импорт отдельно измеренного угла и настоящий останов источника."""
import asyncio
import base64
import io
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from flexglove.app import create_app
from flexglove.parser import parse_message
from flexglove.recording_import import MappedReplaySource, adc_extent, read_table, select_samples
from flexglove.sources.replay import ReplaySource


def workbook():
    book = Workbook()
    ws = book.active
    ws.title = "Совмещенные данные"
    ws.append(["Время", "АЦП", "Внутренний угол", "Сгиб"])
    for row in [(0, 405, 173.411, 6.588999999999999), (.15, 400, 90, 90),
                (.3, 560.123456789, 190, -10), (.45, 574, -20, 200)]:
        ws.append(row)
    raw = book.create_sheet("ESP32 исходные")
    for row in [("t", "adc"), (0, 405), (.15, 400), (.3, 560), (.45, 574), (.6, 600)]:
        raw.append(row)
    out = io.BytesIO()
    book.save(out)
    return base64.b64encode(out.getvalue()).decode()


def csv_table(text):
    return read_table("a.csv", base64.b64encode(text.encode()).decode())


def test_xlsx_separate_columns_and_exact_values():
    table = read_table("a.xlsx", workbook())
    assert table.sheet == "Совмещенные данные"
    assert table.describe()["suggestion"]["angle_column"] == 3
    samples = select_samples(table, 0, 1, 3, "s", 2)
    assert samples == [(r[0], r[1], r[3]) for r in table.rows[1:]]
    assert samples[2][1] == 560.123456789
    source = MappedReplaySource(lambda *_: None, lambda **_: None, table, samples, "reference", "index", 2)
    assert all(len(values) == 1 for _, values in source.rows)
    raw = read_table("a.xlsx", workbook(), "ESP32 исходные")
    assert len(select_samples(raw, 0, 1, None, "s", 2)) == 5
    with pytest.raises(ValueError):
        select_samples(raw, 0, 1, 3, "s", 2)


@pytest.mark.parametrize("column,unit,first", [(0, "s", 2), (10, "s", 2), (2, "minutes", 2), (2, "", 2), (2, "s", 0), (2, "s", 9)])
def test_bad_mapping(column, unit, first):
    with pytest.raises(ValueError):
        select_samples(csv_table("t;adc;a\n0;1;2"), 0, 1, column, unit, first)


@pytest.mark.parametrize("line", ["0;;2", "0;x;2", "0;nan;2", "0;inf;2", "0;2;", "0;2;text", "-1;2;3", ";2;3"])
def test_bad_cell(line):
    with pytest.raises(ValueError):
        select_samples(csv_table("t;adc;a\n" + line), 0, 1, 2, "s", 2)


@pytest.mark.parametrize("t", ["0", "-1"])
def test_time_must_increase(t):
    with pytest.raises(ValueError):
        select_samples(csv_table("t;adc\n0;2\n" + t + ";3"), 0, 1, None, "s", 2)


def test_units_decimal_comma_and_optional_angle():
    samples = select_samples(csv_table("t;adc;helper\n1000;123,123456;ignored\n1050;124;ignored"), 0, 1, None, "ms", 2)
    assert samples == [(1., 123.123456, None), (1.05, 124., None)]


def test_legacy_proposal_requires_known_adc_headers():
    assert csv_table("Time (s);S1 (ADC);S2 (ADC)\n0;1;2").describe()["legacy_csv"]
    assert csv_table("Time (s);Sensor Value (ADC)\n0;1").describe()["legacy_csv"]
    assert not csv_table("Time (s);ADC;angle;helper\n0;1;2;3").describe()["legacy_csv"]


@pytest.mark.parametrize("name,data,sheet", [("a.xlsx", "invalid", None), ("a.xlsx", "AAAA", None),
    ("a.txt", "", None), ("a.exe", "AAAA", None), ("a.xlsx", None, "missing")])
def test_bad_file(name, data, sheet):
    with pytest.raises(ValueError):
        read_table(name, workbook() if data is None else data, sheet)


def test_pause_preserves_remaining_interval_restart_and_end():
    async def scenario():
        emitted, status = [], {}
        src = ReplaySource(lambda line: emitted.append((time.monotonic(), line)),
                           lambda **kw: status.update(kw), "t;adc\n0;100\n.3;200\n.6;300", loop=False)
        await src.start()
        await asyncio.sleep(.05)
        src.set_paused(True)
        assert len(emitted) == 1
        await asyncio.sleep(.4)
        assert len(emitted) == 1 and status["playback"]["index"] == 0
        resumed = time.monotonic()
        src.set_paused(False)
        await asyncio.sleep(.12)
        assert len(emitted) == 1
        await asyncio.sleep(.21)
        assert len(emitted) == 2 and emitted[1][0] - resumed >= .20
        await src._task
        assert len(emitted) == 3 and src.ended
        await src.restart()
        await asyncio.sleep(.03)
        src.set_paused(True)
        assert len(emitted) == 4 and src.position == 0 and not src.ended
        assert status["connected"]
        await src.stop()
        assert not status["connected"]
    asyncio.run(scenario())


def test_pause_at_timeout_boundary_does_not_deliver(monkeypatch):
    async def scenario():
        src = ReplaySource(lambda *_: None, lambda **_: None, "0;100")
        async def boundary_timeout(awaitable, timeout):
            awaitable.close()
            src.set_paused(True)
            raise asyncio.TimeoutError
        monkeypatch.setattr(asyncio, "wait_for", boundary_timeout)
        task = asyncio.create_task(src._wait_interval(.1))
        await asyncio.sleep(.01)
        assert not task.done()
        src.set_paused(False)
        await task
    asyncio.run(scenario())


def test_reference_api_isolated_no_calibration_audio_or_training(tmp_path, monkeypatch):
    app = create_app(tmp_path / "test.db")
    engine = app.state.flex.engine
    calibration = {"open": [100], "middle": [200], "fist": [300], "versions": ["three-point-v1"]}
    engine.storage.put("calibration", calibration)
    saved_settings = engine.storage.get("joint_map"), engine.storage.get("pose_version")
    with TestClient(app) as c:
        d = c.post("/api/recording/inspect", json={"name":"a.xlsx", "data_base64":workbook()}).json()
        params = dict(token=d["token"], time_column=0, adc_column=1, angle_column=3,
                      time_unit="s", first_row=2, mode="reference", finger="index", joint=2)
        assert c.post("/api/recording/open", json={**params, "finger":None}).status_code == 400
        assert c.post("/api/recording/open", json=params).status_code == 200
        c.post("/api/replay/control", json={"action":"pause"})
        first = c.get("/api/state").json()
        assert first["channels"] == [] and first["n_channels"] == 0
        assert c.post("/api/gestures/train", json={"name":"forbidden"}).status_code == 409
        assert c.post("/api/audio/test/missing").status_code == 409
        assert c.post("/api/calibration/wizard/open").status_code == 409
        assert c.delete("/api/calibration").status_code == 409
        assert c.post("/api/recording/start").status_code == 409
        calls = []
        monkeypatch.setattr(engine.gestures, "update", lambda *a, **k: calls.append("recognition"))
        monkeypatch.setattr(engine.audio, "enqueue", lambda *a, **k: calls.append("audio"))
        time.sleep(.2)
        assert c.get("/api/state").json()["source"] == first["source"]
        c.post("/api/replay/control", json={"action":"resume"})
        time.sleep(.6)
        final = c.get("/api/state").json()
        assert final["source"]["playback"]["ended"]
        r = final["source"]["recording_view"]
        assert r["angle"] == 200 and r["model_angle"] == 100 and r["clamped"]
        assert final["gesture_system"]["triggered"] is None
        assert calls == []
        assert engine.storage.get("calibration") == calibration
        assert (engine.storage.get("joint_map"), engine.storage.get("pose_version")) == saved_settings
        assert c.post("/api/replay/control", json={"action":"restart"}).status_code == 200
        assert c.post("/api/disconnect").status_code == 200
        assert not c.get("/api/state").json()["source"]["reference_view"]


def test_adc_mapping_and_legacy_compatibility(tmp_path):
    app = create_app(tmp_path / "a.db")
    with TestClient(app) as c:
        text = "t;adc;angle;helper\n0;123.123456;45;999\n10;124;46;1000"
        data = c.post("/api/recording/inspect", json={"name":"a.csv", "data_base64":base64.b64encode(text.encode()).decode()}).json()
        args = dict(token=data["token"],time_column=0,adc_column=1,angle_column=2,time_unit="s",first_row=2,mode="adc")
        assert c.post("/api/recording/open",json=args).status_code == 200
        time.sleep(.02)
        assert [ch["raw"] for ch in c.get("/api/state").json()["channels"]] == [123.123456]
        assert c.post("/api/recording/open",json={**args,"adc_column":99}).status_code == 400
        assert c.get("/api/state").json()["source"]["connected"]
        c.post("/api/connect",json={"kind":"replay","text":"t;s1;s2\n0;123;456\n10;124;457"})
        time.sleep(.02)
        assert [ch["raw"] for ch in c.get("/api/state").json()["channels"]] == [123,456]


@pytest.mark.parametrize("value", [1e-5, 1e20, 1e-20, -1e-7])
def test_mapped_adc_scientific_notation_not_lost(value):
    table = csv_table(f"t;adc\n0;{value}")
    samples = select_samples(table, 0, 1, None, "s", 2)
    delivered = []
    src = MappedReplaySource(delivered.append, lambda **_: None, table, samples, "adc", None, None)
    src.position = 0
    src._emit(*src.rows[0])
    assert parse_message(delivered[0])[0].values == (value,)


@pytest.mark.parametrize("direction,expected", [("increasing", [0, .25, 1, 1]), ("decreasing", [1, .75, 0, 0])])
def test_relative_linear_selected_range_clamps_without_raw_pipeline(direction, expected):
    table = csv_table("t;adc;helper\n0;50;ignored\n1;125;ignored\n2;200;ignored\n3;250;ignored")
    samples = select_samples(table, 0, 1, None, 's', 2)
    status, raw = {}, []
    src = MappedReplaySource(raw.append, lambda **kw: status.update(kw), table, samples,
                             'relative', 'thumb', 1, 100, 200, direction)
    for i, bend in enumerate(expected):
        src.position = i; src._emit(*src.rows[i])
        r = status['recording_view']
        assert r['adc'] == samples[i][1] and r['time'] == samples[i][0]
        assert r['angle'] is None and r['bend'] == bend and r['model_angle'] == bend * 35
        assert r['clamped'] == (i in (0, 3))
        assert (r['view_range']['min'], r['view_range']['max']) == (50, 250)
    assert raw == []


@pytest.mark.parametrize("low,high", [(100,100),(100,114.99),(200,100),(float('nan'),200),
                                       (100,float('inf')),(None,200),(-1e308,1e308)])
def test_relative_bad_view_range(low, high):
    table = csv_table('t;adc\n0;100\n1;200')
    with pytest.raises(ValueError, match='границы'):
        MappedReplaySource(lambda *_: None, lambda **_: None, table,
            select_samples(table,0,1,None,'s',2),'relative','index',2,low,high)


@pytest.mark.parametrize("last", [100, 101, 114.99])
def test_relative_flat_signal_cannot_be_amplified_by_custom_range(last):
    table = csv_table(f't;adc\n0;100\n1;{last}')
    samples = select_samples(table,0,1,None,'s',2)
    assert not adc_extent(samples)['valid']
    with pytest.raises(ValueError, match='Сигнал постоянный'):
        MappedReplaySource(lambda *_: None, lambda **_: None, table,samples,'relative','index',2,0,4095)


def test_relative_api_range_isolation_and_source_preserved_on_errors(tmp_path, monkeypatch):
    app = create_app(tmp_path/'a.db')
    engine = app.state.flex.engine
    calibration = {'open':[405], 'middle':[500], 'fist':[600], 'versions':['three-point-v1']}
    engine.storage.put('calibration',calibration)
    protected = {k: engine.storage.get(k) for k in ('calibration','finger_map','joint_map','pose_version')}
    with TestClient(app) as c:
        d = c.post('/api/recording/inspect',json={'name':'a.csv','data_base64':base64.b64encode(
            b'helper;ADC;time\nignore;100;1000\nignore;150;1200\nignore;200;1400').decode()}).json()
        args = dict(token=d['token'],time_column=2,adc_column=1,time_unit='ms',first_row=2,
                    mode='relative',finger='middle',joint=3,view_min=125,view_max=175)
        assert c.post('/api/recording/range',json=args).json() == {
            'min':100,'max':200,'valid':True,'minimum_span':15,'message':''}
        assert c.post('/api/recording/open',json={**args,'finger':None}).status_code == 400
        assert c.post('/api/recording/open',json={**args,'direction':'bad'}).status_code == 422
        assert c.post('/api/recording/open',json=args).is_success
        time.sleep(.02)
        c.post('/api/replay/control',json={'action':'pause'})
        first = c.get('/api/state').json()
        assert first['source']['relative_view'] and not first['source']['reference_view']
        assert first['channels'] == []
        assert c.post('/api/recording/open',json={**args,'view_max':125}).status_code == 400
        assert c.get('/api/state').json()['source'] == first['source']
        assert c.post('/api/gestures/train',json={'name':'forbidden'}).status_code == 409
        assert c.post('/api/audio/test/missing').status_code == 409
        assert c.post('/api/calibration/wizard/open').status_code == 409
        assert c.delete('/api/calibration').status_code == 409
        assert c.post('/api/recording/start').status_code == 409
        calls = []
        monkeypatch.setattr(engine.gestures,'update',lambda *a,**kw:calls.append('recognition'))
        monkeypatch.setattr(engine.audio,'enqueue',lambda *a,**kw:calls.append('audio'))
        time.sleep(.25)
        assert c.get('/api/state').json()['source'] == first['source']
        c.post('/api/replay/control',json={'action':'resume'})
        time.sleep(.5)
        final = c.get('/api/state').json()['source']
        assert final['playback']['ended'] and final['recording_view']['bend'] == 1
        assert calls == []
        assert {k:engine.storage.get(k) for k in protected} == protected
        c.post('/api/disconnect')
        assert not c.get('/api/state').json()['source']['relative_view']
        c.post('/api/connect',json={'kind':'replay','text':'t;adc\n0;123\n10;200'})
        time.sleep(.02)
        assert not c.get('/api/state').json()['source']['relative_view']
        assert c.get('/api/state').json()['channels'][0]['raw'] == 123


def test_relative_without_any_saved_calibration(tmp_path):
    app = create_app(tmp_path/'empty.db')
    engine = app.state.flex.engine
    assert engine.storage.get('calibration') is None
    with TestClient(app) as c:
        d = c.post('/api/recording/inspect',json={'name':'a.csv','data_base64':base64.b64encode(
            b'Time (s);S1\n0;400\n10;3186').decode()}).json()
        args = dict(token=d['token'],time_column=0,adc_column=1,time_unit='s',mode='relative',
                    finger='index',joint=2,view_min=400,view_max=3186)
        assert c.post('/api/recording/open',json=args).is_success
        time.sleep(.02)
        r = c.get('/api/state').json()['source']['recording_view']
        assert r['adc'] == 400 and r['bend'] == 0
        assert engine.storage.get('calibration') is None

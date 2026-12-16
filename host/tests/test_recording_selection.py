"""Порядок завершения серверных чтений управляется событиями, без задержек/повторов."""
import asyncio
import base64
from threading import Event

import httpx
import pytest

import flexglove.app as app_module
from flexglove.recording_import import RecordingTable


SHEETS = ["Совмещенные данные", "ESP32 исходные"]
COMBINED = RecordingTable("pair.xlsx", SHEETS[0], SHEETS, [
    ["t", "ADC combined", "Внутренний угол", "Сгиб"],
    [0, 901.123456789, 179, 6.588999999999999], [10, 902, 140, 40]])
RAW = RecordingTable("pair.xlsx", SHEETS[1], SHEETS, [["t", "ADC raw"], [0, 111.5], [10, 112.5]])


def request(revision, sheet=SHEETS[0], client="viewer"):
    return dict(name="pair.xlsx", data_base64=base64.b64encode(b"file").decode(),
                sheet=sheet, client_id=client, revision=revision)


def opening(token):
    return dict(token=token, time_column=0, adc_column=1, angle_column=3,
                time_unit="s", first_row=2, mode="reference", finger="index", joint=2)


async def assert_loaded(client, state, description):
    assert description["sheet"] == SHEETS[0]
    assert [c["label"] for c in description["columns"]] == [
        "A — t", "B — ADC combined", "C — Внутренний угол", "D — Сгиб"]
    assert description["suggestion"]["angle_column"] == 3
    response = await client.post("/api/recording/open", json=opening(description["token"]))
    assert response.status_code == 200, response.text
    assert state.source.sheet == SHEETS[0]
    assert state.source.samples == [(0., 901.123456789, 6.588999999999999), (10., 902., 40.)]
    await asyncio.sleep(0)  # один такт очереди: первая строка источника без таймера
    snapshot = (await client.get("/api/state")).json()
    assert snapshot["channels"] == []
    assert snapshot["source"]["recording_view"]["adc"] == 901.123456789
    assert snapshot["source"]["recording_view"]["angle"] == 6.588999999999999


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("old_error", [False, True])
@pytest.mark.parametrize("new_error", [False, True])
def test_server_reads_cannot_replace_newer_selection(monkeypatch, tmp_path, newest_first, old_error, new_error):
    started = {1: Event(), 2: Event()}
    release = {1: Event(), 2: Event()}

    def controlled_read(name, data, sheet):
        index = 1 if sheet == SHEETS[1] else 2
        started[index].set()
        assert release[index].wait(10), "Тест не освободил чтение"
        if index == 1 and old_error:
            raise ValueError("Старый лист повреждён")
        if index == 2 and new_error:
            raise ValueError("Новый лист повреждён")
        return RAW if index == 1 else COMBINED

    monkeypatch.setattr(app_module, "read_table", controlled_read)

    async def scenario():
        app = app_module.create_app(tmp_path / "race.db")
        state = app.state.flex
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                old = asyncio.create_task(c.post("/api/recording/inspect", json=request(1, SHEETS[1])))
                assert await asyncio.to_thread(started[1].wait, 10)
                new = asyncio.create_task(c.post("/api/recording/inspect", json=request(2)))
                assert await asyncio.to_thread(started[2].wait, 10)
                if newest_first:
                    release[2].set(); latest = await new
                    release[1].set(); obsolete = await old
                else:
                    release[1].set(); obsolete = await old
                    assert state.recording_token is None
                    release[2].set(); latest = await new
                assert obsolete.status_code == (400 if old_error else 409)
                if new_error:
                    assert latest.status_code == 400
                    assert state.recording_token is state.recording_table is None
                    assert state.source is None
                else:
                    assert latest.status_code == 200
                    assert state.recording_token == latest.json()["token"]
                    await assert_loaded(c, state, latest.json())
        finally:
            for event in release.values(): event.set()
            await state.disconnect()
            state.storage.close()
    asyncio.run(scenario())


def test_revision_rejects_late_arrival_and_latest_error_invalidates_token(monkeypatch, tmp_path):
    calls = []
    def read(name, data, sheet):
        calls.append(sheet)
        if sheet == "broken": raise ValueError("Последний выбор непригоден")
        return COMBINED
    monkeypatch.setattr(app_module, "read_table", read)

    async def scenario():
        app = app_module.create_app(tmp_path / "arrival.db")
        state = app.state.flex
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                latest = await c.post("/api/recording/inspect", json=request(2))
                stale = await c.post("/api/recording/inspect", json=request(1, SHEETS[1]))
                assert stale.status_code == 409 and calls == [SHEETS[0]]
                await assert_loaded(c, state, latest.json())
                source = state.source
                failed = await c.post("/api/recording/inspect", json=request(3, "broken"))
                assert failed.status_code == 400
                assert state.recording_token is state.recording_table is None
                assert (await c.post("/api/recording/open", json=opening(latest.json()["token"]))).status_code == 409
                assert state.source is source and source.samples[0][1:] == (901.123456789, 6.588999999999999)
        finally:
            await state.disconnect(); state.storage.close()
    asyncio.run(scenario())

"""Браузер → API → pyserial loopback → CSV → replay, 1–6 сенсоров. Без перчатки и звука."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import serial
from playwright.sync_api import sync_playwright

import qa_gesture_preview as preview
from qa_laptop_layout import MEASURE, extension, snapshot, zoom

ROOT = preview.ROOT
OUT = ROOT / "docs/analysis/img/review-regressions/esp32-stream"


def serve(db, port):
    # Подменён только физический порт; обработчики API, reader и ядро настоящие.
    sys.path.insert(0, str(ROOT / "host"))
    import uvicorn
    import flexglove.app as app_module

    ports = []

    def open_port(name, baud, timeout):
        assert name == "COM_QA"
        transport = serial.serial_for_url("loop://", baudrate=baud, timeout=timeout)
        ports.append(transport)
        return transport

    serial.Serial = open_port
    app_module.list_serial_ports = lambda: [{"port": "COM_QA", "description": "QA loopback"}]
    app = app_module.create_app(db)

    @app.post("/__qa/send")
    async def send(body: dict):
        ports[-1].write(body["text"].encode("ascii"))
        return {"ok": True}

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="error")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--db")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.serve:
        serve(args.db, args.port)
        return
    OUT.mkdir(parents=True, exist_ok=True)
    checks, errors = [], []
    with tempfile.TemporaryDirectory(prefix="flexglove-esp32-") as temporary, sync_playwright() as pw:
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable, __file__, "--serve", "--db", str(Path(temporary) / "test.db"),
                                   "--port", str(port)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        browser = None
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(url + "/api/ping", timeout=1).close()
                    break
                except OSError:
                    if server.poll() is not None:
                        raise RuntimeError("QA-сервер завершился")
                    time.sleep(.1)
            else:
                raise RuntimeError("QA-сервер не запустился")
            ext = Path(temporary) / "extension"
            extension(ext)
            browser = pw.chromium.launch_persistent_context(str(Path(temporary) / "profile"), headless=True,
                channel="chromium", viewport={"width": 1024, "height": 600}, args=[
                    f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            worker = browser.service_workers[0] if browser.service_workers else browser.wait_for_event("serviceworker")
            page = browser.pages[0]
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url + "/#settings")
            page.locator('#srcKind [data-kind="serial"]').click()
            page.wait_for_function("document.querySelector('#serialPort').options.length===2", polling=50)
            page.wait_for_function("document.querySelector('#srcName').textContent==='Не подключено'", polling=50)
            assert page.locator("#serialFormat").input_value() == "sensors"
            assert "Время ESP32 + сенсоры" in page.locator("#serialFormatHint").inner_text()
            for n in range(1, 7):
                values = [1569] if n == 1 else [3759, 4095, 2000, 2500, 3000, 3500][:n]
                timestamp = 174400 if n == 1 else 207250
                page.locator("#serialPort").select_option("COM_QA")
                page.locator("#serialFormat").select_option("esp32-timestamp")
                page.locator("#serialConnect").click()
                page.wait_for_function("document.querySelector('#serialStatus').textContent.includes('ожидание первого отсчёта')", polling=50)
                line = ";".join(map(str, [timestamp, *values])) + "\r\n"
                assert page.request.post(url + "/__qa/send", data={"text": line}).ok
                expected = f"Активный формат: Время ESP32 + сенсоры · Сенсоров: {n}"
                page.wait_for_function("expected=>document.querySelector('#serialStatus').textContent===expected", arg=expected, polling=50)
                state = page.request.get(url + "/api/state").json()
                assert [ch["raw"] for ch in state["channels"]] == values
                assert state["stats"]["device_time_ms"] == timestamp
                if n < 6:
                    assert "Нет данных назначенных сенсоров" in state["gesture_system"]["reason"]
                # Несохранённое изменение select не переименовывает активный поток и не теряется от WS.
                page.locator("#serialFormat").select_option("sensors")
                page.wait_for_timeout(200)
                assert page.locator("#serialStatus").inner_text() == expected
                assert page.locator("#serialFormat").input_value() == "sensors"
                page.screenshot(path=str(OUT / f"serial-{n}.png"), full_page=True)
                if n == 2:
                    page.set_viewport_size({"width": 640, "height": 480})
                    for factor in [1, 1.25, 1.5]:
                        assert zoom(worker, factor) == factor
                        page.wait_for_function("expected=>Math.abs(innerWidth-640/expected)<1", arg=factor, polling=50)
                        page.locator("#serialStatus").scroll_into_view_if_needed()
                        geometry = page.evaluate(MEASURE)
                        assert geometry["scroll"] <= geometry["client"] and not geometry["unexpectedScroll"], geometry
                        assert page.locator("#serialStatus").inner_text() == expected
                        snapshot(page, OUT / f"serial-2-z{int(factor*100)}.png")
                    assert zoom(worker, 1) == 1
                    page.set_viewport_size({"width": 1024, "height": 600})
                page.locator('.tab[href="#signals"]').click()
                page.locator("#recBtn").click()
                page.wait_for_function("document.querySelector('#recBtn').textContent.includes('Остановить')", polling=50)
                assert page.request.post(url + "/__qa/send", data={"text": line.replace(str(timestamp), str(timestamp + 50), 1)}).ok
                page.wait_for_function("document.querySelector('#recStatus').textContent.includes('строк: 1')", polling=50)
                page.locator("#recBtn").click()
                page.wait_for_function("document.querySelector('#recBtn').textContent.includes('Начать')", polling=50)
                state = page.request.get(url + "/api/state").json()
                name = state["recording"]["file"]
                text = page.request.get(url + "/api/recordings/" + name).text().lstrip("\ufeff")
                header, row = text.splitlines()
                assert header == ";".join(["Time (s)", *[f"S{i+1} (ADC)" for i in range(n)]])
                assert row.split(";")[1:] == list(map(str, values))
                assert page.request.post(url + "/api/connect", data={"kind": "replay", "recording": name}).ok
                for _ in range(60):
                    replay = page.request.get(url + "/api/state").json()
                    if replay["n_channels"] == n:
                        break
                    page.wait_for_timeout(50)
                assert [ch["raw"] for ch in replay["channels"]] == values
                assert replay["stats"]["device_time_ms"] is None
                page.locator('.tab[href="#settings"]').click()
                page.reload()
                page.wait_for_function("document.querySelector('#serialFormat').value==='esp32-timestamp'", polling=50)
                page.locator('#srcKind [data-kind="serial"]').click()
                checks.append({"n": n, "raw": values, "csv_header": header, "replay": True, "saved_format": True})
            page.locator("#serialPort").select_option("COM_QA")
            page.locator("#serialFormat").select_option("sensors")
            page.locator("#serialConnect").click()
            page.wait_for_function("document.querySelector('#serialStatus').textContent.includes('Только сенсоры')", polling=50)
            assert page.request.post(url + "/__qa/send", data={"text": "174400;1569\r\n"}).ok
            page.wait_for_function("document.querySelector('#serialStatus').textContent==='Активный формат: Только сенсоры · Сенсоров: 2'", polling=50)
            legacy = page.request.get(url + "/api/state").json()
            assert [ch["raw"] for ch in legacy["channels"]] == [174400, 1569]
            assert legacy["stats"]["device_time_ms"] is None
            page.reload()
            page.wait_for_function("document.querySelector('#serialFormat').value==='sensors'", polling=50)
            checks.append({"legacy_first_number_preserved": True, "saved_sensors_format": True})
            assert not errors, errors
        finally:
            try:
                (OUT / "results.json").write_text(json.dumps({"checks": checks, "page_errors": errors}, ensure_ascii=False, indent=2), encoding="utf-8")
                if browser:
                    try:
                        if sys.exc_info()[0]:
                            page.screenshot(path=str(OUT / "failure.png"), full_page=True)
                    except Exception as error:
                        print(f"Снимок ошибки недоступен: {error}", file=sys.stderr, flush=True)
                    finally:
                        browser.close()
            finally:
                server.terminate()
                server.wait(timeout=10)
    print(json.dumps(checks), flush=True)


if __name__ == "__main__":
    main()

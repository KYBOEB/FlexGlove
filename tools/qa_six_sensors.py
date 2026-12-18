"""Браузерная приёмка суставного профиля и эмодзи. Только временная БД и демо.

python tools/qa_six_sensors.py [--browser путь-к-chrome.exe]
"""
import argparse
import base64
import json
from pathlib import Path
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE
from qa_state_wait import StateWaitTimeout, wait_state

OUT = preview.ROOT / "docs/analysis/img/review-regressions/six-sensors"


def wait_raw(page, values, *, timeout_ms=30_000):
    return wait_state(page, lambda s: [c['raw'] for c in s['channels']] == values
                      and all(not c['stale'] for c in s['channels']), timeout_ms=timeout_ms)


def check_state_wait(page):
    # Настоящий источник меняет уровень только через секунду. Новое ожидание
    # не может принять прежний уровень за будущий; недостижимый уровень — отказ.
    started = time.monotonic()
    assert page.request.post(preview.URL + '/api/connect', data={'kind':'replay',
        'text':'Time (s);S1\n0;200\n1;400\n10;400', 'loop':False}).ok
    wait_raw(page, [200], timeout_ms=1000)
    wait_raw(page, [400], timeout_ms=3000)
    assert time.monotonic() - started >= .8
    try:
        wait_raw(page, [999], timeout_ms=250)
    except StateWaitTimeout:
        pass
    else:
        raise AssertionError('Ожидание пропустило неизменившийся сигнал')


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "failure.png").unlink(missing_ok=True)
    errors, checks = [], []
    with tempfile.TemporaryDirectory(prefix="flexglove-six-") as temp, sync_playwright() as pw:
        db = Path(temp) / "test.db"
        server = preview.start_server(db)
        browser = None
        try:
            options = {"args": ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]}
            if args.browser:
                options["executable_path"] = args.browser
            browser = pw.chromium.launch(**options)
            page = browser.new_page(viewport={"width": 1366, "height": 768})
            page.add_init_script(THROTTLE)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/hand3d.js?*", preview.instrument)
            sockets = []
            def socket(route):
                sockets.append(route)
                route.connect_to_server()
            page.route_web_socket("**/ws", socket)
            check_state_wait(page)
            checks.append('server_state_waits_for_real_transition_and_rejects_unchanged_signal')
            assert page.request.post(preview.URL + "/api/settings", data={"pose_version": "joints-v1"}).ok
            assert page.request.post(preview.URL + "/api/connect", data={"kind": "mock", "n_channels": 6}).ok
            page.goto(preview.URL + "/#settings")
            page.wait_for_function("window.__qaHands?.[0]?.model?.kind==='gltf'")
            page.wait_for_function("!document.querySelector('#imuCal').disabled")
            assert page.locator("#fingerMap select").count() == 6
            assert [page.locator(f"#finger-{i}").input_value() for i in range(6)] == [f"{f}:{j}" for f in ["index", "middle"] for j in [1, 2, 3]]
            page.screenshot(path=str(OUT / "settings-1366.png"), full_page=True)
            checks.append("six_assignments")
            # Первое изменение — только локальный PIP, а не все суставы указательного.
            preview.mock(page, [0, .8, 0, 0, 0, 0])
            page.wait_for_function("window.__qaHands[0].angleCurrent.index.intermediate>75")
            assert page.evaluate("Math.abs(window.__qaHands[0].angleCurrent.index.proximal)<1")
            assert page.evaluate("Math.abs(window.__qaHands[0].angleCurrent.index.distal)<1")
            page.locator('.tab[href="#hand"]').click()
            page.screenshot(path=str(OUT / "isolated-s2.png"))
            checks.append("isolated_s2_in_live_model")
            poses = [("attention", [0, 0, 0, 1, 1, 1]), ("talk", [0] * 6), ("together", [1] * 6)]
            for effect, pose in poses:
                print("train", effect, flush=True)
                preview.mock(page, pose)
                page.locator('.tab[href="#gestures"]').click()
                page.locator(f"[data-pose='{effect}']").click()
                page.wait_for_function("window.__qaHands.some(h=>!h.disposed && h.container.id==='gesturePreview' && h.model?.kind==='gltf')")
                page.wait_for_function("window.__qaHands.find(h=>!h.disposed && h.container.id==='gesturePreview')?.__qaMirrorAtRender?.angleError<1e-10")
                preview.train_until_saved(page)
                page.locator("#gestureClose").click()
            preview.wait_images(page)
            templates = preview.state(page)["gesture_system"]["templates"]
            assert len(templates) == 3
            assert [t["effect"] for t in templates] == ["attention", "talk", "together"]
            assert all(t["audio"] is None and t["context"]["pose_version"] == "joints-v1" for t in templates)
            images = page.locator("[data-thumbnail]").evaluate_all("els=>els.map(e=>e.src)")
            assert len(set(images)) == 3
            for (name, _), data in zip(poses, images):
                (OUT / f"thumbnail-{name}.png").write_bytes(base64.b64decode(data.split(",", 1)[1]))
            page.screenshot(path=str(OUT / "three-learned-poses.png"), full_page=True)
            checks.append("three_real_demo_captures_no_hardware_templates")
            # Считаем создание DOM-частиц: длительное удержание не должно повторять их.
            page.evaluate("""() => {
              window.__particleCount=0;
              new MutationObserver(rows=>{for(const r of rows)window.__particleCount+=r.addedNodes.length;})
                .observe(document.querySelector('#gestureEffects'),{childList:true});
            }""")
            preview.mock(page, [.5] * 6)
            page.wait_for_timeout(650)
            assert page.request.post(preview.URL + "/api/mock", data={"bends": poses[0][1]}).ok
            page.wait_for_function("document.querySelectorAll('.emoji-particle').length===6")
            page.locator('.tab[href="#hand"]').click()  # навигация удаляет текущие частицы
            page.wait_for_timeout(2000)
            assert page.evaluate("window.__particleCount") == 6
            assert page.locator(".emoji-particle").count() == 0
            assert preview.state(page)["gesture_system"]["triggered"]["effect"] == "attention"
            page.reload()
            page.wait_for_timeout(1000)
            assert page.locator(".emoji-particle").count() == 0
            sockets[-1].close(code=1001, reason="QA reconnect")
            page.wait_for_timeout(1800)
            assert page.locator(".emoji-particle").count() == 0
            checks.append("one_effect_without_mp3_no_replay_on_navigation_reload")
            # Ещё одно событие видно и на скриншоте.
            preview.mock(page, [.5] * 6)
            page.wait_for_timeout(650)
            assert page.request.post(preview.URL + "/api/mock", data={"bends": poses[1][1]}).ok
            page.wait_for_function("document.querySelectorAll('.emoji-particle').length===6")
            page.wait_for_timeout(400)
            page.screenshot(path=str(OUT / "confirmed-effect.png"))
            # Анимация длится 2,4 с, резервное удаление — 2,6 с. Проверяем
            # фактическую очистку с верхней границей, а не прежнюю задержку 1,6 с.
            page.wait_for_function("document.querySelectorAll('.emoji-particle').length===0",
                                   polling=50, timeout=3000)
            assert page.locator(".emoji-particle").count() == 0
            assert page.evaluate("document.documentElement.scrollWidth===document.documentElement.clientWidth")
            # Выключение и reduced-motion не должны создавать анимацию, даже на новом событии.
            for reduced, enabled in [("reduce", True), ("no-preference", False)]:
                page.emulate_media(reduced_motion=reduced)
                assert page.request.post(preview.URL + "/api/settings", data={"effects_enabled": enabled}).ok
                preview.mock(page, [.5] * 6)
                page.wait_for_timeout(650)
                prior = preview.state(page)["gesture_system"]["triggered"]["sequence"]
                preview.mock(page, poses[2][1])
                page.wait_for_function("""prior => {
                  return document.querySelector('#eventLog').textContent.includes('Вместе');
                }""", arg=prior)
                page.wait_for_timeout(1000)
                assert preview.state(page)["gesture_system"]["triggered"]["sequence"] > prior
                assert page.locator(".emoji-particle").count() == 0
            checks.append("reduced_motion_and_disabled")
            page.emulate_media(reduced_motion="no-preference")
            # Обе версии эталонов проходят настоящий перезапуск, миниатюры берутся из БД.
            assert page.request.post(preview.URL + "/api/settings", data={"pose_version": "finger-bend-v1"}).ok
            preview.mock(page, [.3, .7, .2, .8, .4, .6])
            page.locator('.tab[href="#gestures"]').click()
            page.locator("#createGesture").click()
            page.locator("#gestureName").fill("Прежний эталон")
            preview.train_until_saved(page)
            page.locator("#gestureClose").click()
            preview.wait_images(page)
            before = {e[0]: e[1] for e in page.locator("[data-thumbnail]").evaluate_all("els=>els.map(e=>[e.dataset.thumbnail,e.src])")}
            server.terminate(); server.wait(timeout=10)
            server = preview.start_server(db)
            page.goto(preview.URL + "/#gestures")
            preview.wait_images(page)
            after = {e[0]: e[1] for e in page.locator("[data-thumbnail]").evaluate_all("els=>els.map(e=>[e.dataset.thumbnail,e.src])")}
            assert after == before
            assert page.locator(".emoji-particle").count() == 0
            assert page.request.post(preview.URL + "/api/settings", data={"pose_version": "joints-v1"}).ok
            page.wait_for_function("document.querySelector('#gestureList').textContent.includes('Другая версия позы')")
            assert page.request.post(preview.URL + "/api/connect", data={"kind": "mock", "n_channels": 6}).ok
            page.wait_for_function("!document.querySelector('#imuCal').disabled")
            checks.append("old_and_new_thumbnails_identical_after_process_restart")
            for width, height in [(1920, 1080), (1366, 768), (640, 480)]:
                page.set_viewport_size({"width": width, "height": height})
                for tab in ["hand", "settings", "signals", "gestures"]:
                    page.locator(f'.tab[href="#{tab}"]').click()
                    page.wait_for_timeout(200)
                    assert page.evaluate("document.documentElement.scrollWidth===document.documentElement.clientWidth")
                    page.screenshot(path=str(OUT / f"{tab}-{width}.png"), full_page=True)
            # Запасная 3D-модель получает ту же суставную позу для обеих рук.
            page.route("**/*.glb?*", lambda route: route.abort())
            for hand in ["left", "right"]:
                assert page.request.post(preview.URL + "/api/settings", data={"hand": hand}).ok
                page.evaluate("async hand=>{const h=window.__qaHands[0];h.hand=null;h.setHand(hand);await h.ready;}", hand)
                page.wait_for_function("window.__qaHands[0].model.kind==='primitive'")
                page.locator('.tab[href="#hand"]').click()
                page.screenshot(path=str(OUT / f"primitive-{hand}.png"))
            checks.append("small_windows_both_hands_primitive")
            # Полный мастер на синтетической записи 20 Гц: подготовка отдельно от замера.
            page.set_viewport_size({"width": 640, "height": 480})
            page.locator('.tab[href="#settings"]').click()
            opens, fists = [200, 500, 1000, 1700, 2500, 3300], [900, 1100, 1800, 2300, 2000, 3000]
            middles = [400, 650, 1250, 1900, 2300, 3200]
            text = "Time (s);S1;S2;S3;S4;S5;S6\n" + "".join(
                str(i * .05) + ";" + ";".join(map(str, opens if i < 160 else middles if i < 320 else fists)) + "\n" for i in range(1200))
            assert page.request.post(preview.URL + "/api/connect", data={"kind": "replay", "text": text, "loop": False}).ok
            page.wait_for_function("!document.querySelector('#calWizardBtn').disabled")
            page.locator("#calWizardBtn").click(); page.locator("#wzGo").click()
            page.wait_for_function("document.querySelector('#wzCount').textContent.includes('Подготовка')")
            assert preview.state(page)["wizard"]["capturing"] is None
            page.screenshot(path=str(OUT / "calibration-prepare.png"))
            page.wait_for_function("document.querySelector('#wzCount').textContent.includes('Замер')")
            page.screenshot(path=str(OUT / "calibration-open.png"))
            page.wait_for_function("!document.querySelector('#wzGo').hidden")
            page.wait_for_function("document.querySelector('#wzGo').textContent.includes('промежуточное')")
            wait_raw(page, middles)
            page.locator("#wzGo").click()
            page.wait_for_function("document.querySelector('#wzCount').textContent.includes('Замер')")
            page.screenshot(path=str(OUT / "calibration-middle-640.png"))
            page.wait_for_function("!document.querySelector('#wzGo').hidden")
            wait_raw(page, fists)
            page.locator("#wzGo").click()
            page.wait_for_function("!document.querySelector('#wzReview').hidden")
            assert [r["grade"] for r in preview.state(page)["wizard"]["summary"]] == ["good"] * 6
            assert [r["middle"] for r in preview.state(page)["wizard"]["summary"]] == middles
            assert page.evaluate("document.documentElement.scrollWidth===document.documentElement.clientWidth")
            assert page.locator("#wzReview .table-scroll").evaluate("e=>e.scrollWidth>e.clientWidth")
            page.screenshot(path=str(OUT / "calibration-review.png"))
            page.locator("#wzSave").scroll_into_view_if_needed()
            page.screenshot(path=str(OUT / "calibration-review-actions-640.png"))
            page.locator("#wzSave").click()
            page.wait_for_function("document.querySelector('#wizard').hidden")
            assert all(c["cal"]["valid"] for c in preview.state(page)["channels"])
            assert all(c["cal"]["version"] == "three-point-v1" for c in preview.state(page)["channels"])
            checks.append("calibration_prepare_and_three_three_second_captures_20hz_replay_640x480")
            # Закрываем окно, пока запрос начала замера ещё задержан в сети.
            def delayed_start(route):
                page.locator("#wzCancel").click()
                page.wait_for_timeout(250)
                route.continue_()
            page.route("**/api/calibration/wizard/open", delayed_start)
            page.locator("#calWizardBtn").click(); page.locator("#wzGo").click()
            page.wait_for_function("document.querySelector('#wizard').hidden")
            page.wait_for_timeout(500)
            w = preview.state(page)["wizard"]
            assert w["step"] == "idle" and w["capturing"] is None
            checks.append("cancel_waits_for_delayed_capture_request")
            assert page.request.delete(preview.URL + "/api/calibration").ok
            text = "Time (s);S1\n" + "".join(f"{i*.05};{i%2}\n" for i in range(100))
            assert page.request.post(preview.URL + "/api/connect", data={"kind":"replay", "text":text}).ok
            page.locator('.tab[href="#signals"]').click()
            page.wait_for_function("document.querySelector('#dbgFormat').textContent.startsWith('bits')")
            assert not preview.state(page)["channels"][0]["cal"]["valid"]
            assert "%" in page.locator("#chBody tr").first.locator("td").nth(5).inner_text()
            checks.append("legacy_bits_percent_without_calibration")
            assert not errors, errors
            (OUT / "results.json").write_text(json.dumps({"checks": checks, "page_errors": errors}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(checks, ensure_ascii=False), flush=True)
        except Exception:
            if "page" in locals() and not page.is_closed():
                page.screenshot(path=str(OUT / "failure.png"), timeout=5000)
            raise
        finally:
            if browser:
                browser.close()
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__":
    main()

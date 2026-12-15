"""Браузерная регрессия новой шкалы, графиков и сохранённых миниатюр. Без оборудования."""
import argparse
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile

from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE

sys.path.insert(0, str(preview.ROOT / "host"))
from flexglove.storage import Storage
from flexglove.sensor_profile import DEFAULT_JOINT_MAP
from flexglove.dsp.presets import PRESETS, DEFAULT_PRESET
from flexglove.gestures import DEFAULT_THRESHOLDS

OUT = preview.ROOT / "docs/analysis/img/review-regressions/three-point"
OPEN = [200, 500, 1000, 1700, 2500, 3300]
MID = [400, 650, 1250, 1900, 2300, 3200]
FIST = [900, 1100, 1800, 2300, 2000, 3000]


def seed(db):
    st = Storage(db)
    st.put("pose_version", "joints-v1")
    cal = {"open": OPEN, "middle": MID, "fist": FIST, "versions": ["three-point-v1"] * 6,
           "quality": ["good"] * 6}
    st.put("calibration", cal)
    old = st.save_gesture({"id": "legacy", "name": "Прежняя шкала", "reference": [.2] * 6,
        "spread": [0.] * 6, "mad": [0.] * 6, "audio": None, "effect": "none",
        "thresholds": asdict(DEFAULT_THRESHOLDS), "context": {
            "profile": "replay", "pose_version": "joints-v1", "hand": "right",
            "pipeline": PRESETS[DEFAULT_PRESET]["config"], "normalization": "fixed-linear-v1",
            "channels": [{"id": f"slot:{i}", **mapping, "calibration": {"open": o, "fist": f}}
                         for i, (mapping, o, f) in enumerate(zip(DEFAULT_JOINT_MAP, OPEN, FIST))]}})
    st.close()
    return cal, old


def replay(page, values):
    text = "Time (s);S1;S2;S3;S4;S5;S6\n" + "".join(
        f"{i*.05};" + ";".join(map(str, values)) + "\n" for i in range(1600))
    assert page.request.post(preview.URL + "/api/connect", data={"kind": "replay", "text": text, "loop": True}).ok
    page.wait_for_function("async () => { const s=await (await fetch('/api/state')).json();return s.channels.length===6 && s.channels.every(c=>c.mode==='calibrated' && !c.stale); }")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"): stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    checks, errors = [], []
    with tempfile.TemporaryDirectory(prefix="flexglove-three-") as temp, sync_playwright() as pw:
        db = Path(temp) / "test.db"
        calibration, old = seed(db)
        server = preview.start_server(db)
        browser = None
        try:
            options = {"args": ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]}
            if args.browser: options["executable_path"] = args.browser
            browser = pw.chromium.launch(**options)
            page = browser.new_page(viewport={"width": 640, "height": 480})
            page.add_init_script(THROTTLE)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/hand3d.js?*", preview.instrument)
            def chart(route):
                response = route.fetch()
                route.fulfill(response=response, body=response.text().replace(
                    'this.buf = [];', 'window.__qaChart = this; this.buf = [];', 1))
            page.route("**/chart.js?*", chart)
            page.goto(preview.URL + "/#signals")
            replay(page, MID)
            page.wait_for_function("window.__qaChart?.buf.at(-1)?.bend.every(v=>v===.5)")
            assert page.evaluate("window.__qaChart.buf.at(-1).raw") == MID
            assert page.evaluate("window.__qaChart.cal.map(c=>c.middle)") == MID
            page.screenshot(path=str(OUT / "relative-bend-640.png"), full_page=True)
            page.locator('#chartMode button[data-mode="raw"]').click()
            page.screenshot(path=str(OUT / "raw-adc-640.png"), full_page=True)
            assert page.evaluate("window.__qaChart.rawRange(4, [])") == [1925, 2575]
            checks.append("chart_raw_unchanged_piecewise_50_percent_both_polarities")
            page.locator('.tab[href="#gestures"]').click()
            page.wait_for_function("document.querySelector('#gestureList').textContent.includes('Обучите жест заново')")
            preview.wait_images(page)
            legacy_image = page.locator('[data-thumbnail="legacy"]').get_attribute("src")
            page.locator("#createGesture").click()
            page.locator("#gestureName").fill("Три измеренных уровня")
            preview.train_until_saved(page, [.5] * 6)
            page.locator("#gestureClose").click()
            preview.wait_images(page)
            templates = preview.state(page)["gesture_system"]["templates"]
            new = next(t for t in templates if t["id"] != "legacy")
            assert new["compatible"] and not next(t for t in templates if t["id"] == "legacy")["compatible"]
            assert new["reference"] == [.5] * 6
            assert all(c["calibration"]["middle"] == m and c["calibration"]["version"] == "three-point-v1"
                       for c, m in zip(new["context"]["channels"], MID))
            before = dict(page.locator('[data-thumbnail]').evaluate_all('els=>els.map(e=>[e.dataset.thumbnail,e.src])'))
            assert before["legacy"] == legacy_image and before[new["id"]] != legacy_image
            page.screenshot(path=str(OUT / "new-and-legacy-thumbnails.png"), full_page=True)
            checks.append("new_reference_context_and_legacy_thumbnail_preserved")
            server.terminate(); server.wait(timeout=10)
            server = preview.start_server(db)
            page.goto(preview.URL + "/#gestures")
            replay(page, MID)
            preview.wait_images(page)
            after = dict(page.locator('[data-thumbnail]').evaluate_all('els=>els.map(e=>[e.dataset.thumbnail,e.src])'))
            assert after == before
            with_storage = Storage(db)
            try:
                assert with_storage.get("calibration") == calibration
                assert next(t for t in with_storage.gestures() if t["id"] == "legacy") == old
                saved = deepcopy(with_storage.gestures())
            finally: with_storage.close()
            checks.append("restart_same_images_levels_old_payload_and_new_context")
            # Все три позы измерены одинаково: сохранение запрещено, рабочие уровни остаются.
            page.locator('.tab[href="#settings"]').click()
            page.locator('#calWizardBtn').click()
            assert "Относительный сгиб" in page.locator('#wizard').inner_text()
            for target in ("open", "middle", "fist"):
                page.locator('#wzGo').click()
                page.wait_for_function("document.querySelector('#wzCount').textContent.includes('Подготовка')")
                assert preview.state(page)["wizard"]["capturing"] is None
                page.wait_for_function("document.querySelector('#wzCount').textContent.includes('Замер')")
                if target != "fist": page.wait_for_function("!document.querySelector('#wzGo').hidden")
            page.wait_for_function("!document.querySelector('#wzReview').hidden")
            assert page.locator('#wzSave').is_disabled()
            assert all(r["grade"] == "flat" for r in preview.state(page)["wizard"]["summary"])
            assert page.request.post(preview.URL + '/api/calibration/wizard-save').status == 409
            page.locator('#wzSave').scroll_into_view_if_needed()
            page.screenshot(path=str(OUT / "invalid-review-640.png"))
            page.locator('#wzCancel').click()
            assert page.evaluate("document.documentElement.scrollWidth===document.documentElement.clientWidth")
            st = Storage(db)
            try:
                assert st.get("calibration") == calibration and st.gestures() == saved
            finally: st.close()
            checks.append("three_real_captures_bad_review_disabled_save_unchanged_db")
            assert not errors, errors
            (OUT / "results.json").write_text(json.dumps({"checks": checks, "page_errors": errors}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(checks, ensure_ascii=False), flush=True)
        except Exception:
            if "page" in locals(): page.screenshot(path=str(OUT / "failure.png"), full_page=True)
            raise
        finally:
            if browser: browser.close()
            server.terminate(); server.wait(timeout=10)


if __name__ == "__main__": main()

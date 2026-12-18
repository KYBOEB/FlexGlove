"""Отличает зависшее RAF-ожидание от неработающей навигации при browser zoom 150%."""
import json
from pathlib import Path
import sys
import tempfile

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import qa_gesture_preview as preview
from qa_laptop_layout import extension, zoom, navigation_state, NAVIGATION_TRACE, snapshot, wait_navigation, navigate

OUT = preview.ROOT / "docs/analysis/img/review-regressions"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rows, errors = [], []
    with tempfile.TemporaryDirectory(prefix="flexglove-navigation-") as temp, sync_playwright() as pw:
        temp = Path(temp)
        ext = temp / "extension"
        extension(ext)
        server = preview.start_server(temp / "test.db")
        browser = None
        try:
            browser = pw.chromium.launch_persistent_context(str(temp / "profile"), headless=True,
                channel="chromium", viewport={"width": 1024, "height": 600}, args=[
                    f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page = browser.pages[0]
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.add_init_script(f"({NAVIGATION_TRACE})()")
            page.add_init_script("""const nativeRAF=requestAnimationFrame.bind(window);
              window.requestAnimationFrame=callback=>nativeRAF(time=>{
                if(!window.__qaPauseFrames)callback(time);
              });""")
            page.goto(preview.URL + "/#gestures")
            worker = browser.service_workers[0] if browser.service_workers else browser.wait_for_event("serviceworker")
            assert zoom(worker, 1.5) == 1.5
            page.wait_for_function("innerWidth===683 && innerHeight===400", polling=50)
            # Контролируемо задерживаем hash до первого опроса и останавливаем только RAF.
            # Настоящий клик доставлен, приложение обрабатывает обычный hashchange.
            page.evaluate("""() => document.querySelector('.tab[href="#signals"]').addEventListener('click',e=>{
              e.preventDefault(); window.__qaPauseFrames=true;
            },{once:true})""")
            box = page.locator('.tab[href="#signals"]').bounding_box()
            page.locator('.tab[href="#signals"]').click()
            try:
                page.wait_for_function("""() => {
                  if(!window.__qaHashScheduled) {
                    window.__qaHashScheduled=true; setTimeout(()=>location.hash='#signals',50);
                  }
                  return !document.querySelector('#tab-signals').hidden;
                }""", timeout=700)
            except PlaywrightTimeout:
                rows.append({"case": "old_raf_wait_timed_out", "zoom": 1.5, "box": box, **navigation_state(page)})
            else:
                raise AssertionError("Контроль задержки RAF не воспроизвёл старое ложное падение")
            assert page.locator("#tab-signals").is_visible()
            wait_navigation(page, "signals", timeout=700)
            rows.append({"case": "timer_wait_confirms_real_navigation", **navigation_state(page)})
            snapshot(page, OUT / "raf-wait-visible-panel.png")
            # Негативный контроль: клик есть, перехода нет — новая проверка обязана упасть.
            page.evaluate("""() => document.querySelector('.tab[href="#settings"]').addEventListener('click',e=>{
              e.preventDefault();
            },{once:true})""")
            try:
                navigate(page, "settings", [], worker, timeout=700)
            except PlaywrightTimeout:
                rows.append({"case": "broken_navigation_still_fails", **navigation_state(page)})
            else:
                raise AssertionError("Проверка пропустила неработающую навигацию")
            # Перекрытую вкладку нельзя обходить кликом через evaluate/force.
            page.evaluate("""() => {
              const button=document.querySelector('.tab[href="#settings"]'),r=button.getBoundingClientRect();
              const blocker=document.createElement('div');blocker.id='qaTabBlocker';
              Object.assign(blocker.style,{position:'fixed',left:r.x+'px',top:r.y+'px',
                width:r.width+'px',height:r.height+'px',zIndex:99999,background:'white'});
              document.body.append(blocker);
            }""")
            try:
                try:
                    navigate(page, "settings", [], worker, timeout=700)
                except AssertionError:
                    rows.append({"case":"blocked_tab_still_fails",**navigation_state(page)})
                else:
                    raise AssertionError('Проверка пропустила перекрытую вкладку')
            finally:
                page.evaluate("document.querySelector('#qaTabBlocker').remove()")
            assert not errors, errors
        finally:
            (OUT / "navigation-wait.json").write_text(json.dumps({"checks": rows, "page_errors": errors},
                ensure_ascii=False, indent=2), encoding="utf-8")
            if browser:
                browser.close()
            server.terminate()
            server.wait(timeout=10)
    print(json.dumps([r["case"] for r in rows]), flush=True)


if __name__ == "__main__":
    main()

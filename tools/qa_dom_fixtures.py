"""Регрессия статических DOM-фикстур без locator-ожиданий. Пользовательские файлы не нужны."""
import json

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from qa_laptop_layout import dom_fixture, patch_dom


def main():
    checks = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content('<div id="proto" hidden><span id="cmd">Исходный текст</span></div>')
            page.evaluate("window.requestAnimationFrame=()=>0")
            for _ in range(30):
                with dom_fixture(page, [["#proto", "hidden", False], ["#cmd", "textContent", "Разогните палец"]]):
                    assert page.evaluate("!document.querySelector('#proto').hidden")
                assert page.evaluate("document.querySelector('#proto').hidden && document.querySelector('#cmd').textContent==='Исходный текст'")
            checks.append("setup_cleanup_without_raf_30_times")
            try:
                with dom_fixture(page, [["#proto", "hidden", False]]):
                    raise ValueError("capture failed")
            except ValueError:
                pass
            assert page.evaluate("document.querySelector('#proto').hidden")
            checks.append("cleanup_after_failed_capture")
            try:
                patch_dom(page, [["#proto", "hidden", False], ["#missing", "hidden", False]])
            except PlaywrightError as error:
                assert "expected 1 element, got 0" in str(error)
            else:
                raise AssertionError("Отсутствующий элемент пропущен")
            assert page.evaluate("document.querySelector('#proto').hidden")
            checks.append("missing_element_fails_before_any_mutation")
            page.evaluate("Object.defineProperty(document.querySelector('#proto'),'hidden',{get:()=>true,set:()=>{}})")
            try:
                patch_dom(page, [["#proto", "hidden", False]])
            except PlaywrightError as error:
                assert "final state differs" in str(error)
            else:
                raise AssertionError("Неприменённое изменение пропущено")
            checks.append("unchanged_final_state_fails")
        finally:
            browser.close()
    print(json.dumps(checks), flush=True)


if __name__ == "__main__":
    main()

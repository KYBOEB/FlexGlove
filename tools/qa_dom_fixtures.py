"""Регрессия статических DOM-фикстур без locator-ожиданий. Пользовательские файлы не нужны."""
import json

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from qa_laptop_layout import dom_fixture, patch_dom, table_scroll_state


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
            page.set_content('<div class="table-scroll" style="width:100px;overflow-x:auto"><div style="width:500px;height:20px"></div></div>')
            page.evaluate("window.requestAnimationFrame=()=>0")
            assert table_scroll_state(page) == {"overflow": True, "left": 0}
            page.evaluate("document.querySelector('.table-scroll').scrollLeft=50")
            assert table_scroll_state(page)["left"] == 50
            assert table_scroll_state(page, reset=True) == {"overflow": True, "left": 0}
            page.evaluate("document.querySelector('.table-scroll > div').style.width='50px'")
            assert table_scroll_state(page) == {"overflow": False, "left": 0}
            checks.append("table_scroll_reads_and_reset_without_raf")
            page.evaluate("document.querySelector('.table-scroll').remove()")
            try:
                table_scroll_state(page)
            except PlaywrightError as error:
                assert "Table scroll region is missing" in str(error)
            else:
                raise AssertionError("Отсутствующий регион прокрутки пропущен")
            checks.append("missing_table_scroll_region_fails")
        finally:
            browser.close()
    print(json.dumps(checks), flush=True)


if __name__ == "__main__":
    main()

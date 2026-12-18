"""Камера реальной 3D-руки при задержанном ResizeObserver и отрицательные контроли."""
import json
from pathlib import Path
import tempfile

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE, capture, wait_hand_frame

OUT=preview.ROOT/'docs/analysis/img/review-regressions'
GUARD='if (this._viewportWidth !== this.container.clientWidth || this._viewportHeight !== this.container.clientHeight) this._resize();'


def broken_viewport(route):
    response=route.fetch()
    source=response.text()
    assert source.count(GUARD)==1, 'Viewport negative control no longer matches the implementation'
    # Только в контроле браузер получает прежнее поведение без защиты кадра.
    route.fulfill(response=response,body=preview.instrument_source(source.replace(GUARD,'/* delayed observer negative control */')))


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    checks,errors=[],[]
    with tempfile.TemporaryDirectory(prefix='flexglove-viewport-') as tmp,sync_playwright() as pw:
        server=preview.start_server(Path(tmp)/'test.db')
        browser=None
        try:
            browser=pw.chromium.launch(args=['--use-angle=swiftshader','--enable-unsafe-swiftshader'])
            for broken in (False,True):
                page=browser.new_page(viewport={'width':1024,'height':600})
                page.add_init_script(THROTTLE)
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.route('**/hand3d.js?*',broken_viewport if broken else preview.instrument)
                page.route('**/*.glb?*',lambda route:route.abort())
                page.goto(preview.URL+'/#hand')
                page.wait_for_function("window.__qaHands?.[0]?.model?.kind==='primitive'")
                wait_hand_frame(page)
                rows=[];capture(page,rows,'viewport-initial',False,screenshot=False)
                page.evaluate('window.__qaHands[0]._ro.disconnect()')
                page.set_viewport_size({'width':1024,'height':720})
                if broken:
                    try:
                        wait_hand_frame(page,timeout=1000)
                    except PlaywrightTimeout:
                        assert page.evaluate('window.__qaHands[0].camera.view.fullHeight !== window.__qaHands[0].container.clientHeight')
                        checks.append('removed_guard_still_fails_with_delayed_observer')
                    else:
                        raise AssertionError('Viewport control accepted the old projection size')
                else:
                    wait_hand_frame(page,timeout=1000)
                    capture(page,rows,'viewport-observer-delayed',False,screenshot=False)
                    assert rows[-1]['stage']['height']!=rows[0]['stage']['height']
                    checks.append('current_frame_resizes_camera_even_without_observer')
                    page.evaluate("""() => {
                      const h=window.__qaHands[0],w=h.container.clientWidth,height=h.container.clientHeight;
                      h.camera.setViewOffset(w,height,0,(h.insets.bottom-h.insets.top)/2+20,w,height);
                    }""")
                    try:
                        capture(page,rows,'viewport-bad-center',False,screenshot=False)
                    except AssertionError:
                        assert rows[-1]['hand']['error']>10
                        checks.append('wrong_center_still_fails_unchanged_geometry_assertion')
                    else:
                        raise AssertionError('Geometry control accepted a displaced camera')
                page.close()
            assert not errors,errors
        finally:
            if browser:browser.close()
            server.terminate();server.wait(timeout=10)
    (OUT/'viewport-sync.json').write_text(json.dumps({'checks':checks,'page_errors':errors},indent=2),encoding='utf-8')
    print(json.dumps(checks),flush=True)


if __name__=='__main__':
    main()

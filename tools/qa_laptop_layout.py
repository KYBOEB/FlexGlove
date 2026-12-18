"""Проверка размещения с настоящим browser zoom (chrome.tabs.setZoom).

Отдельные временные профиль браузера и БД; пользовательские данные не меняются.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import sys
import subprocess
import base64
import time
import traceback

from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/analysis/img/laptop-layout"
SIZES = [(1920, 1080), (1366, 768), (1280, 720), (1024, 600), (853, 480), (640, 480)]


def patch_dom(page, changes):
    """Статическая фикстура: один вызов без locator-ожиданий, с проверкой до и после."""
    return page.evaluate("""changes => {
      const entries=changes.map(([selector,property,value])=>{
        const nodes=document.querySelectorAll(selector);
        if(nodes.length!==1)throw Error(`DOM fixture: ${selector}: expected 1 element, got ${nodes.length}`);
        if(!['hidden','textContent','innerHTML'].includes(property))throw Error(`DOM fixture: invalid property ${property}`);
        return {selector,property,value,element:nodes[0],before:nodes[0][property]};
      });
      for(const {element,property,value} of entries)element[property]=value;
      for(const {selector,element,property,value} of entries)
        if(element[property]!==value)throw Error(`DOM fixture: ${selector}.${property}: final state differs`);
      return entries.map(({selector,property,before})=>[selector,property,before]);
    }""", changes)


@contextmanager
def dom_fixture(page, changes):
    before = patch_dom(page, changes)
    try:
        yield
    finally:
        patch_dom(page, before)


MEASURE = """() => {
  const rect=selector => {
    const e=document.querySelector(selector);if(!e) return null;
    const r=e.getBoundingClientRect();
    return {x:r.x,y:r.y,width:r.width,height:r.height,client:e.clientWidth,scroll:e.scrollWidth};
  };
  const h=window.__qaHands?.[0];
  let hand=null;
  if(h?.model && h.container.clientWidth && h.container.clientHeight) {
    h.scene.updateMatrixWorld(true); h.camera.updateMatrixWorld(true);
    const m=h.model;
    const anchor=m.kind==='gltf'
      ? m.mesh.skeleton.bones.find(b=>b.name==='wrist').getWorldPosition(h.camera.position.clone())
          .lerp(m.chains.middle.bones[1].getWorldPosition(h.camera.position.clone()),.5)
      : h.handGroup.localToWorld(m.anchor.clone());
    const world=anchor.toArray(); anchor.project(h.camera);
    const w=h.container.clientWidth, height=h.container.clientHeight;
    const actual=[(anchor.x+1)*w/2,(1-anchor.y)*height/2];
    const expected=[w/2,(h.insets.top+height-h.insets.bottom)/2];
    const bounds={left:Infinity,right:-Infinity,top:Infinity,bottom:-Infinity};
    if(m.kind==='gltf') m.mesh.skeleton.update();
    m.root.traverse(o=>{
      if(!o.isMesh) return;
      const v=h.camera.position.clone();
      for(let i=0;i<o.geometry.attributes.position.count;i++) {
        o.getVertexPosition(i,v).applyMatrix4(o.matrixWorld).project(h.camera);
        const x=(v.x+1)*w/2,y=(1-v.y)*height/2;
        bounds.left=Math.min(bounds.left,x);bounds.right=Math.max(bounds.right,x);
        bounds.top=Math.min(bounds.top,y);bounds.bottom=Math.max(bounds.bottom,y);
      }
    });
    hand={kind:m.kind,side:h.hand,world,actual,expected,
      error:Math.hypot(actual[0]-expected[0],actual[1]-expected[1]),bounds,
      insets:h.insets,direction:h.camera.position.clone().sub(h.controls.target).normalize().toArray(),
      pan:h.controls.enablePan,damping:h.controls.enableDamping,autoRotate:h.controls.autoRotate};
  }
  return {inner:[innerWidth,innerHeight],client:document.documentElement.clientWidth,
    scroll:document.documentElement.scrollWidth,dpr:devicePixelRatio,
    pageScroll:[scrollX,scrollY],topbar:rect('.topbar'),
    stage:rect('.stage'),canvas:rect('#hand3d canvas'),hand,
    table:rect('.ch-table'),tableScroll:document.querySelector('.table-scroll')?.scrollWidth,
    unexpectedScroll:[...document.querySelectorAll('.card,.side,.modal-box,.proto-box,.tool')]
      .filter(e=>e.getBoundingClientRect().width && e.scrollWidth>e.clientWidth)
      .map(e=>({class:e.className,client:e.clientWidth,scroll:e.scrollWidth}))};
}"""

THROTTLE = """const nativeRAF=window.requestAnimationFrame.bind(window);
const nativeCancel=window.cancelAnimationFrame.bind(window), pending=new Map();let sequence=0;
window.requestAnimationFrame=callback=>{
  const id=++sequence;
  const timer=setTimeout(()=>{
    const frame=nativeRAF(stamp=>{pending.delete(id);callback(stamp);});pending.set(id,{frame});
  },65);pending.set(id,{timer});return id;
};
window.cancelAnimationFrame=id=>{const e=pending.get(id);if(e?.timer!==undefined)clearTimeout(e.timer);
  if(e?.frame!==undefined)nativeCancel(e.frame);pending.delete(id);};"""

NAVIGATION_TRACE = """() => {
  window.__qaNavigation = [];
  const heartbeat=()=>{window.__qaRafAt=performance.now();requestAnimationFrame(heartbeat);};
  requestAnimationFrame(heartbeat);
  for (const type of ['pointerdown','pointerup','click','hashchange','resize'])
    window.addEventListener(type, e => {
      const target=e.target instanceof Element ? e.target.closest('a,button,canvas') : null;
      window.__qaNavigation.push({type,at:performance.now(),x:e.clientX,y:e.clientY,tab:target?.dataset.tab,
        target:target?.outerHTML.slice(0,400),hash:location.hash,
        inner:[innerWidth,innerHeight],dpr:devicePixelRatio});
      if(window.__qaNavigation.length>80)window.__qaNavigation.shift();
    },true);
}"""


def navigation_state(page):
    return page.evaluate("""() => ({hash:location.hash,
      selected:document.querySelector('.tab.active')?.dataset.tab,
      inner:[innerWidth,innerHeight],outer:[outerWidth,outerHeight],dpr:devicePixelRatio,
      viewport:{width:visualViewport.width,height:visualViewport.height,scale:visualViewport.scale},
      rafAgeMs:window.__qaRafAt===undefined ? null : performance.now()-window.__qaRafAt,
      scroll:[scrollX,scrollY],events:window.__qaNavigation,
      elements:[...document.querySelectorAll('.tab,.page,.modal,.topbar')].map(e=>({
        id:e.id,tab:e.dataset.tab,hidden:e.hidden,display:getComputedStyle(e).display,
        visibility:getComputedStyle(e).visibility,rect:e.getBoundingClientRect().toJSON()}))})""")


def navigate(page, tab, attempts, worker, timeout=10000):
    # После resize Windows иногда зависает в служебном поиске Locator, хотя
    # вкладка уже видна и RAF работает. Снимаем геометрию атомарно, проверяем
    # попадание в реальный элемент и посылаем обычный клик мыши по его центру.
    target = page.evaluate("""tab => {
      const buttons=document.querySelectorAll(`.tab[href="#${tab}"]`);
      if(buttons.length!==1)throw Error(`Expected one tab ${tab}, got ${buttons.length}`);
      const button=buttons[0], r=button.getBoundingClientRect(), style=getComputedStyle(button);
      const x=r.x+r.width/2,y=r.y+r.height/2, hit=document.elementFromPoint(x,y);
      return {box:r.toJSON(),visible:r.width>0 && r.height>0 && style.display!=='none' && style.visibility==='visible',
        enabled:!button.hasAttribute('disabled') && button.getAttribute('aria-disabled')!=='true',
        inViewport:x>=0 && y>=0 && x<innerWidth && y<innerHeight,
        hit:hit?.closest('.tab')===button,blockedBy:hit?.outerHTML.slice(0,400),x,y};
    }""", tab)
    attempt = {"target": tab, "zoom": zoom_value(worker), "before": navigation_state(page),
               **target}
    box = attempt["box"]
    if box:
        attempt["click_center"] = {"x":box["x"]+box["width"]/2, "y":box["y"]+box["height"]/2}
    attempts.append(attempt)
    started = time.monotonic()
    try:
        assert target['visible'] and target['enabled'] and target['inViewport'] and target['hit'], attempt
        page.mouse.click(target['x'],target['y'])
        wait_navigation(page, tab, timeout=timeout)
    finally:
        attempt["elapsed_s"] = time.monotonic() - started
        attempt["after"] = navigation_state(page)
        if sys.exc_info()[0]:
            print(json.dumps({"navigation_failure":attempt},ensure_ascii=True),flush=True)


def wait_navigation(page, tab, timeout=10000):
    # DOM-навигация не зависит от кадров WebGL. RAF-поллинг может перестать
    # проверять уже видимую вкладку при задержке кадров (Windows SwiftShader).
    page.wait_for_function("""tab => {
      const panel=document.querySelector('#tab-'+tab), button=document.querySelector('.tab.active');
      return location.hash==='#'+tab && button?.dataset.tab===tab &&
        button.getAttribute('aria-current')==='page' && !panel.hidden &&
        panel.getBoundingClientRect().width>0 && panel.getBoundingClientRect().height>0 &&
        getComputedStyle(panel).visibility==='visible' && getComputedStyle(panel).display!=='none';
    }""", arg=tab, polling=50, timeout=timeout)


def zoom_value(worker):
    return worker.evaluate("""async () => {
      const tab=(await chrome.tabs.query({})).find(t=>t.url?.startsWith('http://127.0.0.1:'));
      return chrome.tabs.getZoom(tab.id);
    }""")


def wait_hand_frame(page, timeout=10000):
    # Ждём кадр текущей модели и текущего размера, а не достижения нужной
    # геометрии. Само центрирование и границы по-прежнему проверяются отдельно.
    page.wait_for_function("""() => {
      const h=window.__qaHands?.[0];
      if(!h?.container.offsetParent)return true;
      const frame=h.__qaFrameViewport,w=h.container.clientWidth,height=h.container.clientHeight;
      return !!h.model && h.__qaFrameModel===h.model && frame?.width===w && frame.height===height
        && frame.viewWidth===w && frame.viewHeight===height;
    }""", polling=50, timeout=timeout)


def capture(page, rows, label, baseline, screenshot=True):
    page.wait_for_timeout(160)
    long_values(page)
    wait_hand_frame(page)
    row = {"case": label, **page.evaluate(MEASURE)}
    rows.append(row)
    if screenshot:
        snapshot(page, OUT / f"{'before' if baseline else 'after'}-{label}.png")
    if not baseline:
        assert row["scroll"] <= row["client"], row
        assert not row["unexpectedScroll"], row
        if row["hand"]:
            h = row["hand"]
            assert h["error"] < .01, row
            assert not (h["pan"] or h["damping"] or h["autoRotate"]), row
            assert abs(row["canvas"]["width"] - row["stage"]["width"]) < 1, row
            b = h["bounds"]
            assert b["left"] >= 0 and b["right"] <= row["stage"]["width"], row
            assert b["top"] >= h["insets"]["top"] and b["bottom"] <= row["stage"]["height"] - h["insets"]["bottom"], row
    return row


def snapshot(page, path):
    # Playwright задаёт clip в координатах CSS, который при tab zoom + scroll
    # может захватить пустоту. CDP без clip снимает фактическую область браузера.
    if not hasattr(page, '_layout_cdp'):
        page._layout_cdp = page.context.new_cdp_session(page)
    result=page._layout_cdp.send('Page.captureScreenshot',{'format':'png','captureBeyondViewport':False})
    path.write_bytes(base64.b64decode(result['data']))


def reachable(page, selector, baseline):
    button = page.locator(selector)
    button.scroll_into_view_if_needed()
    if not baseline:
        button.click(trial=True)
        box = button.bounding_box()
        assert box["y"] >= 0 and box["y"] + box["height"] <= page.evaluate("innerHeight"), (selector, box)


def table_scroll_state(page, *, reset=False):
    # Регион постоянный и уже отрисован. Locator.evaluate заново ожидает selector
    # в utility world, что на Windows могло зависнуть до чтения самого значения.
    # Отсутствие региона остаётся ошибкой, а не поводом пропустить проверку.
    return page.evaluate("""reset => {
      const e=document.querySelector('.table-scroll');
      if(!e)throw Error('Table scroll region is missing');
      if(reset)e.scrollLeft=0;
      return {overflow:e.scrollWidth>e.clientWidth,left:e.scrollLeft};
    }""", reset)


def scroll_existing(page, selector):
    # Постоянный элемент уже открытой вкладки: проверяем DOM напрямую, без
    # повторного waitForSelector в utility world, и проверяем результат scroll.
    return page.evaluate("""selector => {
      const nodes=document.querySelectorAll(selector);
      if(nodes.length!==1)throw Error(`Scroll target ${selector}: expected 1 element, got ${nodes.length}`);
      const e=nodes[0],style=getComputedStyle(e),before=e.getBoundingClientRect();
      if(!before.width || !before.height || style.visibility!=='visible' || style.display==='none')
        throw Error(`Scroll target ${selector}: not visible`);
      e.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
      const after=e.getBoundingClientRect();
      if(after.bottom<=0 || after.top>=innerHeight || after.right<=0 || after.left>=innerWidth)
        throw Error(`Scroll target ${selector}: outside viewport after scroll`);
      return {before:before.toJSON(),after:after.toJSON(),scroll:[scrollX,scrollY]};
    }""", selector)


def long_values(page):
    # Только текстовые поля браузерной фикстуры, без записи в БД/подключения COM.
    page.evaluate("""() => {
      const text='COM123: Стандартный последовательный порт по Bluetooth — ESP32_Glove_Sensor_'.repeat(4);
      const select=document.querySelector('#serialPort');
      select.replaceChildren(new Option(text,'COM123',true,true));
      document.querySelector('#audioFolder').textContent='C:/Users/ДлинноеИмя/'.repeat(15);
      const name=document.createElement('strong');name.textContent='ДлинноеНазваниеЖеста'.repeat(15);
      let row=document.querySelector('#qaLongGesture');
      if(!row) {row=document.createElement('div');row.id='qaLongGesture';row.className='learned-gesture';
        document.querySelector('#gestureList').append(row);}
      row.replaceChildren(name);
      document.querySelector('#dbgWarn').textContent='ДлинноеПредупреждение'.repeat(30);
      for(const id of ['sideSrc','srcName','srcMsg']) document.getElementById(id).textContent=text;
      document.querySelector('.debug').open=true;
    }""")


def extension(directory):
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({
        "manifest_version": 3, "name": "FlexGlove layout QA", "version": "1.0",
        "permissions": ["tabs"], "background": {"service_worker": "worker.js"},
    }), encoding="utf-8")
    (directory / "worker.js").write_text("chrome.runtime.onInstalled.addListener(() => {});", encoding="utf-8")


def static_route(body, content_type):
    return lambda route: route.fulfill(body=body, content_type=content_type)


def zoom(worker, factor):
    return worker.evaluate("""async factor => {
      const tabs=await chrome.tabs.query({});
      const tab=tabs.find(t=>t.url?.startsWith('http://127.0.0.1:'));
      await chrome.tabs.setZoom(tab.id, factor);
      return await chrome.tabs.getZoom(tab.id);
    }""", factor)


def main():
    global OUT
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--browser")
    parser.add_argument("--smoke", action="store_true", help="Короткая матрица для CI")
    parser.add_argument("--joints", action="store_true", help="Шесть каналов и суставный профиль")
    parser.add_argument("--visual-only", action="store_true", help="Повтор снимков без вращений и промежуточного resize")
    args = parser.parse_args()
    OUT = OUT / ("joints" if args.joints else "legacy")
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="flexglove-layout-") as temporary, sync_playwright() as pw:
        temporary = Path(temporary)
        ext = temporary / "extension"
        extension(ext)
        server = preview.start_server(temporary / "qa.db")
        options = dict(headless=True, channel="chromium", viewport={"width": 1180, "height": 620},
                       args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                             "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
        if args.browser:
            options["executable_path"] = args.browser
        browser = None
        rows, errors, navigation, completed = [], [], [], False
        try:
            browser = pw.chromium.launch_persistent_context(str(temporary / "profile"), **options)
            worker = browser.service_workers[0] if browser.service_workers else browser.wait_for_event("serviceworker")
            page = browser.pages[0]
            page.set_default_timeout(10000)
            page.add_init_script(THROTTLE)
            page.add_init_script(f"({NAVIGATION_TRACE})()")
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/hand3d.js?*", preview.instrument)
            if args.baseline:
                # Сравнение CSS с исходным main; новые div без этих стилей не ограничивают таблицы.
                source=subprocess.check_output(['git','show','494b6a7:host/flexglove/web/style.css'],cwd=ROOT).decode('utf-8')
                page.route('**/style.css?*',static_route(source,'text/css'))
            page.goto(preview.URL)
            page.wait_for_function("window.__qaHands?.[0]?.model?.kind==='gltf'")
            if args.joints:
                assert page.request.post(preview.URL+"/api/settings",data={"pose_version":"joints-v1"}).ok
                assert page.request.post(preview.URL+"/api/connect",data={"kind":"mock","n_channels":6}).ok
                page.wait_for_function("document.querySelectorAll('#fingerMap select').length===6")
            if args.probe:
                for factor in [1, 1.25, 1.5]:
                    print(zoom(worker, factor), flush=True)
                    page.wait_for_timeout(300)
                    print(page.evaluate("({width:innerWidth,height:innerHeight,dpr:devicePixelRatio,scale:visualViewport.scale})"), flush=True)
                page.locator('.tab[href="#signals"]').click()
                scroll_existing(page, '#chBody')
                page.wait_for_timeout(500)
                print(page.evaluate("({y:scrollY,top:document.querySelector('.topbar').getBoundingClientRect().top,table:document.querySelector('#chBody').getBoundingClientRect().toJSON()})"),flush=True)
                snapshot(page,OUT/'probe-native.png')
                page.locator('.tab[href="#hand"]').click()
                page.wait_for_timeout(200)
                print('return-to-hand',page.evaluate("({y:scrollY,stage:document.querySelector('.stage').getBoundingClientRect().toJSON()})"),flush=True)
                completed = True
                return
            page.wait_for_function("document.querySelector('#calStatus').textContent.includes('известные')")
            long_values(page)
            sizes = [(1180, 620), *SIZES] if args.baseline else SIZES
            if args.smoke:
                sizes = [(1024, 600), (640, 480)]
            models = [("gltf", "right")] if args.baseline else [(k, s) for k in ["gltf", "primitive"] for s in ["right", "left"]]
            if args.smoke:
                models = [("gltf", "right"), ("primitive", "left")]
            for kind, side in models:
                if kind == "primitive":
                    page.route("**/*.glb?*", lambda route: route.abort())
                assert page.request.post(preview.URL+"/api/settings",data={"hand":side}).ok
                page.evaluate("""async side=>{
                  const h=window.__qaHands[0];
                  // Повторная загрузка нужна и при переходе glTF → примитив той же стороны.
                  h.hand=null;h.setHand(side);await h.ready;
                }""", side)
                page.wait_for_function("args=>window.__qaHands[0].model.kind===args[0] && window.__qaHands[0].hand===args[1]", arg=[kind, side])
                for width, height in sizes:
                    page.set_viewport_size({"width": width, "height": height})
                    for factor in ([1, 1.5] if args.smoke else [1, 1.25, 1.5]):
                        assert zoom(worker, factor) == factor
                        tag = f"{width}x{height}-z{int(factor*100)}-{kind}-{side}"
                        print(tag, flush=True)
                        for tab in ["hand", "gestures", "signals", "settings", "hand"]:
                            prior_tab=page.evaluate("document.querySelector('.tab.active')?.dataset.tab")
                            navigate(page, tab, navigation, worker)
                            if not args.baseline and prior_tab != tab:
                                page.wait_for_function('scrollY===0 && scrollX===0', polling=50)
                            if tab == "settings":
                                page.locator('#srcKind [data-kind="serial"]').click()
                            capture(page, rows, f"{tag}-{tab}-{len(rows)}", args.baseline)
                            if tab=='signals':
                                scroll_existing(page, '#chBody')
                                capture(page,rows,tag+'-channel-table',args.baseline)
                                region=page.locator('.table-scroll').first
                                if not args.baseline and table_scroll_state(page)['overflow']:
                                    region.focus()
                                    page.keyboard.press('ArrowRight')
                                    page.wait_for_timeout(150)
                                    assert table_scroll_state(page)['left']>0
                                    assert page.evaluate('scrollX')==0
                                    assert table_scroll_state(page, reset=True)['left']==0
                        if args.baseline:
                            continue
                        if not args.visual_only:
                            # Вращение мышью и IMU, затем resize и возврат через вкладки.
                            page.locator(".stage").scroll_into_view_if_needed()
                            box = page.locator("#hand3d canvas").bounding_box()
                            x,y=box["x"]+box["width"]*.5,box["y"]+box["height"]*.45
                            page.mouse.move(x,y);page.mouse.down();page.mouse.move(x+55,y+25,steps=4);page.mouse.up()
                            rotated = capture(page, rows, tag+"-mouse", False, screenshot=False)
                            for pose in [{"roll":70,"pitch":0,"yaw":0},{"roll":0,"pitch":-70,"yaw":70}]:
                                assert page.request.post(preview.URL+"/api/mock",data=pose).ok
                                page.wait_for_timeout(250)
                                capture(page, rows, tag+f'-imu-{pose["roll"]}', False, screenshot=False)
                            page.set_viewport_size({"width":width-37,"height":height-29})
                            capture(page, rows, tag+"-resize", False, screenshot=False)
                            navigate(page, 'signals', navigation, worker)
                            page.set_viewport_size({"width":width,"height":height})
                            navigate(page, 'hand', navigation, worker)
                            returned = capture(page, rows, tag+"-return", False, screenshot=False)
                            assert max(abs(a-b) for a,b in zip(rotated["hand"]["direction"],returned["hand"]["direction"])) < 1e-9
                        navigate(page, 'gestures', navigation, worker)
                        page.locator("#createGesture").click()
                        page.locator("#gestureName").fill("ДлинноеНазвание"*5)
                        reachable(page,"#gestureTrain",False)
                        capture(page, rows, tag+"-training", False)
                        # Поза и ракурс должны зеркалироваться в момент вывода кадра.
                        mirror=page.evaluate("window.__qaHands.at(-1).__qaMirrorAtRender")
                        assert mirror and mirror["quaternionError"]<1e-10 and mirror["bendError"]<1e-10, mirror
                        directions=page.evaluate("window.__qaHands.filter(h=>!h.disposed).map(h=>h.camera.position.clone().sub(h.controls.target).normalize().toArray())")
                        assert max(abs(a-b) for a,b in zip(*directions))<1e-9, directions
                        page.locator("#gestureClose").click()
                        navigate(page, 'settings', navigation, worker)
                        # Демо запрещает реальную запись калибровки: открываем только UI мастера.
                        with dom_fixture(page, [
                            ["#wizard", "hidden", False],
                            ["#wzTitle", "textContent", "Выпрямите пальцы и удерживайте 3 секунды"],
                            ["#wzPose", "hidden", False], ["#wzReview", "hidden", True],
                            ["#wzRows", "innerHTML", ""], ["#wzSave", "hidden", True],
                        ]):
                            reachable(page,"#wzGo",False)
                            capture(page, rows, tag+"-calibration", False)
                            patch_dom(page, [
                                ["#wzPose", "hidden", True], ["#wzReview", "hidden", False],
                                ["#wzRows", "innerHTML", '<tr><td>S1</td><td>указательный</td><td>123456</td><td>123456</td><td>123456</td><td>123456 / 123456</td><td>123456</td><td>хорошо</td></tr>'],
                                ["#wzSave", "hidden", False],
                            ])
                            reachable(page,"#wzSave",False)
                            capture(page, rows, tag+"-calibration-review", False)
                        navigate(page, 'signals', navigation, worker)
                        # Размещение окна протокола без записи CSV в пользовательскую папку.
                        with dom_fixture(page, [["#proto", "hidden", False],
                                                ["#protoCmd", "textContent", "Разогните палец"]]):
                            reachable(page,'#protoCancel',False)
                            capture(page,rows,tag+'-protocol',False)
                        navigate(page, 'hand', navigation, worker)
                        reachable(page,"#viewReset",False)
                        page.locator("#viewReset").click()
            # Нет WebGL: должен оставаться доступен штатный 2D-силуэт обеих рук.
            if not args.baseline:
                page.close()
                page=browser.new_page()
                page.add_init_script("""const original=HTMLCanvasElement.prototype.getContext;
                  HTMLCanvasElement.prototype.getContext=function(kind,...args) {
                    return kind.startsWith('webgl') ? null : original.call(this,kind,...args);
                  };""")
                page.on("pageerror",lambda e: errors.append(str(e)))
                page.goto(preview.URL)
                for side in ['right','left']:
                    assert page.request.post(preview.URL+'/api/settings',data={'hand':side}).ok
                    for width,height in sizes:
                        page.set_viewport_size({'width':width,'height':height})
                        for factor in ([1,1.5] if args.smoke else [1,1.25,1.5]):
                            assert zoom(worker,factor)==factor
                            page.locator('#hand2d').wait_for(state='visible')
                            capture(page,rows,f'{width}x{height}-z{int(factor*100)}-2d-{side}',False)
            assert not errors, errors
            completed = True
        finally:
            if 'page' in locals() and sys.exc_info()[0]:
                try:
                    snapshot(page,OUT / 'failure.png')
                except Exception as error:
                    print(f'Не удалось снять кадр ошибки: {error}',flush=True)
            filename = ("probe.json" if args.probe else "baseline.json" if args.baseline else
                        "smoke.json" if args.smoke else "visual.json" if args.visual_only else "results.json")
            (OUT / filename).write_text(json.dumps({"completed":completed,"results":rows,"page_errors":errors,
                                                  "navigation":navigation,
                                                  "failure":navigation_state(page) if sys.exc_info()[0] and 'page' in locals() else None,
                                                  "exception":traceback.format_exc() if sys.exc_info()[0] else None,
                                                  "browser":browser.browser.version if browser and browser.browser else None},
                                                  ensure_ascii=False,indent=2),encoding="utf-8")
            try:
                if browser:
                    browser.close()
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == "__main__":
    main()

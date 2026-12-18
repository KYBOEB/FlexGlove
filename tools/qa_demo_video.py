"""Настоящий Chromium: обычный CSV, подтверждённые эффекты и скрываемая панель.

Без --profile создаётся временная синтетическая БД для CI. --profile проверяет
копию указанной демонстрационной БД и её CSV, не изменяя исходные файлы.
"""
import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
import traceback

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import qa_gesture_preview as preview
from qa_laptop_layout import MEASURE, THROTTLE, extension, zoom, wait_navigation, wait_hand_frame
from qa_state_wait import wait_state

ROOT = preview.ROOT
OUT = ROOT / "docs/analysis/img/review-regressions/demo-video"


def fixture(db):
    sys.path.insert(0, str(ROOT / "host"))
    from flexglove.engine import Engine
    from flexglove.storage import Storage
    storage = Storage(db)
    storage.put_many({"pose_version": "joints-v1", "hand": "left", "effects_enabled": True,
                      "calibration": {"open": [1000] * 6, "fist": [3000] * 6},
                      "pipeline": {"preset": "custom", "config": [{"type": "ema", "alpha": 1}]}})
    now = [100.]
    engine = Engine(storage, db.parent, clock=lambda: now[0])
    engine.on_source_status(kind="replay", connected=True)
    poses = [("Внимание", [0, 0, 0, 1, 1, 1], "attention"),
             ("Говорим", [1, 1, 1, 0, 0, 0], "talk"),
             ("Вместе", [1] * 6, "together")]

    def feed(pose, count):
        for _ in range(count):
            now[0] += .05
            engine.on_raw(";".join(str(1000 + 2000 * v) for v in pose))
            engine.tick(now[0])

    for name, pose, effect in poses:
        feed(pose, 12)
        engine.train_gesture(name, effect=effect)
        feed(pose, 23)
        assert engine.gestures.training_result["status"] == "saved"
    storage.close()
    # Чистый CI-стенд на штатной номинальной частоте 50 Гц. Реальная
    # демонстрационная запись на 20 Гц проверяется отдельно через --profile.
    rate = 50
    samples = [[.4] * 6] * 75
    for _, pose, _ in poses:
        samples += [pose] * 213 + [[.4] * 6] * 87
    return "Time (s);S1;S2;S3;S4;S5;S6\n" + "\n".join(
        f"{i / rate:.2f};" + ";".join(str(1000 + 2000 * v) for v in pose)
        for i, pose in enumerate(samples))


TRACE = """() => {
  window.__effectFrames=[]; window.__births=[]; window.__panelClicks=[]; window.__particleFrames=[];
  const clicks=new WeakMap();
  document.addEventListener('click',e=>{
    if(!e.target.closest('#handPanelToggle'))return;
    clicks.set(e,{nodes:[...document.querySelectorAll('.emoji-particle')],at:performance.now()});
  },true);
  document.addEventListener('click',e=>{
    const click=clicks.get(e);if(!click)return;
    window.__panelClicks.push({at:click.at,before:click.nodes.length,
      remaining:click.nodes.filter(n=>n.isConnected).length,
      collapsed:document.querySelector('#tab-hand').classList.contains('panel-collapsed')});
  });
  const frame=()=>{
    const nodes=[...document.querySelectorAll('.emoji-particle')];
    if(nodes.length)window.__particleFrames.push({at:performance.now(),
      collapsed:document.querySelector('#tab-hand').classList.contains('panel-collapsed'),
      panelHidden:getComputedStyle(document.querySelector('#handPanel')).visibility==='hidden',
      visible:nodes.filter(n=>{
        const r=n.getBoundingClientRect(),s=getComputedStyle(n),layer=getComputedStyle(n.parentElement);
        return r.bottom>0 && r.top<innerHeight && +s.opacity>.1 && s.visibility==='visible'
          && layer.visibility==='visible' && layer.display!=='none' && +layer.opacity>.1;
      }).length});
    requestAnimationFrame(frame);
  };requestAnimationFrame(frame);
  const original=GestureEffects.prototype.update;
  GestureEffects.prototype.update=function(s) {
    const before=this.particles.size, seq=this.cursor.sequence;
    original.call(this,s);
    if(seq!==this.cursor.sequence || this.particles.size>before)window.__effectFrames.push({
      session:s.gesture_system.session,sequence:s.gesture_system.triggered?.sequence,
      event:s.gesture_system.triggered,candidate:s.gesture_system.candidate,
      added:this.particles.size-before,enabled:s.effects_enabled,hidden:document.hidden,
      reduced:this.motion.matches,source:s.source,profile:s.gesture_system.profile,
      cursor:{session:this.cursor.session,sequence:this.cursor.sequence}});
  };
  new MutationObserver(rs=>rs.forEach(r=>r.addedNodes.forEach(n=>{
    window.__births.push({emoji:n.textContent,at:performance.now(),top:n.getBoundingClientRect().top});
  }))).observe(document.querySelector('#gestureEffects'),{childList:true});
}"""


def geometry(page):
    wait_hand_frame(page)
    m = page.evaluate(MEASURE)
    assert m["scroll"] == m["client"], m
    h = m["hand"]
    assert h and h["kind"] == "gltf" and h["error"] < .01, m
    assert h["bounds"]["left"] >= 0 and h["bounds"]["right"] <= m["stage"]["width"], m
    assert h["bounds"]["top"] >= 0 and h["bounds"]["bottom"] <= m["stage"]["height"], m
    return m


def toggle(page, collapsed):
    button = page.locator('#handPanelToggle')
    assert button.get_attribute('aria-expanded') == str(collapsed).lower()
    button.click()
    page.wait_for_timeout(380)
    assert button.get_attribute('aria-expanded') == str(not collapsed).lower()
    assert page.locator('#handPanel').evaluate('(e)=>e.inert') == collapsed
    if collapsed:
        assert page.locator('#handPanel').evaluate("e=>getComputedStyle(e).visibility") == 'hidden'
        # inert запрещает даже программную фокусировку потомка.
        assert page.locator('#viewReset').evaluate('(e)=>{e.focus();return document.activeElement!==e;}')
        assert page.locator('#handPanel').evaluate('e=>!e.contains(document.activeElement)')
    return geometry(page)


def main():
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--negative-control', action='store_true')
    args = parser.parse_args()
    if args.negative_control:
        OUT = OUT / 'negative-control'
    OUT.mkdir(parents=True, exist_ok=True)
    errors, rows, checks = [], [], []
    with tempfile.TemporaryDirectory(prefix='flexglove-video-') as tmp, sync_playwright() as pw:
        tmp = Path(tmp)
        db = tmp / 'qa.db'
        if args.profile:
            shutil.copy2(args.profile / 'IMG_8159-synthetic.db', db)
            csv = (args.profile / 'IMG_8159_synthetic_20Hz.csv').read_text(encoding='utf-8-sig')
        else:
            csv = fixture(db)
        server = preview.start_server(db)
        browser = None
        try:
            ext = tmp / 'extension'
            extension(ext)
            browser = pw.chromium.launch_persistent_context(str(tmp / 'browser'), headless=True,
                channel='chromium', viewport={'width':1366,'height':768},
                record_video_dir=str(OUT / 'video'), record_video_size={'width':1366,'height':768},
                args=[f'--disable-extensions-except={ext}', f'--load-extension={ext}',
                      '--use-angle=swiftshader','--enable-unsafe-swiftshader'])
            worker = browser.service_workers[0] if browser.service_workers else browser.wait_for_event('serviceworker')
            page = browser.pages[0]
            page.add_init_script(THROTTLE)
            page.route('**/hand3d.js?*', preview.instrument)
            page.on('pageerror', lambda e: errors.append(str(e)))
            sockets = []
            def ws(route):
                sockets.append(route)
                route.connect_to_server()
            page.route_web_socket('**/ws', ws)
            page.goto(preview.URL + '/#hand')
            page.wait_for_function("window.__qaHands?.[0]?.model?.kind==='gltf'")
            page.evaluate(TRACE)
            page.screenshot(path=str(OUT / 'hand-initial-open.png'))
            if args.negative_control:
                page.add_style_tag(content='body:has(#tab-hand.panel-collapsed) #gestureEffects { visibility: hidden; }')
            s = preview.state(page)
            assert s['effects_enabled'] is True
            assert len(s['gesture_system']['templates']) == 3
            assert {t['effect'] for t in s['gesture_system']['templates']} == {'attention','talk','together'}
            assert all(t['audio'] is None for t in s['gesture_system']['templates'])
            # Координаты измерены до коротких эффектов. Обычный locator.click
            # ждёт несколько тяжёлых WebGL-кадров при проверке стабильности.
            # Настоящий mouse.click не ждёт их; доставку доказывают click-трассы.
            controls = page.evaluate('''() => {
              const stage=document.querySelector('.stage').getBoundingClientRect();
              const b=document.querySelector('#handPanelToggle').getBoundingClientRect();
              return {stage:stage.toJSON(),open:[b.x+b.width/2,b.y+b.height/2],
                closed:[b.x+b.width/2+document.querySelector('#tab-hand').clientWidth-stage.width,b.y+b.height/2]};
            }''')
            assert page.request.post(preview.URL + '/api/connect', data={
                'kind':'replay','text':csv,'name':'six-channel-synthetic.csv','loop':False}).ok
            # Три настоящих подтверждения из CSV; candidate и таймер не вызывают эффект.
            found = set()
            deadline = time.monotonic() + 65
            while len(found) < 3 and time.monotonic() < deadline:
                page.wait_for_timeout(100)
                events = page.evaluate('window.__effectFrames.filter(e=>e.added===6)')
                for e in events:
                    effect = e['event']['effect']
                    if effect in found:
                        continue
                    found.add(effect)
                    print('CSV effect:', effect, flush=True)
                    assert e['profile'] == 'replay' and not e['source'].get('reference_view') and not e['source'].get('relative_view')
                    page.wait_for_timeout(300)
                    particles = page.evaluate('''() => [...document.querySelectorAll('.emoji-particle')].map(e=>({
                      emoji:e.textContent,rect:e.getBoundingClientRect().toJSON(),
                      opacity:getComputedStyle(e).opacity}))''')
                    assert len(particles) == 6 and all(0 < p['rect']['top'] < 768 and float(p['opacity']) > .5 for p in particles), particles
                    stage = controls['stage']
                    page.mouse.move(stage['x']+stage['width']*.45,stage['y']+stage['height']*.5)
                    page.mouse.down()
                    page.mouse.move(stage['x']+stage['width']*.47,stage['y']+stage['height']*.51,steps=2)
                    page.mouse.up()
                    # Снимки и обход всех вершин glTF на Windows CI могут занять
                    # больше времени, чем жизнь частиц. Сам клик проверяем в его
                    # задаче браузера, видимость — на настоящих кадрах после него.
                    page.mouse.click(*controls['open'])
                    click = page.evaluate('window.__panelClicks.at(-1)')
                    assert click['collapsed'] and click['before'] == click['remaining'] == 6, click
                    try:
                        page.wait_for_function('''at=>window.__particleFrames.some(f=>f.at>=at && f.collapsed && f.panelHidden && f.visible===6)''',
                                               arg=click['at'],polling=50,timeout=1800)
                    except PlaywrightTimeout:
                        if not args.negative_control:
                            raise
                        print('Negative control: hidden overlay rejected after real panel click',flush=True)
                        return
                    assert not args.negative_control, 'Negative control accepted hidden particles'
                    # До следующего эпизода не снимаем PNG и не обходим glTF:
                    # GPU readback задерживает Python и следующий эпизод тоже.
                    # Во время вылета пишется непрерывное видео и реальные кадры
                    # видимости; снимки обеих панелей делает матрица ниже.
                    page.mouse.click(*controls['closed'])
                    page.wait_for_function("document.querySelector('#handPanelToggle').getAttribute('aria-expanded')==='true'",
                                           polling=50)
            assert found == {'attention','talk','together'}, page.evaluate('window.__effectFrames')
            page.wait_for_timeout(2700)
            launches = page.evaluate('window.__effectFrames.filter(e=>e.added===6)')
            assert len(launches) == 3 and len({e['event']['sequence'] for e in launches}) == 3, launches
            assert page.evaluate('window.__births.length') == 18
            assert page.evaluate('window.__births.every(p=>p.top>=innerHeight)')
            csv_births = page.evaluate('window.__births')
            csv_clicks = page.evaluate('window.__panelClicks')
            csv_frames = page.evaluate('window.__particleFrames')
            assert page.locator('.emoji-particle').count() == 0
            checks.append('CSV: три подтверждения, по шесть видимых частиц, без MP3; сворачивание во время вылета')
            # Геометрия после реальных вращений, разные размеры и настоящий browser zoom.
            assert page.request.post(preview.URL + '/api/replay/control', data={'action':'pause'}).ok
            for width,height in [(1366,768),(1920,1080)]:
                page.set_viewport_size({'width':width,'height':height})
                for factor in [1,1.25,1.5]:
                    assert zoom(worker,factor) == factor
                    page.wait_for_timeout(350)
                    stage = page.locator('.stage').bounding_box()
                    page.mouse.move(stage['x']+stage['width']*.45,stage['y']+stage['height']*.5)
                    page.mouse.down()
                    page.mouse.move(stage['x']+stage['width']*.6,stage['y']+stage['height']*.6,steps=8)
                    # Клавиатурное сворачивание, пока OrbitControls держит pointer.
                    page.locator('#handPanelToggle').focus()
                    direction = geometry(page)['hand']['direction']
                    page.keyboard.press('Enter')
                    page.wait_for_timeout(380)
                    closed = geometry(page)
                    page.mouse.up()
                    assert page.locator('#handPanelToggle').get_attribute('aria-expanded') == 'false'
                    assert max(abs(a-b) for a,b in zip(direction,closed['hand']['direction'])) < 1e-6
                    page.screenshot(path=str(OUT / f'hand-{width}-z{factor}-closed.png'))
                    opened = toggle(page, False)
                    page.screenshot(path=str(OUT / f'hand-{width}-z{factor}-open.png'))
                    rows.append({'physical_viewport':[width,height],'zoom':factor,'open':opened,'closed':closed})
                    print('Layout:', width, height, factor, flush=True)
            checks.append('1366×768 / 1920×1080; zoom 100/125/150%; вращение + клавиатура; геометрия')
            count = page.evaluate('window.__births.length')
            for tab in ['gestures','signals','settings','hand']:
                page.locator(f'.tab[href="#{tab}"]').click()
                wait_navigation(page, tab)
                if tab != 'hand':
                    assert not page.locator('#handPanelToggle').is_visible()
            sockets[-1].close(code=1001, reason='QA reconnect')
            page.wait_for_timeout(1600)
            assert page.evaluate('window.__births.length') == count
            toggle(page, True)
            page.reload()
            page.wait_for_function("window.__qaHands?.[0]?.model?.kind==='gltf'")
            assert page.locator('#handPanel').evaluate('e=>e.inert')
            assert page.locator('.emoji-particle').count() == 0
            page.evaluate(TRACE)
            toggle(page, False)
            checks.append('Навигация, удержание, WS reconnect, reload: без повторов; локальное состояние сохранено')
            # reduced motion подавляет и переход панели, и новый подтверждённый эффект.
            page.emulate_media(reduced_motion='reduce')
            toggle(page, True)
            assert page.locator('#tab-hand').evaluate('e=>getComputedStyle(e).transitionDuration') == '0s'
            toggle(page, False)
            prior = (preview.state(page)['gesture_system']['triggered'] or {}).get('sequence',0)
            # Отдельный короткий CSV гарантирует выход из прежней позы и новый
            # эпизод. Исходная запись и её эталоны не меняются; подтверждает ядро.
            state = preview.state(page)
            template = state['gesture_system']['templates'][0]
            # Здесь проверяем подавление анимации, а не качество временных
            # интервалов 20 Гц: короткий контроль идёт со штатной частотой 50 Гц.
            # Исходная демонстрационная запись и пороги ядра не меняются.
            control_rate = 50
            samples = [[.4] * 6] * 125 + [template['reference']] * 200
            # После конца исходного CSV живые channels могут быть пусты.
            # Берём неизменённую шкалу из контекста сохранённого эталона.
            calibration = [c['calibration'] for c in template['context']['channels']]
            assert len(calibration) == 6 and len(template['reference']) == 6
            raw = lambda pose: [c['open'] + (c['fist']-c['open'])*v for c,v in zip(calibration,pose)]
            motion_csv = 'Time (s);S1;S2;S3;S4;S5;S6\n' + '\n'.join(
                f'{i/control_rate:.2f};'+';'.join(str(v) for v in raw(pose)) for i,pose in enumerate(samples))
            assert page.request.post(preview.URL + '/api/connect',data={
                'kind':'replay','text':motion_csv,'name':'reduced-motion-control.csv','loop':False}).ok
            control_states = []
            def confirmed(state):
                g = state['gesture_system']
                row = {k:g.get(k) for k in ('reason','candidate','latched','needs_exit','nearest_distance','triggered')}
                row.update(source=state['source'],channels=[{'bend':c['bend'],'stale':c['stale'],'cal':c['cal']} for c in state['channels']])
                control_states.append(row)
                return (g['triggered'] or {}).get('sequence',0) > prior
            try:
                wait_state(page, confirmed, timeout_ms=20000)
            finally:
                (OUT / 'reduced-states.json').write_text(json.dumps(control_states,ensure_ascii=False,indent=2),encoding='utf-8')
            page.wait_for_function('''prior=>window.__effectFrames.some(e=>e.sequence>prior && e.reduced)''',
                                   arg=prior, polling=50)
            assert page.locator('.emoji-particle').count() == 0
            checks.append('reduced motion: новый triggered без анимации, переход панели отключён')
            assert not errors, errors
            result = {'profile':str(args.profile) if args.profile else 'temporary CI fixture (nominal 50 Hz)',
                      'checks':checks,'matrix':rows,'events':events,'births':csv_births,
                      'panel_clicks':csv_clicks,'particle_frames':csv_frames,
                      'reduced_frames':page.evaluate('window.__effectFrames'),'errors':errors}
            (OUT / 'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({'checks':len(checks),'matrix':len(rows),'effects':sorted(found),'errors':errors}))
        except Exception:
            traceback.print_exc()
            (OUT / 'failure.txt').write_text(traceback.format_exc(),encoding='utf-8')
            if browser:
                page.screenshot(path=str(OUT / 'failure.png'))
                (OUT / 'failure.json').write_text(json.dumps(page.evaluate('window.__effectFrames || []'),ensure_ascii=False,indent=2),encoding='utf-8')
                (OUT / 'failure-frames.json').write_text(json.dumps(page.evaluate('''() => ({
                    clicks:window.__panelClicks,births:window.__births,frames:window.__particleFrames})'''),ensure_ascii=False,indent=2),encoding='utf-8')
                (OUT / 'failure-state.json').write_text(json.dumps(preview.state(page),ensure_ascii=False,indent=2),encoding='utf-8')
            raise
        finally:
            try:
                if browser:
                    video_path = page.video.path() if page.video else None
                    browser.close()
                    if video_path:
                        shutil.copy2(video_path, OUT / 'animation.webm')
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == '__main__':
    main()

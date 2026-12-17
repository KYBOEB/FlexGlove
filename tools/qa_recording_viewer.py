"""Реальный Chromium: импорт, локальные суставы, пауза, конец, UI двух размеров.

--xlsx позволяет дополнительно проверить личный файл без включения его в Git.
Все серверы используют временную БД; звуковое устройство не открывается.
"""
import argparse
import base64
import json
from pathlib import Path
import sys
import tempfile
import time
import zipfile
from xml.etree import ElementTree as ET

from openpyxl import Workbook
from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE

sys.path.insert(0, str(preview.ROOT / "host"))
from flexglove.recording_import import read_table, select_samples
from flexglove.storage import Storage

OUT = preview.ROOT / "docs/analysis/img/review-regressions/recording-viewer"


def state(page):
    return page.request.get(preview.URL + "/api/state").json()


def instrument(route):
    response = route.fetch()
    source = response.text().replace('return new Hand3D(container, options);', '''
      const h = new Hand3D(container, options);
      const render = h.renderer.render.bind(h.renderer);
      h.renderer.render = (...args) => {
        const result = render(...args);
        if (h.model?.kind === 'gltf') h.__qaGltfRendered = true;
        return result;
      };
      (window.__qaHands ||= []).push(h); return h;''')
    route.fulfill(response=response, body=source)


def hand(page):
    return page.evaluate("""() => {
      const h=window.__qaHands.find(h=>h.container.id==='recordHand3d');
      return {angles:h.angleCurrent,kind:h.model.kind,
        matrices:Object.fromEntries(Object.entries(h.model.chains || {}).map(([f,c])=>[f,c.bones.map(b=>b.matrix.toArray())]))};
    }""")


def pause(page):
    page.locator('#filePlayback [data-playback="toggle"]').click()
    page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Пауза')")
    src = state(page)['source']
    r = src.get('recording_view')
    if src.get('reference_view') and r:
        key = (['metacarpalAcross','proximal','distal'] if r['finger']=='thumb'
               else ['proximal','intermediate','distal'])[r['joint']-1]
        page.wait_for_function("""([f,key,angle]) => {
          const h=window.__qaHands.find(h=>h.container.id==='recordHand3d');
          return h && Math.abs(h.angleCurrent[f][key]-angle)<1e-10;
        }""",arg=[r['finger'],key,r['model_angle']])


def select_file(page, path, finger="index:2"):
    page.locator('#replayFile').set_input_files(str(path))
    page.wait_for_selector('#recordDialog[open]')
    page.wait_for_function("!document.querySelector('#recordOpen').disabled")
    page.locator('#recordJoint').select_option(finger)


def verify_original(path):
    data = base64.b64encode(path.read_bytes()).decode()
    table = read_table(path.name, data)
    samples = select_samples(table, 0, 1, 3, "s", 2)
    # Независимо читаем сохранённые числа XML, а не только повторяем импорт openpyxl.
    ns = {'s':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(path) as z:
        rows = ET.fromstring(z.read('xl/worksheets/sheet1.xml')).findall('s:sheetData/s:row', ns)[1:]
        xml_samples = []
        for row in rows:
            cells = {c.attrib['r'].rstrip('0123456789'):c.find('s:v',ns) for c in row.findall('s:c',ns)}
            xml_samples.append(tuple(float(cells[c].text) for c in ('A','B','D')))
    assert samples == xml_samples
    assert len(samples) == 927 and samples[0][0] == 0 and samples[-1][0] == 46.3
    raw = read_table(path.name, data, "ESP32 исходные")
    assert len(select_samples(raw, 0, 1, None, 's', 2)) > len(samples)
    return {"samples":len(samples),"first":samples[0],"last":samples[-1],"all_xml_numbers_equal":True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser')
    parser.add_argument('--xlsx', type=Path)
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    checks, errors = [], []
    result = {}
    with tempfile.TemporaryDirectory(prefix='flexglove-recording-') as tmp, sync_playwright() as pw:
        db = Path(tmp)/'qa.db'
        st = Storage(db); st.put('pose_version','joints-v1'); st.close()
        server = preview.start_server(db)
        browser = None
        try:
            options = {"args":["--use-angle=swiftshader","--enable-unsafe-swiftshader"]}
            if args.browser: options['executable_path'] = args.browser
            browser = pw.chromium.launch(**options)
            page = browser.new_page(viewport={"width":1366,"height":768})
            # Как и в остальных 3D-QA: разгружаем SwiftShader, не меняя часы
            # источника, интервалы записи, DOM-ввод и проверяемые углы.
            page.add_init_script(THROTTLE)
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.route('**/hand3d.js?*',instrument)
            page.goto(preview.URL+'/#signals')
            fixture = Path(tmp)/'reference.xlsx'
            book = Workbook(); ws = book.active; ws.title='Совмещенные данные'
            ws.append(['Время','АЦП','Внутренний угол','Сгиб'])
            # 20 Гц, как исходный файл. Уровни для проверки модели держатся
            # по 2 с: обычный клик должен попадать в позу без гонки с её сменой
            # через полсекунды на загруженном Windows-renderer. Точные остатки
            # коротких интервалов отдельно проверяются тестом ReplaySource.
            for i in range(165):
                adc, a = [(405,0),(400,60),(500,-10),(600,200),(574,30)][min(i // 40,4)]
                ws.append([i / 20,adc,180-a,a])
            book.create_sheet('Другой лист').append(['t','adc'])
            book.create_sheet('Пустой лист')
            book.save(fixture)
            for width,height in [(1366,768),(640,480)]:
                page.set_viewport_size({'width':width,'height':height})
                select_file(page,fixture)
                assert page.locator('#recordSheet').input_value() == 'Совмещенные данные'
                assert page.locator('#recordAngle').input_value() == '3'
                assert page.locator('#recordUnit').input_value() == 's'
                active = state(page)['source']['name']
                page.locator('#recordSheet').select_option('Пустой лист')
                page.wait_for_function("document.querySelector('#recordError').textContent.includes('Пустая')")
                assert page.locator('#recordOpen').is_disabled()
                assert state(page)['source']['name'] == active
                page.locator('#recordSheet').select_option('Совмещенные данные')
                page.wait_for_function("!document.querySelector('#recordOpen').disabled")
                # Ошибка в явных единицах не отключает уже работающий источник.
                page.locator('#recordUnit').select_option('')
                page.locator('#recordOpen').click()
                page.wait_for_function("document.querySelector('#recordError').textContent.includes('единицы')")
                page.locator('#recordUnit').select_option('s')
                page.screenshot(path=str(OUT/f'import-{width}.png'))
                with page.expect_response(lambda r: r.url.endswith('/api/recording/open') and r.request.method == 'POST') as opened:
                    page.locator('#recordOpen').click()
                assert opened.value.ok
                # Подготовка модели не должна съедать короткую запись. Сначала
                # останавливаем источник, затем ждём реальный glTF-кадр (включая
                # компиляцию шейдера), и только после этого начинаем приёмку.
                assert page.request.post(preview.URL+'/api/replay/control',data={'action':'pause'}).ok
                page.wait_for_function("window.__qaHands?.some(h=>h.container.id==='recordHand3d' && h.__qaGltfRendered)")
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('эталонный угол 60°')")
                pause(page)
                before, pose = state(page), hand(page)
                assert page.locator('#gestureWords').inner_text() == 'Угол Kinovea из записи'
                controls_y = page.locator('#filePlayback [data-playback="toggle"]').evaluate('el=>el.getBoundingClientRect().top+scrollY')
                assert before['channels'] == [] and before['source']['recording_view']['angle'] == 60, before['source']
                assert pose['angles']['index'] == {'proximal':0,'intermediate':60,'distal':0}
                assert page.locator('#recordHand2d').evaluate("el=>getComputedStyle(el).display") == 'none'
                page.locator('#filePlayback').scroll_into_view_if_needed()
                page.screenshot(path=str(OUT/f'paused-{width}.png'))
                page.wait_for_timeout(700)
                assert state(page)['source'] == before['source'] and hand(page) == pose
                started = time.monotonic()
                with page.expect_response(lambda r: r.url.endswith('/api/replay/control') and r.request.method == 'POST') as resumed:
                    page.locator('#filePlayback [data-playback="toggle"]').click()
                assert resumed.value.json()['recording_view']['time'] == before['source']['recording_view']['time']
                page.wait_for_timeout(250)
                advancing = state(page)['source']['recording_view']['time'] - before['source']['recording_view']['time']
                assert 0 < advancing <= time.monotonic() - started + .1
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('эталонный угол -10°')")
                assert time.monotonic()-started > .15
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Конец записи')")
                final = state(page)['source']
                assert final['recording_view']['angle'] == 30 and final['recording_view']['time'] == 8.2
                assert final['playback']['index'] == 164 and final['playback']['count'] == 165
                page.wait_for_function("window.__qaHands.find(h=>h.container.id==='recordHand3d').angleCurrent.index.intermediate===30")
                ended = hand(page); page.wait_for_timeout(200); assert hand(page) == ended
                assert ended['matrices']['index'] != pose['matrices']['index']
                assert all(ended['matrices'][f] == pose['matrices'][f] for f in pose['matrices'] if f != 'index')
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('эталонный угол 0°')")
                pause(page)
                assert not state(page)['source']['playback']['ended']
                # Границы модели проверяем отдельно от скорости клика в
                # меняющейся записи: постоянный вход -10/200 остаётся тем же
                # при любой задержке WebDriver. Источник и пауза настоящие.
                for angle, adc, displayed in [(-10,500,0),(200,600,100)]:
                    boundary = Path(tmp)/f'boundary-{angle}.xlsx'
                    boundary_book=Workbook(); sheet=boundary_book.active; sheet.title='Совмещенные данные'
                    sheet.append(['Время','АЦП','Внутренний угол','Сгиб'])
                    sheet.append([0,adc,180-angle,angle]); sheet.append([10,adc,180-angle,angle])
                    boundary_book.save(boundary)
                    select_file(page,boundary)
                    with page.expect_response(lambda r:r.url.endswith('/api/recording/open')) as opened:
                        page.locator('#recordOpen').click()
                    assert opened.value.ok
                    page.wait_for_function("""angle => {
                      const text=document.querySelector('#filePlayback .record-values').textContent;
                      return text.startsWith('Воспроизведение') && text.includes(`эталонный угол ${angle}°`);
                    }""",arg=angle)
                    pause(page)
                    source=state(page)['source']; r=source['recording_view']; current=hand(page)
                    assert source['name']==boundary.name
                    assert (r['time'],r['adc'],r['angle'],r['model_angle'],r['clamped']) == (0,adc,angle,displayed,True)
                    assert 'Ограничение модели' in page.locator('#filePlayback .record-values').inner_text()
                    assert current['angles']['index'] == {'proximal':0,'intermediate':displayed,'distal':0}
                    assert current['matrices']['index'] != pose['matrices']['index']
                    assert all(current['matrices'][f] == pose['matrices'][f] for f in pose['matrices'] if f != 'index')
                    assert page.locator('#filePlayback [data-playback="toggle"]').evaluate('el=>el.getBoundingClientRect().top+scrollY') == controls_y
                    if angle==200: page.screenshot(path=str(OUT/f'clamped-{width}.png'))
                assert page.evaluate('document.documentElement.scrollWidth === document.documentElement.clientWidth')
                assert state(page)['gesture_system']['triggered'] is None
                assert not page.locator('.emoji-particle').count()
                checks.append(f'{width}x{height}: import/errors/pause/resume/clamps/end/restart/rendered_matrices/overflow')
            old_csv = Path(tmp)/'old.csv'
            old_csv.write_text('Time (s);S1 (ADC);S2 (ADC)\n0;123;456\n10;124;457',encoding='utf-8')
            page.locator('#replayFile').set_input_files(str(old_csv))
            page.wait_for_selector('#recordDialog[open]')
            page.wait_for_function("!document.querySelector('#recordOpen').disabled")
            assert page.locator('#recordMode').input_value() == 'legacy'
            assert page.locator('#recordAngle').is_disabled() and page.locator('#recordJoint').is_disabled()
            page.locator('#recordOpen').click()
            page.wait_for_function("async () => (await (await fetch('/api/state')).json()).n_channels===2")
            pause(page)
            adc = state(page)
            assert [c['raw'] for c in adc['channels']] == [123,456]
            page.wait_for_timeout(200)
            assert state(page)['channels'] == adc['channels'] and state(page)['stats']['total'] == adc['stats']['total']
            paired_csv = Path(tmp)/'paired.csv'
            paired_csv.write_text('t;adc;angle;helper\n0;321;45;999\n10;322;46;1000',encoding='utf-8')
            page.locator('#replayFile').set_input_files(str(paired_csv))
            page.wait_for_selector('#recordDialog[open]')
            page.wait_for_function("!document.querySelector('#recordOpen').disabled")
            assert page.locator('#recordMode').input_value() == 'adc'
            page.locator('#recordMode').select_option('reference')
            page.locator('#recordAngle').select_option('2')
            page.locator('#recordUnit').select_option('s')
            page.locator('#recordJoint').select_option('middle:3')
            page.locator('#recordOpen').click()
            page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 321')")
            pause(page)
            assert state(page)['n_channels'] == 0
            assert hand(page)['angles']['middle'] == {'proximal':0,'intermediate':0,'distal':45}
            checks.append('legacy CSV: two ADC channels and held values; mapped CSV: angle/helper excluded, explicit middle DIP')
            if args.xlsx:
                result['original'] = verify_original(args.xlsx)
                page.set_viewport_size({'width':1366,'height':768})
                select_file(page,args.xlsx)
                with page.expect_response(lambda r: r.url.endswith('/api/recording/open') and r.request.method == 'POST') as opened:
                    page.locator('#recordOpen').click()
                assert opened.value.ok
                assert page.request.post(preview.URL+'/api/replay/control',data={'action':'pause'}).ok
                initial = state(page)['source']['recording_view']
                # Числа первого XML-отсчёта уже проверены выше. Для движения
                # фиксируем реально доставленный ранний кадр, не требуя поймать
                # самый первый 50-мс кадр браузерным запросом.
                page.wait_for_function("angle => window.__qaHands.find(h=>h.container.id==='recordHand3d')?.angleCurrent.index.intermediate===angle",
                                       arg=min(100,max(0,initial['angle'])))
                first = hand(page)
                assert page.request.post(preview.URL+'/api/replay/control',data={'action':'resume'}).ok
                # Ждём именно показанный в браузере момент, а не асинхронный
                # опрос другого кадра сервера перед кликом по текущему UI.
                page.wait_for_function("""() => {
                  const text=document.querySelector('#filePlayback .record-values').textContent;
                  const time=text.match(/время ([0-9.]+) с/);
                  return text.startsWith('Воспроизведение') && time && Number(time[1])>=4;
                }""")
                pause(page)
                r = state(page)['source']['recording_view']
                assert r['time'] >= 4
                assert abs(hand(page)['angles']['index']['intermediate'] - min(100,max(0,r['angle']))) < 1e-10
                assert first['matrices']['index'] != hand(page)['matrices']['index']
                page.locator('#filePlayback').scroll_into_view_if_needed()
                page.screenshot(path=str(OUT/'original-recording.png'))
                page.locator('#filePlayback [data-playback="toggle"]').click()
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Конец записи')",timeout=60000)
                assert state(page)['source']['recording_view']['time'] == 46.3
                checks.append('original: all 927 exact XML triples; actual playback 0..46.3; rendered glTF movement without calibration')
            page.request.post(preview.URL+'/api/disconnect')
            st = Storage(db)
            assert st.get('calibration',{}) == {} and st.gestures() == []
            st.close()
            assert not errors, errors
            result.update(checks=checks,page_errors=errors)
            (OUT/('result-original.json' if args.xlsx else 'result.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps(result,ensure_ascii=True))
        except Exception:
            if browser:
                diagnostic = {'state': state(page), 'hands': page.evaluate("window.__qaHands?.map(h=>({id:h.container.id,angles:h.angleCurrent}))"), 'errors': errors}
                (OUT/'failure.json').write_text(json.dumps(diagnostic,ensure_ascii=False,indent=2),encoding='utf-8')
            raise
        finally:
            if browser: browser.close()
            server.terminate(); server.wait(timeout=10)


if __name__ == '__main__':
    main()

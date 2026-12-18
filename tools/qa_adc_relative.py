"""Chromium: относительное движение по АЦП, настоящая glTF-модель и пауза.

--csv проверяет личную запись дополнительно к синтетическим контрольным данным.
Все изменения настроек и эталонов ограничены временной БД.
"""
import argparse
import csv
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview
import qa_recording_viewer as reference
from qa_laptop_layout import THROTTLE, extension, zoom

sys.path.insert(0, str(preview.ROOT/'host'))
from flexglove.storage import Storage

OUT = preview.ROOT/'docs/analysis/img/review-regressions/adc-relative'


def instrument_chart(route):
    response = route.fetch()
    route.fulfill(response=response, body=response.text().replace(
        'window.LaneChart = LaneChart;', 'window.LaneChart = class extends LaneChart {constructor(...a){super(...a);window.__qaChart=this;}};'))


def state(page):
    return page.request.get(preview.URL+'/api/state').json()


def protected(db):
    with closing(sqlite3.connect(db)) as connection:
        return {table: connection.execute(f'SELECT * FROM {table} ORDER BY 1').fetchall()
                for table in ('settings', 'bindings', 'static_gestures')}


def select(page, path, joint='index:2', unit='s', columns=('0','1')):
    page.locator('#replayFile').set_input_files(str(path))
    page.wait_for_function("document.querySelector('#recordDialog').open && !document.querySelector('#recordOpen').disabled")
    page.locator('#recordMode').select_option('relative')
    page.locator('#recordTime').select_option(columns[0])
    page.locator('#recordAdc').select_option(columns[1])
    page.locator('#recordJoint').select_option(joint)
    page.locator('#recordUnit').select_option(unit)
    page.wait_for_function("!document.querySelector('#recordOpen').disabled || document.querySelector('#recordExtent').textContent.includes('Сигнал постоянный')")


def open_selected(page):
    with page.expect_response(lambda r:r.url.endswith('/api/recording/open')) as response:
        page.locator('#recordOpen').click()
    assert response.value.ok, response.value.text()
    assert page.request.post(preview.URL+'/api/replay/control',data={'action':'pause'}).ok
    page.wait_for_function("window.__qaHands?.some(h=>h.container.id==='recordHand3d' && h.__qaGltfRendered)")
    page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Пауза')")
    return aligned(page)


def aligned(page):
    source = state(page)['source']
    r = source['recording_view']
    keys = ['metacarpalAcross','proximal','distal'] if r['finger']=='thumb' else ['proximal','intermediate','distal']
    page.wait_for_function("""([f,key,angle,t,adc])=> {
      const hands=window.__qaHands.filter(h=>['recordHand3d','hand3d'].includes(h.container.id));
      const point=window.__qaChart?.buf.at(-1);
      return hands.length===2 && hands.every(h=>Math.abs(h.angleCurrent[f][key]-angle)<1e-10)
        && point?.t===t && point.raw[0]===adc;
    }""",arg=[r['finger'],keys[r['joint']-1],r['model_angle'],r['time'],r['adc']])
    pose = reference.hand(page)
    assert pose['kind'] == 'gltf' and pose['matrices']
    assert source['playback']['time'] == r['time']
    assert state(page)['channels'] == []
    rest = {'proximal':1.600992,'intermediate':25.81248,'distal':17.2943616} if r['finger'] in ('ring','pinky') else {}
    for key, angle in pose['angles'][r['finger']].items():
        assert abs(angle - (r['model_angle'] if key==keys[r['joint']-1] else rest.get(key,0))) < 1e-10
    chart = page.evaluate('window.__qaChart.buf')
    assert chart[-1]['bend'] == [r['bend']]
    text = page.locator('#filePlayback .record-values').inner_text()
    assert f'исходный АЦП {r["adc"]:g}' in text
    assert 'эталонный угол' not in text
    return {'source':source, 'pose':pose, 'chart':chart}


def pause(page):
    page.locator('#filePlayback [data-playback="toggle"]').click()
    page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Пауза')")
    return aligned(page)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--csv',type=Path)
    args = parser.parse_args()
    OUT.mkdir(parents=True,exist_ok=True)
    checks, errors, result = [], [], {}
    with tempfile.TemporaryDirectory(prefix='flexglove-adc-') as tmp, sync_playwright() as pw:
        tmp = Path(tmp); db=tmp/'qa.db'
        storage=Storage(db)
        storage.put_many({'pose_version':'joints-v1','calibration':{
            'open':[100],'middle':[250],'fist':[400],'versions':['three-point-v1']},
            'joint_map':[{'finger':'index','joint':1},None,None,None,None,None], 'finger_map':['index']})
        storage.set_binding('1','light')
        storage.save_gesture({'id':'protected','name':'Сохранённый эталон','reference':[.5],
            'context':{'profile':'glove','hand':'right','pose_version':'joints-v1',
                'normalization':'fixed-piecewise-v1','pipeline':[],
                'channels':[{'finger':'index','joint':1,'calibration':{'open':100,'middle':250,'fist':400,'version':'three-point-v1'}}]},
            'audio':None,'effect':'attention'})
        storage.close()
        server = preview.start_server(db)
        browser = None
        try:
            ext=tmp/'extension'; extension(ext)
            browser=pw.chromium.launch_persistent_context(str(tmp/'browser'),headless=True,channel='chromium',
                viewport={'width':1366,'height':768},args=[f'--disable-extensions-except={ext}',f'--load-extension={ext}',
                    '--use-angle=swiftshader','--enable-unsafe-swiftshader'])
            worker=browser.service_workers[0] if browser.service_workers else browser.wait_for_event('serviceworker')
            page=browser.new_page(); page.add_init_script(THROTTLE)
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.route('**/hand3d.js?*',reference.instrument)
            page.route('**/chart.js?*',instrument_chart)
            page.goto(preview.URL+'/#signals')
            saved=protected(db)
            fixture=tmp/'mapped.csv'
            # Порядок столбцов намеренно иной, время в мс, helper нечисловой.
            fixture.write_text('helper;ADC;time\n'+ '\n'.join(f'ignored;{v};{i*100}' for i,v in enumerate(
                [50]*20+[125]*20+[200]*20+[250]*20)),encoding='utf-8')
            for side,joint in [('right','index:2'),('left','thumb:1'),('right','ring:2'),('left','pinky:3')]:
                page.locator('a.tab[data-tab="settings"]').click()
                page.locator('#handSide').select_option(side)
                page.wait_for_function('side=>document.querySelector("#handSide").value===side',arg=side)
                # Изменение руки — явное действие пользователя; диапазон не должен
                # записывать какие-либо другие настройки или эталоны.
                page.wait_for_timeout(150)
                saved=protected(db)
                page.locator('a.tab[data-tab="signals"]').click()
                select(page,fixture,joint,'ms',('2','1'))
                assert page.locator('#recordMin').input_value() == '50'
                assert page.locator('#recordMax').input_value() == '250'
                page.locator('#recordMin').fill('100');page.locator('#recordMax').fill('200')
                page.locator('#recordDirection').select_option('increasing' if side=='right' else 'decreasing')
                start=open_selected(page)
                assert start['source']['recording_view']['bend'] == (0 if side=='right' else 1)
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 125')")
                held=pause(page)
                assert held['source']['recording_view']['bend'] == (.25 if side=='right' else .75)
                assert held['pose']['matrices'][joint.split(':')[0]] != start['pose']['matrices'][joint.split(':')[0]]
                for f in held['pose']['matrices']:
                    if f != joint.split(':')[0]:
                        assert held['pose']['matrices'][f] == start['pose']['matrices'][f]
                page.wait_for_timeout(600)
                assert aligned(page) == held
                page.screenshot(path=str(OUT/f'{side}-{joint.split(":")[0]}-paused.png'))
                # Пауза с кнопки графика должна управлять тем же источником.
                page.locator('#chartPause').click()
                page.wait_for_function("!document.querySelector('#filePlayback .record-values').textContent.includes('Пауза')")
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 200')")
                late=pause(page)
                assert late['source']['recording_view']['bend'] == (1 if side=='right' else 0)
                assert late['source']['recording_view']['time'] - held['source']['recording_view']['time'] < 3
                # На паузе не меняются ни число точек, ни время, ни матрицы.
                page.wait_for_timeout(250); assert aligned(page) == late
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 50')")
                restarted=pause(page)
                assert restarted['source']['playback']['index'] < held['source']['playback']['index']
                assert restarted['pose']['matrices'] == start['pose']['matrices']
                if joint == 'pinky:3':
                    page.locator('#filePlayback [data-playback="toggle"]').click()
                    page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('Конец записи')")
                    ended=aligned(page)
                    assert ended['source']['playback']['index']==79
                    assert ended['source']['recording_view']['time']==7.9
                    page.wait_for_timeout(200);assert aligned(page)==ended
                    page.locator('#filePlayback [data-playback="restart"]').click()
                    page.wait_for_function("document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 50')")
                    assert pause(page)['pose']['matrices']==start['pose']['matrices']
                assert protected(db)==saved
                checks.append(f'{side}/{joint}: real glTF matrices, independent joint, exact sample/chart, pause/resume/restart, clamping/direction')
            # Прежний режим с сохранённой калибровкой по-прежнему двигает руку.
            select(page,fixture,'index:2','ms',('2','1'))
            page.locator('#recordMode').select_option('adc')
            page.locator('#recordOpen').click()
            page.wait_for_function("""() => document.querySelector('#filePlayback .record-values').textContent.includes('АЦП 125')
              && window.__qaHands.find(h=>h.container.id==='hand3d').angleCurrent.index.proximal>0.1""")
            assert page.request.post(preview.URL+'/api/replay/control',data={'action':'pause'}).ok
            assert state(page)['channels'][0]['cal']['valid']
            assert not state(page)['source']['relative_view']
            assert protected(db)==saved
            checks.append('saved calibration ADC mode still moves liveJoints; no view range is stored')
            # Постоянный и малый сигнал: понятное сообщение, старый источник жив.
            for maximum in (405,410):
                flat=tmp/'flat.csv';flat.write_text(f't;adc\n0;405\n10;{maximum}',encoding='utf-8')
                before=state(page)['source']
                select(page,flat)
                assert page.locator('#recordOpen').is_disabled()
                assert 'Сигнал постоянный' in page.locator('#recordExtent').inner_text()
                assert state(page)['source']==before
                page.locator('#recordCancel').click()
            checks.append('constant and <15 ADC signal rejected without replacing the active source')
            # Настоящий zoom браузера; поля, ошибка и кнопки доступны прокруткой.
            page.set_viewport_size({'width':1280,'height':720})
            for factor in (1,1.25,1.5):
                assert zoom(worker,factor)==factor
                select(page,fixture,'middle:3','ms',('2','1'))
                for selector in ('#recordMin','#recordMax','#recordDirection','#recordOpen','#recordCancel'):
                    page.locator(selector).scroll_into_view_if_needed();page.locator(selector).click(trial=True)
                assert page.evaluate('document.documentElement.scrollWidth===document.documentElement.clientWidth')
                assert page.evaluate("document.querySelector('#recordDialog').scrollWidth<=document.querySelector('#recordDialog').clientWidth")
                page.screenshot(path=str(OUT/f'import-zoom-{factor}.png'))
                page.locator('#recordCancel').click()
            assert zoom(worker,1)==1
            checks.append('1280x720 real browser zoom 100/125/150%, scrollable dialog, no horizontal overflow')
            # В CI личного CSV нет. После проверки совместимости и отменённых
            # диалогов явно возвращаемся в изолированный просмотр перед
            # проверкой запретов. Открытый диалог сам по себе источник не меняет.
            select(page,fixture,'middle:3','ms',('2','1'))
            open_selected(page)
            if args.csv:
                digest=hashlib.sha256(args.csv.read_bytes()).hexdigest()
                with args.csv.open(encoding='utf-8-sig',newline='') as f:
                    rows=list(csv.reader(f,delimiter=';'))
                assert rows[0]==['Time (s)','S1']
                samples=[(float(r[0]),float(r[1])) for r in rows[1:]]
                lo,hi=min(v for _,v in samples),max(v for _,v in samples)
                select(page,args.csv)
                assert float(page.locator('#recordMin').input_value())==lo
                assert float(page.locator('#recordMax').input_value())==hi
                first=open_selected(page)
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("""() => {
                  const p=window.__qaChart?.buf.at(-1); return p && p.t>=3;
                }""")
                current=pause(page);r=current['source']['recording_view']
                assert (r['time'],r['adc'])==samples[current['source']['playback']['index']]
                assert r['bend']==max(0,min(1,(r['adc']-lo)/(hi-lo)))
                assert first['pose']['matrices']['index']!=current['pose']['matrices']['index']
                page.wait_for_timeout(500);assert aligned(page)==current
                page.locator('#filePlayback').scroll_into_view_if_needed()
                page.screenshot(path=str(OUT/'original-recording.png'))
                page.locator('#filePlayback [data-playback="toggle"]').click()
                page.wait_for_timeout(250)
                resumed=pause(page)
                assert 0 < resumed['source']['recording_view']['time']-r['time'] < 1
                page.locator('#filePlayback [data-playback="restart"]').click()
                page.wait_for_function("window.__qaChart.buf.at(-1)?.t<.5")
                restarted=pause(page)
                rr=restarted['source']['recording_view'];idx=restarted['source']['playback']['index']
                assert idx<current['source']['playback']['index']
                assert (rr['time'],rr['adc'])==samples[idx]
                assert hashlib.sha256(args.csv.read_bytes()).hexdigest()==digest
                result['original']={'count':len(samples),'range':[lo,hi],'sha256':digest,
                    'paused_sample':r,'index':current['source']['playback']['index']}
                checks.append('personal CSV: exact time/ADC/index, real model movement, pause/resume/restart, original SHA-256 unchanged')
            assert protected(db)==saved
            assert state(page)['gesture_system']['triggered'] is None
            assert not page.locator('.emoji-particle').count()
            page.locator('a.tab[data-tab="gestures"]').click()
            assert page.locator('#createGesture').is_disabled()
            assert page.locator('[data-gesture-action="test"]').is_disabled()
            # Проверка смены режима: подпись кнопки снова соответствует графику.
            assert page.request.post(preview.URL+'/api/connect',data={'kind':'mock'}).ok
            page.wait_for_function("document.querySelector('#chartPause').textContent==='Пауза графика'")
            checks.append('switch to demo restores chart-only pause label')
            assert not errors,errors
            result.update(checks=checks,page_errors=errors,protected_database_unchanged=True)
            (OUT/('result-original.json' if args.csv else 'result.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps(result,ensure_ascii=True))
        except Exception:
            if browser:
                page.screenshot(path=str(OUT/'failure.png'))
                (OUT/'failure.json').write_text(json.dumps({'state':state(page),'errors':errors},ensure_ascii=False,indent=2),encoding='utf-8')
            raise
        finally:
            if browser:browser.close()
            server.terminate();server.wait(timeout=10)


if __name__=='__main__':
    main()

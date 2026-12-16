"""Детерминированная приёмка выбора файла/листа: ответы и FileReader под воротами.

HTTP-запросы проходят настоящий сервер; задерживается только доставка выбранных
ответов. Порядок серверных чтений отдельно проверяет test_recording_selection.py.
"""
import argparse
import base64
import json
from pathlib import Path
import subprocess
import tempfile

from openpyxl import Workbook
from playwright.sync_api import sync_playwright
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE

OUT = preview.ROOT / "docs/analysis/img/review-regressions/recording-selection"
COMBINED = "Совмещенные данные"
RAW = "ESP32 исходные"
BASE_SHA = "8e5fb77a4f777c6be02fa1f98ff5917909dd52e6"

FILE_READ_GATES = """(() => {
  const nativeRead=FileReader.prototype.readAsDataURL;
  window.__holdReads=[]; window.__pendingReads=[];
  FileReader.prototype.readAsDataURL=function(file) {
    const handler=this.onload, reader=this;
    this.onload=event=>{
      if(window.__holdReads.includes(file.name))
        window.__pendingReads.push({name:file.name,deliver:()=>handler.call(reader,event),
          fail:()=>reader.onerror.call(reader,new Event('error'))});
      else handler.call(reader,event);
    };
    return nativeRead.call(this,file);
  };
  window.__releaseRead=(name,fail=false)=>{
    const i=window.__pendingReads.findIndex(p=>p.name===name);
    if(i<0)throw Error('Missing gated FileReader '+name);
    const pending=window.__pendingReads.splice(i,1)[0];
    if(fail)pending.fail();else pending.deliver();
  };
})();"""

HTTP_SETTLEMENT = """(() => {
  window.__inspectArrived=0;window.__inspectSettled=[];window.__openSettled=[];
  const nativeFetch=window.fetch;
  window.fetch=async(...args)=>{
    const response=await nativeFetch(...args);
    const inspect=String(args[0]).endsWith('/api/recording/inspect');
    if(inspect || String(args[0]).endsWith('/api/recording/open')) {
      const body=JSON.parse(args[1].body), json=response.json.bind(response);
      response.json=async()=>{
        const data=await json();
        // Следующая задача выполняется после цепочки await api/inspectFile,
        // включая catch для ошибки. Это барьер обработки конкретного ответа.
        setTimeout(()=>{
          if(inspect)window.__inspectSettled.push(JSON.stringify([
            body.name,body.sheet??null,body.revision??null]));
          else window.__openSettled.push(body.token);
        },0);
        return data;
      };
    }
    return response;
  };
})();"""


class SelectionMismatch(AssertionError):
    pass


def workbook(path, adc, angle):
    book = Workbook()
    ws = book.active; ws.title = COMBINED
    ws.append(["Время " + path.stem, "ADC " + path.stem, "Внутренний угол", "Сгиб " + path.stem])
    ws.append([0, adc, 180-angle, angle]); ws.append([10, adc+1, 120, 60])
    ws = book.create_sheet(RAW); ws.append(["t raw", "ADC raw"])
    ws.append([0, 111.5]); ws.append([10, 112.5])
    book.create_sheet("Пустой лист")
    book.save(path)


class InspectGates:
    def __init__(self, page, files):
        self.page, self.files = page, files
        self.hold = lambda body: False
        self.pending, self.responses, self.sent = [], [], []
        page.route('**/api/recording/inspect', self.route)

    def route(self, route):
        body = route.request.post_data_json
        # Имя каждого запроса обязано соответствовать именно его байтам.
        assert base64.b64decode(body['data_base64']) == self.files[body['name']].read_bytes()
        self.sent.append(body)
        response = route.fetch()
        item = {'route':route,'response':response,'body':body,'json':response.json()}
        self.responses.append(item)
        if self.hold(body): self.pending.append(item)
        else: route.fulfill(response=response)
        self.page.evaluate('window.__inspectArrived++')

    def release(self, item, error=False):
        if error:
            item['route'].fulfill(status=400,content_type='application/json',body=json.dumps({'detail':'Поздняя ошибка старого выбора'}))
        else:
            item['route'].fulfill(response=item['response'])
        self.pending.remove(item)
        key=json.dumps([item['body']['name'],item['body'].get('sheet'),item['body'].get('revision')],
                       ensure_ascii=False,separators=(',',':'))
        self.page.wait_for_function('key=>window.__inspectSettled.includes(key)',arg=key)


def form(page):
    return page.evaluate("""() => ({open:document.querySelector('#recordDialog').open,
      name:document.querySelector('#recordFileName').textContent,
      sheet:document.querySelector('#recordSheet').value,
      columns:[...document.querySelector('#recordAdc').options].map(o=>o.textContent),
      time:document.querySelector('#recordTime').value, adc:document.querySelector('#recordAdc').value,
      angle:document.querySelector('#recordAngle').value, unit:document.querySelector('#recordUnit').value,
      mode:document.querySelector('#recordMode').value,
      disabled:document.querySelector('#recordOpen').disabled,error:document.querySelector('#recordError').textContent})""")


def settle(page):
    # Барьер микрозадач после доставки ответа; не ждём подходящего результата,
    # который мог бы случайно появиться от более позднего кадра/повтора.
    page.evaluate("() => new Promise(resolve=>setTimeout(resolve,0))")


def ready(page):
    page.wait_for_function("document.querySelector('#recordDialog').open && !document.querySelector('#recordOpen').disabled")


def select(page, path):
    page.locator('#replayFile').set_input_files(str(path))
    page.wait_for_selector('#recordDialog[open]')


def check_combined(page, path):
    d = form(page)
    assert d['open'] and not d['disabled'] and d['error']=='', d
    assert d['name']==path.name and d['sheet']==COMBINED, d
    assert d['columns']==['A — Время '+path.stem,'B — ADC '+path.stem,'C — Внутренний угол','D — Сгиб '+path.stem], d
    assert (d['time'],d['adc'],d['angle'],d['unit'],d['mode'])==('0','1','3','s','reference'), d


def open_and_check(page, gates, path, adc, angle):
    check_combined(page,path)
    expected = next(i['json']['token'] for i in reversed(gates.responses)
                    if i['body']['name']==path.name and i['json'].get('sheet')==COMBINED)
    page.locator('#recordJoint').select_option('index:2')
    with page.expect_response(lambda r:r.url.endswith('/api/recording/open')) as response:
        page.locator('#recordOpen').click()
    assert response.value.ok,response.value.text()
    posted=response.value.request.post_data_json
    assert posted['token']==expected and (posted['time_column'],posted['adc_column'],posted['angle_column'])==(0,1,3)
    assert page.request.post(preview.URL+'/api/replay/control',data={'action':'pause'}).ok
    state=page.request.get(preview.URL+'/api/state').json()
    r=state['source']['recording_view']
    assert state['source']['name']==path.name and r['sheet']==COMBINED
    assert (r['time'],r['adc'],r['angle'])==(0,adc,angle),r
    assert r['model_angle']==min(100,max(0,angle)) and r['clamped']==(angle<0 or angle>100)
    assert state['channels']==[] and state['source']['reference_view']
    assert state['gesture_system']['triggered'] is None and not state['audio']['queue']


def run(page, files, negative=False):
    # Инструментируем только отметку завершения HTTP: сами запросы и ответы
    # остаются настоящими. Ворота ниже выпускаются тестом в заданном порядке.
    gates=InspectGates(page,files)
    checks=[]
    a,b=files['a.xlsx'],files['b.xlsx']
    for newest_first in (True,False):
        select(page,a); ready(page)
        gates.hold=lambda body: body.get('sheet') in (RAW,COMBINED)
        base=len(gates.responses)
        page.locator('#recordSheet').select_option(RAW)
        page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+1)
        page.locator('#recordSheet').select_option(COMBINED)
        page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+2)
        old,new=gates.pending[-2:]
        if newest_first:
            gates.release(new); ready(page); expected=form(page)
            gates.release(old)
            if form(page)!=expected: raise SelectionMismatch(str(form(page)))
        else:
            gates.release(old); settle(page)
            assert form(page)['disabled'] and form(page)['sheet']==COMBINED
            gates.release(new); ready(page)
        gates.hold=lambda body:False
        open_and_check(page,gates,a,901.123456789,6.588999999999999)
        checks.append('sheet_responses_new_first' if newest_first else 'sheet_responses_old_first')
        if negative: return checks

    # Поздняя ошибка не портит успешный новый выбор.
    select(page,a);ready(page);base=len(gates.responses)
    gates.hold=lambda body:body.get('sheet')==RAW
    page.locator('#recordSheet').select_option(RAW)
    page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+1)
    old=gates.pending[-1]
    page.locator('#recordSheet').select_option(COMBINED);ready(page);expected=form(page)
    gates.release(old,error=True);settle(page);assert form(page)==expected
    gates.hold=lambda body:False
    open_and_check(page,gates,a,901.123456789,6.588999999999999)
    checks.append('stale_error_ignored')

    for release_while_closed in (True,False):
        gates.hold=lambda body:body['name']==a.name
        base=len(gates.responses);select(page,a)
        page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+1)
        old=gates.pending[-1]
        if release_while_closed: page.locator('#recordCancel').click()
        else: page.keyboard.press('Escape')
        assert not form(page)['open']
        if release_while_closed:
            gates.release(old);settle(page);assert not form(page)['open']
        select(page,b);ready(page);expected=form(page)
        if not release_while_closed:
            gates.release(old);settle(page);assert form(page)==expected
        gates.hold=lambda body:False
        open_and_check(page,gates,b,777.987654321,200)
        checks.append('cancel_response_while_closed' if release_while_closed else 'cancel_response_after_reopen')

    # Ответ файла A после выбора B; обе пары имя/байты проверяет каждый route.
    gates.hold=lambda body:body['name']==a.name
    base=len(gates.responses);select(page,a)
    page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+1)
    old=gates.pending[-1]
    select(page,b);ready(page);expected=form(page)
    gates.release(old);settle(page);assert form(page)==expected
    gates.hold=lambda body:False
    open_and_check(page,gates,b,777.987654321,200);checks.append('file_response_reordering')

    for newest_first in (True,False):
        page.evaluate("names=>window.__holdReads=names",[a.name,b.name])
        count=len(gates.sent)
        select(page,a)
        page.wait_for_function("window.__pendingReads.length===1")
        select(page,b)
        page.wait_for_function("window.__pendingReads.length===2")
        if newest_first:
            page.evaluate("name=>window.__releaseRead(name)",b.name);ready(page);expected=form(page)
            page.evaluate("name=>window.__releaseRead(name)",a.name);settle(page);assert form(page)==expected
        else:
            page.evaluate("name=>window.__releaseRead(name)",a.name);settle(page)
            assert form(page)['disabled'] and form(page)['name']==b.name
            page.evaluate("name=>window.__releaseRead(name)",b.name);ready(page)
        assert [r['name'] for r in gates.sent[count:]]==[b.name]
        page.evaluate("window.__holdReads=[]")
        open_and_check(page,gates,b,777.987654321,200)
        checks.append('FileReader_new_first' if newest_first else 'FileReader_old_first')

    # Ошибка чтения нового файла не возвращает предыдущие байты и token.
    page.evaluate("names=>window.__holdReads=names",[a.name,b.name])
    count=len(gates.sent)
    select(page,a);page.wait_for_function("window.__pendingReads.length===1")
    select(page,b);page.wait_for_function("window.__pendingReads.length===2")
    page.evaluate("name=>window.__releaseRead(name,true)",b.name)
    page.wait_for_function("document.querySelector('#recordError').textContent.includes('Не удалось прочитать файл')")
    expected=form(page);assert expected['name']==b.name and expected['disabled']
    page.evaluate("name=>window.__releaseRead(name)",a.name);settle(page)
    assert form(page)==expected and len(gates.sent)==count
    page.evaluate("window.__holdReads=[]")
    select(page,b);ready(page);open_and_check(page,gates,b,777.987654321,200)
    checks.append('latest_FileReader_error_blocks_previous_file')

    # Отмена до FileReader.onload, затем новый диалог: старый onload не
    # отправляет inspect и не меняет новый файл, даже при позднем завершении.
    page.evaluate("names=>window.__holdReads=names",[a.name])
    count=len(gates.sent)
    select(page,a);page.wait_for_function("window.__pendingReads.length===1")
    page.locator('#recordCancel').click();assert not form(page)['open']
    select(page,b);ready(page);expected=form(page)
    page.evaluate("name=>window.__releaseRead(name,true)",a.name);settle(page)
    assert form(page)==expected and [r['name'] for r in gates.sent[count:]]==[b.name]
    page.evaluate("window.__holdReads=[]")
    open_and_check(page,gates,b,777.987654321,200)
    checks.append('cancel_FileReader_and_ignore_stale_read_error_after_reopen')

    # Запоздавшее завершение «Открыть» также не закрывает новый диалог.
    select(page,a);ready(page);page.locator('#recordJoint').select_option('index:2')
    pending_open=[]
    page.evaluate('window.__openArrived=0')
    def hold_open(route):
        pending_open.append((route,route.fetch(),route.request.post_data_json['token']))
        page.evaluate('window.__openArrived++')
    page.route('**/api/recording/open',hold_open)
    with page.expect_request(lambda r:r.url.endswith('/api/recording/open')):
        page.locator('#recordOpen').click()
    page.wait_for_function('window.__openArrived===1')
    assert len(pending_open)==1
    page.locator('#recordCancel').click()
    select(page,b);ready(page);expected=form(page)
    route,response,token=pending_open[0];route.fulfill(response=response)
    page.wait_for_function('token=>window.__openSettled.includes(token)',arg=token)
    assert form(page)==expected
    page.unroute('**/api/recording/open',hold_open)
    open_and_check(page,gates,b,777.987654321,200)
    checks.append('stale_open_completion_does_not_close_new_dialog')

    # Последний выбор ошибочен: старый успешный ответ не разрешает открытие.
    select(page,a);ready(page);base=len(gates.responses)
    gates.hold=lambda body:body.get('sheet')==RAW
    page.locator('#recordSheet').select_option(RAW)
    page.wait_for_function("n=>window.__inspectArrived>=n",arg=base+1)
    old=gates.pending[-1]
    page.locator('#recordSheet').select_option('Пустой лист')
    page.wait_for_function("document.querySelector('#recordError').textContent.includes('Пустая')")
    expected=form(page);assert expected['disabled'] and expected['sheet']=='Пустой лист'
    gates.release(old);settle(page);assert form(page)==expected
    gates.hold=lambda body:False
    page.locator('#recordSheet').select_option(COMBINED);ready(page)
    open_and_check(page,gates,a,901.123456789,6.588999999999999)
    checks.append('latest_error_blocks_old_token_then_explicit_recovery')
    return checks


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--browser');parser.add_argument('--negative-control',action='store_true')
    args=parser.parse_args();OUT.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='flexglove-selection-') as tmp,sync_playwright() as pw:
        files={name:Path(tmp)/name for name in ['a.xlsx','b.xlsx']}
        workbook(files['a.xlsx'],901.123456789,6.588999999999999);workbook(files['b.xlsx'],777.987654321,200)
        server=preview.start_server(Path(tmp)/'qa.db')
        browser=None;errors=[]
        try:
            opts={'args':['--use-angle=swiftshader','--enable-unsafe-swiftshader']}
            if args.browser:opts['executable_path']=args.browser
            browser=pw.chromium.launch(**opts);page=browser.new_page(viewport={'width':1366,'height':768})
            page.add_init_script(THROTTLE);page.add_init_script(FILE_READ_GATES)
            page.add_init_script(HTTP_SETTLEMENT)
            page.on('pageerror',lambda e:errors.append(str(e)))
            if args.negative_control:
                old=subprocess.check_output(['git','show',BASE_SHA+':host/flexglove/web/app.js'],cwd=preview.ROOT).decode('utf-8')
                page.route('**/app.js?*',lambda route:route.fulfill(body=old,content_type='text/javascript'))
            page.goto(preview.URL+'/#signals')
            if args.negative_control:
                try:run(page,files,negative=True)
                except SelectionMismatch:print(json.dumps({'negative_control_base_8e5fb77':'rejected_stale_sheet_and_columns'}));return
                raise AssertionError('База не была отклонена проверкой гонки')
            checks=run(page,files)
            assert not errors,errors
            result={'checks':checks,'page_errors':errors,'input_bytes_matched_names':True}
            (OUT/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            page.screenshot(path=str(OUT/'selection-final.png'))
            print(json.dumps(result,ensure_ascii=True))
        except Exception:
            if browser:
                (OUT/'failure.json').write_text(json.dumps({'form':form(page),'page_errors':errors},ensure_ascii=False,indent=2),encoding='utf-8')
            raise
        finally:
            if browser:browser.close()
            server.terminate();server.wait(timeout=10)


if __name__=='__main__':main()

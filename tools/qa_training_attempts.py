"""Гонки REST/WS при обучении. Chromium, отдельная временная БД, без устройств."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time
import traceback

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import qa_gesture_preview as preview
from qa_laptop_layout import THROTTLE, snapshot

OUT = preview.ROOT / "docs/analysis/img/review-regressions"
FAILURE_CONTROL = 'QA: primary failure cleanup control'


def close_dialog(page, timeout=10000):
    deadline=time.monotonic()+timeout/1000
    # Миниатюра загружается после результата REST/WS и меняет высоту диалога.
    # Не измеряем кнопку до фактической готовности сохранённого изображения.
    page.wait_for_function("""() => {
      if(!window.__qaDialog?.()?.saved)return true;
      const image=document.querySelector('#gestureSaved');
      return !image.hidden && image.complete && image.naturalWidth===320;
    }""",polling=50,timeout=timeout)
    point=page.evaluate("""() => {
      const buttons=document.querySelectorAll('#gestureClose');
      if(buttons.length!==1)throw Error('Expected one gesture close button');
      const button=buttons[0],r=button.getBoundingClientRect(),style=getComputedStyle(button);
      const x=r.x+r.width/2,y=r.y+r.height/2;
      const reachable=r.width>0 && r.height>0 && !button.disabled && style.visibility==='visible'
        && x>=0 && y>=0 && x<innerWidth && y<innerHeight
        && document.elementFromPoint(x,y)?.closest('button')===button;
      if(reachable) {
        window.__qaCloseProbe=null;
        button.addEventListener('click',event=>{
          window.__qaCloseProbe={isTrusted:event.isTrusted,button:event.currentTarget.id};
        },{once:true,capture:true});
      }
      window.__qaClosePoint={x,y,reachable};
      return window.__qaClosePoint;
    }""")
    assert point['reachable'], point
    page.mouse.click(point['x'],point['y'])
    remaining=(deadline-time.monotonic())*1000
    if remaining<=0:raise PlaywrightTimeout('Close dialog exceeded its original deadline')
    page.wait_for_function("document.querySelector('#gestureDialog').hidden",polling=50,timeout=remaining)
    assert page.evaluate("window.__qaCloseProbe?.isTrusted && window.__qaCloseProbe.button==='gestureClose'")
    return point


def instrument_dialog(route):
    response = route.fetch()
    source = response.text().replace("  // ---------------- мастер калибровки", """
      window.__qaDialog=()=>gestureDialog && ({id:gestureDialog.id,started:gestureDialog.started,
        saved:gestureDialog.saved,attemptId:gestureDialog.attemptId,closing:gestureDialog.closing});
      // ---------------- мастер калибровки""")
    thumbnail='thumbnails.set(key, renderer ? await renderer.snapshot(t) : null);'
    assert source.count(thumbnail)==1, 'Thumbnail delivery control no longer matches the implementation'
    source=source.replace(thumbnail,"""if(window.__qaHoldThumbnail) {
          window.__qaThumbnailPending=true;
          await new Promise(resolve=>{window.__qaReleaseThumbnail=resolve;});
          window.__qaThumbnailPending=false;
        }
        """+thumbnail)
    route.fulfill(response=response, body=source)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser")
    parser.add_argument("--failure-control", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    errors, checks, requests, snapshots, timing = [], [], [], [], []
    gate = {"mode": "normal", "pending": None, "hold_ws": False, "socket": None}
    with tempfile.TemporaryDirectory(prefix="flexglove-attempts-") as temp, sync_playwright() as pw:
        db = Path(temp) / "test.db"
        server = preview.start_server(db)
        browser = None
        try:
            options = {"args": ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]}
            if args.browser:
                options["executable_path"] = args.browser
            browser = pw.chromium.launch(**options)
            page = browser.new_page(viewport={"width": 1366, "height": 768})
            page.set_default_timeout(10000)
            page.add_init_script(THROTTLE)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/app.js?*", instrument_dialog)

            def ws(route):
                gate["socket"] = route
                peer = route.connect_to_server()

                def message(raw):
                    state = json.loads(raw)
                    gs = state["gesture_system"]
                    if gs["training"] or gs["training_result"]:
                        snapshots.append(state)
                    if not gate["hold_ws"]:
                        route.send(raw)

                peer.on_message(message)

            def train(route):
                requests.append(route.request.post_data_json)
                mode = gate["mode"]
                if mode == "before":
                    gate["pending"] = (route, None)
                elif mode == "after":
                    cancel_on_start = gate.pop("cancel_on_start", False)
                    point = None
                    if cancel_on_start:
                        # Статус «Начало записи…» уже мог сдвинуть кнопку после train-click.
                        point = page.evaluate("""() => {
                          const button=document.querySelector('#gestureClose');
                          if(!button || button.disabled)throw Error('Cancel button unavailable');
                          const box=button.getBoundingClientRect(),x=box.x+box.width/2,y=box.y+box.height/2;
                          if(!box.width || !box.height || document.elementFromPoint(x,y)?.closest('button')!==button)
                            throw Error('Cancel button is not reachable at its current center');
                          window.__qaCancelClick=null;
                          button.addEventListener('click',event=>{
                            window.__qaCancelClick={target:event.target.id,isTrusted:event.isTrusted,
                              timeStamp:event.timeStamp,dialog:window.__qaDialog()};
                          },{capture:true,once:true});
                          return {x,y};
                        }""")
                        # Перенос курсора и press выполняются до старта секундного окна.
                        # Настоящий click возникнет только на release ПОСЛЕ принятия POST.
                        page.mouse.move(**point)
                        page.mouse.down()
                    accepted_at = time.monotonic()
                    response = route.fetch()
                    gate["pending"] = (route, response)
                    if point:
                        row = {"case":"cancel_after_accept", "attempt_id":requests[-1]["attempt_id"],
                               "accepted_elapsed_s":time.monotonic()-accepted_at, "click":point}
                        timing.append(row)
                        # Даже чтение response.json() — дополнительный IPC: только после release.
                        page.mouse.up()
                        row["release_elapsed_s"] = time.monotonic() - accepted_at
                        row["up_duration_s"] = row["release_elapsed_s"] - row["accepted_elapsed_s"]
                        body = response.json()
                        assert body["training"]["attempt_id"] == requests[-1]["attempt_id"]
                        assert row["release_elapsed_s"] < body["thresholds"]["train_s"], row
                elif mode == "error":
                    route.fulfill(status=409, json={"detail": "QA: ошибка старта",
                                                   "attempt_id": requests[-1]["attempt_id"]})
                else:
                    route.continue_()

            page.route_web_socket("**/ws", ws)
            page.route("**/api/gestures/train", train)
            page.goto(preview.URL + "/#gestures")
            page.wait_for_function("window.__qaDialog && document.querySelector('#calStatus').textContent.includes('известные')")
            page.wait_for_function("!document.querySelector('#sideImu').textContent.includes('держите')")
            if args.failure_control:
                raise RuntimeError(FAILURE_CONTROL)

            def open_dialog(pose):
                preview.mock(page, pose)
                page.locator("#createGesture").click()
                page.locator("#gestureName").fill("Одинаковое имя")

            def click_train():
                gate["pending"] = None
                page.locator("#gestureTrain").click()
                page.wait_for_function("window.__qaDialog()?.started")
                page.wait_for_timeout(100)
                assert gate["pending"] is not None
                return requests[-1]["attempt_id"]

            def release():
                route, response = gate["pending"]
                gate["mode"] = "normal"
                if response is None:
                    route.continue_()
                else:
                    route.fulfill(response=response)

            def saved(attempt, pose, expected_id=None):
                page.wait_for_function("window.__qaDialog()?.saved")
                dialog = page.evaluate("window.__qaDialog()")
                gs = preview.state(page)["gesture_system"]
                result = gs["training_result"]
                assert result["attempt_id"] == attempt and result["status"] == "saved", (dialog, result)
                assert dialog["attemptId"] == attempt and dialog["id"] == result["id"]
                if expected_id:
                    assert dialog["id"] == expected_id
                template = next(t for t in gs["templates"] if t["id"] == dialog["id"])
                assert template["name"] == "Одинаковое имя"
                assert len(template["reference"]) == len(pose)
                assert max(abs(a-b) for a,b in zip(template["reference"], pose)) < .02, template
                assert template["samples"] >= 20 and template["duration_s"] >= .88
                return template

            poses = [[.1, .2, .3, .4, .5], [.8, .7, .6, .5, .4], [.2, .4, .6, .8, 1]]
            page.evaluate('window.__qaHoldThumbnail=true')
            open_dialog(poses[0])
            a = preview.train_until_saved(page, poses[0])
            page.wait_for_timeout(100)
            a_attempt = requests[-1]["attempt_id"]
            old_training = next(s for s in snapshots if s["gesture_system"]["training"] and
                                s["gesture_system"]["training"]["attempt_id"] == a_attempt)
            old_result = next(s for s in reversed(snapshots) if s["gesture_system"]["training_result"] and
                              s["gesture_system"]["training_result"]["attempt_id"] == a_attempt)
            assert page.evaluate('window.__qaThumbnailPending===true')
            stale_point=page.evaluate("""() => {
              const r=document.querySelector('#gestureClose').getBoundingClientRect();
              document.addEventListener('click',e=>{
                window.__qaStaleCloseEvent={isTrusted:e.isTrusted,button:e.target.closest('button')?.id};
              },{once:true,capture:true});
              return {x:r.x+r.width/2,y:r.y+r.height/2};
            }""")
            page.evaluate('window.__qaHoldThumbnail=false;window.__qaReleaseThumbnail()')
            page.wait_for_function("""() => {
              const image=document.querySelector('#gestureSaved');
              return !image.hidden && image.complete && image.naturalWidth===320;
            }""",polling=50)
            ready_point=page.evaluate("""() => {
              const r=document.querySelector('#gestureClose').getBoundingClientRect();
              return {x:r.x+r.width/2,y:r.y+r.height/2};
            }""")
            assert ready_point['y']-stale_point['y']>80,(stale_point,ready_point)
            page.mouse.click(**stale_point)
            assert page.evaluate("window.__qaStaleCloseEvent?.isTrusted && window.__qaStaleCloseEvent.button!=='gestureClose'")
            assert page.evaluate("!document.querySelector('#gestureDialog').hidden")
            timing.append({'case':'stale_close_coordinates_after_thumbnail','before':stale_point,'after':ready_point})
            checks.append('stale_close_coordinates_miss_after_actual_thumbnail_delivery')
            close_dialog(page)

            page.evaluate('window.__qaHoldThumbnail=true')
            open_dialog(poses[1])
            gate.update(mode="before", hold_ws=True)
            b_attempt = click_train()
            for stale in (old_training, old_result):
                gate["socket"].send(json.dumps(stale))
                page.wait_for_timeout(100)
            dialog = page.evaluate("window.__qaDialog()")
            assert dialog["started"] and not dialog["saved"] and not dialog.get("id"), dialog
            assert dialog["attemptId"] != a_attempt
            gate["hold_ws"] = False
            release()
            b = saved(b_attempt, poses[1])
            assert b["id"] != a["id"]
            checks.append("delayed_post_and_old_ws_training_and_result_same_name")
            assert page.evaluate('window.__qaThumbnailPending===true')
            close_started=time.monotonic()
            page.evaluate('setTimeout(()=>{window.__qaHoldThumbnail=false;window.__qaReleaseThumbnail();},300)')
            point=close_dialog(page)
            elapsed=time.monotonic()-close_started
            assert elapsed>=.2
            timing.append({'case':'close_waits_for_actual_thumbnail','elapsed_s':elapsed,'click':point})
            checks.append('close_waits_for_actual_saved_thumbnail_before_trusted_click')

            open_dialog(poses[2])
            gate.update(mode="after", hold_ws=True)
            c_attempt = click_train()
            # Сервер завершает запись, пока HTTP-ответ и все WS-снимки удерживаются.
            page.wait_for_timeout(1300)
            assert preview.state(page)["gesture_system"]["training_result"]["attempt_id"] == c_attempt
            release()
            c = saved(c_attempt, poses[2])
            for stale in (old_result, old_training):
                gate["socket"].send(json.dumps(stale))
            page.wait_for_timeout(100)
            assert page.evaluate("window.__qaDialog().id") == c["id"]
            gate["hold_ws"] = False
            assert len({t["id"] for t in (a, b, c)}) == 3
            checks.append("rest_result_before_delayed_ws_three_distinct_references")
            page.screenshot(path=str(OUT / "three-attempts.png"), full_page=True)
            close_dialog(page)

            # Тот же id эталона и то же имя: старая попытка всё равно чужая.
            preview.mock(page, [.5] * 5)
            page.locator(f'[data-id="{a["id"]}"] [data-gesture-action="retrain"]').click()
            gate.update(mode="before", hold_ws=True)
            retrain = click_train()
            gate["socket"].send(json.dumps(old_result))
            page.wait_for_timeout(100)
            assert not page.evaluate("window.__qaDialog().saved")
            gate["hold_ws"] = False
            release()
            a = saved(retrain, [.5] * 5, a["id"])
            close_dialog(page)
            checks.append("same_template_retraining_has_new_attempt")

            open_dialog([.3] * 5)
            gate["mode"] = "before"
            cancelled = click_train()
            with page.expect_response(lambda r: r.url.endswith('/api/gestures/cancel')):
                close_dialog(page)
            page.locator("#gestureDialog").wait_for(state="hidden")
            # Новый диалог уже открыт, когда возвращается ошибка прежнего POST.
            page.locator("#createGesture").click()
            with page.expect_response(lambda r: r.url.endswith('/api/gestures/train')) as late:
                release()
            assert late.value.status == 409 and late.value.json()["attempt_id"] == cancelled
            assert not page.evaluate("window.__qaDialog().started || window.__qaDialog().saved")
            assert page.locator("#gestureDialogStatus").inner_text() == ""
            close_dialog(page)
            gs = preview.state(page)["gesture_system"]
            assert gs["training"] is None and len(gs["templates"]) == 3
            checks.append("cancel_precedes_delayed_post_and_prevents_late_start")

            open_dialog([.3] * 5)
            gate["mode"] = "after"
            gate["cancel_on_start"] = True
            with page.expect_response(lambda r: r.url.endswith('/api/gestures/cancel')) as cancel_response:
                page.locator("#gestureTrain").click()
            cancelled = requests[-1]["attempt_id"]
            assert cancel_response.value.request.post_data_json["attempt_id"] == cancelled
            click = page.evaluate("window.__qaCancelClick")
            timing[-1]["event"] = click
            assert click["isTrusted"] and click["target"] == "gestureClose", click
            assert click["dialog"]["started"] and click["dialog"]["attemptId"] == cancelled, click
            page.locator("#gestureDialog").wait_for(state="hidden")
            page.wait_for_timeout(1200)
            gs = preview.state(page)["gesture_system"]
            assert gs["training"] is None and len(gs["templates"]) == 3
            assert gs["training_result"]["attempt_id"] == cancelled
            assert gs["training_result"]["status"] == "error"
            assert gs["training_result"]["message"] == "Обучение отменено"
            release()
            page.locator("#gestureDialog").wait_for(state="hidden")
            checks.append("cancel_during_delayed_response_prevents_save")

            open_dialog([.3] * 5)
            gate["mode"] = "error"
            page.locator("#gestureTrain").click()
            page.wait_for_function("document.querySelector('#gestureDialogStatus').textContent==='QA: ошибка старта'")
            assert page.locator("#gestureTrain").is_enabled()
            assert not page.evaluate("window.__qaDialog().saved")
            close_dialog(page)
            checks.append("start_error_does_not_save_or_lock_dialog")

            # Контроль: реальный клик не обходит перекрытие или сломанный
            # обработчик. Настоящие отмена/сохранение выше проверяются отдельно.
            open_dialog([.3]*5)
            page.evaluate("""() => {
              const r=document.querySelector('#gestureClose').getBoundingClientRect();
              const blocker=document.createElement('div');blocker.id='qaCloseBlocker';
              Object.assign(blocker.style,{position:'fixed',left:r.x+'px',top:r.y+'px',
                width:r.width+'px',height:r.height+'px',zIndex:99999,background:'white'});
              document.body.append(blocker);
            }""")
            try:
                try: close_dialog(page,timeout=700)
                except AssertionError: pass
                else: raise AssertionError('Close control accepted an obstructed button')
                assert page.evaluate("!document.querySelector('#gestureDialog').hidden")
            finally:
                page.evaluate("document.querySelector('#qaCloseBlocker').remove()")
            checks.append('obstructed_close_button_still_fails')
            page.evaluate("""() => document.querySelector('#gestureClose').addEventListener('click',event=>{
              window.__qaBlockedCloseTrusted=event.isTrusted;
              event.stopImmediatePropagation();
            },{once:true,capture:true})""")
            try: close_dialog(page,timeout=700)
            except PlaywrightTimeout: pass
            else: raise AssertionError('Close control accepted a broken close handler')
            assert page.evaluate('window.__qaBlockedCloseTrusted===true')
            assert page.evaluate("!document.querySelector('#gestureDialog').hidden")
            checks.append('broken_close_handler_still_fails_after_trusted_click')
            close_dialog(page)

            before_restart = preview.state(page)["gesture_system"]["templates"]
            server.terminate()
            server.wait(timeout=10)
            server = preview.start_server(db)
            page.goto(preview.URL + "/#gestures")
            after_restart = preview.state(page)["gesture_system"]["templates"]
            assert [(t["id"], t["reference"]) for t in after_restart] == [(t["id"], t["reference"]) for t in before_restart]
            assert not errors, errors
            checks.append("saved_ids_and_references_survive_restart")
        finally:
            primary_error = sys.exc_info()[1]
            report = {"checks":checks,"page_errors":errors,"requests":requests,"timing":timing,
                      "exception":traceback.format_exc() if primary_error else None,
                      "diagnostic_errors":[],"gate":{"mode":gate['mode'],"hold_ws":gate['hold_ws'],
                          "pending":gate['pending'] is not None}}
            report_path = OUT / ('attempts-cleanup-control.json' if args.failure_control else 'attempts.json')
            try:
                # Сначала исходная ошибка: скриншот или браузерная диагностика
                # не должны скрывать причину отказа и пропускать закрытие БД.
                report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                if 'page' in locals():
                    for key, read in [('server_state',lambda:preview.state(page)['gesture_system']),
                                      ('dialog',lambda:page.evaluate('window.__qaDialog?.()')),
                                      ('close_input',lambda:page.evaluate('({point:window.__qaClosePoint,probe:window.__qaCloseProbe,thumbnailPending:window.__qaThumbnailPending})'))]:
                        try:
                            report[key] = read()
                        except Exception as exc:
                            if not primary_error: raise
                            report['diagnostic_errors'].append(f'{key}: {type(exc).__name__}: {exc}')
                    if primary_error:
                        try:
                            if args.failure_control:
                                raise RuntimeError('QA: screenshot failure control')
                            snapshot(page,OUT/'failure.png')
                        except Exception as exc:
                            report['diagnostic_errors'].append(f'screenshot: {type(exc).__name__}: {exc}')
                report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            finally:
                try:
                    if browser: browser.close()
                finally:
                    if server.poll() is None: server.terminate()
                    server.wait(timeout=10)
    print(json.dumps(checks, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        if '--failure-control' not in sys.argv or str(exc) != FAILURE_CONTROL: raise
        report=json.loads((OUT/'attempts-cleanup-control.json').read_text(encoding='utf-8'))
        assert FAILURE_CONTROL in report['exception']
        assert any('QA: screenshot failure control' in error for error in report['diagnostic_errors'])
        # Выход из TemporaryDirectory уже удалил БД: сервер не держит её открытой.
        print('Primary failure preserved; screenshot failure retained; server/database cleanup passed',flush=True)

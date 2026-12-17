"""Ожидание фактического состояния сервера, без async-предиката wait_for_function.

Playwright может принять Promise за истинное значение до завершения fetch.
Предикат здесь получает уже прочитанный JSON и обязан вернуть именно bool.
"""
import json
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeout
import qa_gesture_preview as preview


class StateWaitTimeout(AssertionError):
    pass


def wait_state(page, predicate, *, timeout_ms=30_000):
    deadline = time.monotonic() + timeout_ms / 1000
    state = {}
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StateWaitTimeout('Истёк срок ожидания состояния')
        try:
            response = page.request.get(preview.URL + '/api/state', timeout=remaining * 1000)
        except PlaywrightTimeout as exc:
            raise StateWaitTimeout('Сервер не ответил в срок ожидания состояния') from exc
        assert response.ok, response.text()
        state = response.json()
        if time.monotonic() >= deadline:
            raise StateWaitTimeout('Ответ состояния поступил после срока ожидания')
        matched = predicate(state)
        if type(matched) is not bool:
            raise TypeError("Предикат состояния должен вернуть bool, а не Promise/awaitable")
        if matched:
            return state
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StateWaitTimeout("Ожидаемое состояние не получено: " + json.dumps({
                'source': state.get('source'), 'channels': state.get('channels'),
                'wizard': state.get('wizard')}, ensure_ascii=False))
        page.wait_for_timeout(min(50, remaining * 1000))

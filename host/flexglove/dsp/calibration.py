"""Калибровка канала: ручная «ладонь / кулак» и автоматическая от уровня покоя (перенесено из processing.py).

Параметры — по записи с ESP32 (docs/analysis/2026-10-25-sensor-stream.md): шум в покое СКО ≈ 3 единицы АЦП.
Все уровни — в единицах выхода конвейера фильтров (у всех фильтров коэффициент передачи на постоянном сигнале
равен 1, поэтому калибровка не зависит от выбранного пресета).
"""
from __future__ import annotations

import statistics
import math
from dataclasses import dataclass

MIN_CAL_SPAN = 15.0         # ручная калибровка с меньшим размахом считается неудачной (≈ 5 СКО шума)
MIN_AUTO_SPAN = 30.0        # автокалибровка включается, когда отклонение от покоя ≥ 30 единиц (≈ 10 СКО)
AUTO_REST_SAMPLES = 25      # первые ~0,5 с после подключения считаем «ладонь раскрыта»
TWO_POINT = "two-point-v1"
THREE_POINT = "three-point-v1"


@dataclass
class Calibration:
    open: float | None = None   # значение при разогнутом пальце
    fist: float | None = None   # значение при согнутом пальце
    middle: float | None = None
    version: str = TWO_POINT

    @property
    def valid(self) -> bool:
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in (self.open, self.fist)):
            return False
        if self.version == TWO_POINT:
            return abs(self.fist - self.open) >= MIN_CAL_SPAN
        if self.version != THREE_POINT or not isinstance(self.middle, (int, float)) or not math.isfinite(self.middle):
            return False
        a, b = self.middle - self.open, self.fist - self.middle
        return a * b > 0 and min(abs(a), abs(b)) >= MIN_CAL_SPAN

    def context(self) -> dict:
        # Старые эталоны сравниваются с прежней формой контекста, без миграции.
        result = {"open": self.open, "fist": self.fist}
        if self.version != TWO_POINT:
            result.update(version=self.version, middle=self.middle)
        return result


class AutoCalibrator:
    """Автокалибровка: медиана первых AUTO_REST_SAMPLES отсчётов — уровень покоя; дальше запоминается
    максимальное отклонение от него. Работает при любой полярности сенсора (сгиб увеличивает или уменьшает АЦП)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.rest_samples: list[float] = []
        self.rest: float | None = None
        self.max_dev = 0.0

    def update(self, value: float) -> None:
        if self.rest is None:
            self.rest_samples.append(value)
            if len(self.rest_samples) >= AUTO_REST_SAMPLES:
                self.rest = statistics.median(self.rest_samples)
            return
        self.max_dev = max(self.max_dev, abs(value - self.rest))

    @property
    def active(self) -> bool:
        return self.rest is not None and self.max_dev >= MIN_AUTO_SPAN


class CalibrationCapture:
    """Сбор отфильтрованных значений за несколько секунд для калибровки «ладонь» / «кулак»."""

    def __init__(self, target: str, n_channels: int, started: float, duration: float = 1.5):
        self.target = target
        self.started = started
        self.duration = duration
        self.samples: list[list[float]] = [[] for _ in range(n_channels)]
        self.times: list[list[float]] = [[] for _ in range(n_channels)]

    def add(self, channel: int, value: float, now: float | None = None) -> None:
        if channel < len(self.samples):
            if now is not None:
                times = self.times[channel]
                if not self.started < now <= self.started + self.duration or times and now <= times[-1]:
                    return
                times.append(now)
            self.samples[channel].append(value)

    def done(self, now: float) -> bool:
        return now - self.started >= self.duration

    def result(self) -> list[float | None]:
        return [statistics.median(s) if len(s) >= 10 and (not times or
                (times[-1] - times[0] >= self.duration * .85 and
                 max(b - a for a, b in zip([self.started] + times, times + [self.started + self.duration])) <= .15))
                else None for s, times in zip(self.samples, self.times)]

"""Три независимо измеренных медианы сырых АЦП: прямо → промежуточно → полный сгиб.

Каждая поза — 3 с свежего потока. Подготовкой управляет клиент. Шум — 1,4826 MAD,
максимум по трём позам. Оба участка должны быть монотонны, не короче MIN_CAL_SPAN
и не меньше MIN_SNR шумов. Пограничные, но различимые участки получают weak.
Точки не подставляются и не передвигаются. Сохранение — только Engine.wizard_save.
Это относительная шкала 0/50/100%, не измерение физических углов.
"""
from __future__ import annotations

import statistics
import math

from .dsp.calibration import MIN_CAL_SPAN, THREE_POINT

CAPTURE_S = 3.0          # длительность замера каждой позы
WEAK_SPAN = 60.0         # ед. АЦП: меньше — «слабый сигнал» (у прототипа размах сотни единиц)
WEAK_SNR = 10.0          # размах меньше 10 шумов — тоже «слабый сигнал»
MIN_SAMPLES = 10         # меньше отсчётов за замер — канал «нет данных»
MIN_SNR = 5.0           # каждый участок должен быть различим на фоне шума

GRADE_TEXT = {
    "good": "хорошо",
    "weak": "слабый сигнал",
    "flat": "не меняется — проверьте сенсор",
    "no_data": "нет данных — проверьте связь",
    "non_monotonic": "промежуточный уровень вне диапазона — повторите три позы",
    "short_segment": "малый диапазон участка — повторите три позы",
    "noisy": "шум перекрывает участок — повторите три позы",
}


def robust_std(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    med = statistics.median(xs)
    return 1.4826 * statistics.median(abs(x - med) for x in xs)


def grade(span: float | None, noise: float) -> str:
    if span is None:
        return "no_data"
    if abs(span) < MIN_CAL_SPAN:
        return "flat"
    if abs(span) < max(WEAK_SPAN, WEAK_SNR * noise):
        return "weak"
    return "good"


class _Capture:
    def __init__(self, target: str, n: int, started: float, duration: float):
        self.target, self.started, self.duration = target, started, duration
        self.raw: list[list[float]] = [[] for _ in range(n)]
        self.filtered: list[list[float]] = [[] for _ in range(n)]
        self.times: list[list[float]] = [[] for _ in range(n)]
        self.broken = [False] * n

    def add(self, i: int, raw: float | None, filtered: float | None, now: float) -> None:
        if not self.started < now <= self.started + self.duration + 1e-9:
            return
        if i < len(self.raw):
            if not all(x is not None and math.isfinite(x) for x in (raw, filtered)):
                self.broken[i] = True
                return
            times = self.times[i]
            if times and now <= times[-1]:
                return
            if now - (times[-1] if times else self.started) > .15:
                self.broken[i] = True
            times.append(now)
            if raw is not None:
                self.raw[i].append(raw)
            if filtered is not None:
                self.filtered[i].append(filtered)

    def progress(self, now: float) -> float:
        return min(1.0, max(0.0, (now - self.started) / self.duration))

    def result(self) -> list[dict]:
        out = []
        for i, (raw, flt, times) in enumerate(zip(self.raw, self.filtered, self.times)):
            ok = (len(flt) >= MIN_SAMPLES and not self.broken[i] and times
                  and times[-1] - times[0] >= self.duration * .85
                  and self.started + self.duration - times[-1] <= .15)
            out.append({"level": statistics.median(raw) if ok else None, "noise": robust_std(raw), "n": len(raw)})
        return out


class CalibrationWizard:
    """idle → open_done → middle_done → review; замеры и сохранение разделены."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.step = "idle"                  # idle | open_done | middle_done | review
        self.capture: _Capture | None = None
        self.results: dict[str, list[dict]] = {}

    # ---------- замер ----------
    def start(self, target: str, n_channels: int, now: float, duration: float = CAPTURE_S) -> None:
        if target not in ("open", "middle", "fist"):
            raise ValueError("Поза должна быть open, middle или fist")
        if self.capture is not None:
            raise RuntimeError("Дождитесь окончания текущего замера или отмените его")
        if target != "open" and self.step != {"middle": "open_done", "fist": "middle_done"}[target]:
            raise RuntimeError("Измерьте по порядку: прямое положение → промежуточное → полный сгиб")
        if n_channels < 1:
            raise RuntimeError("Калибровка возможна только при потоке значений АЦП")
        if target == "open":
            self.results = {}
            self.step = "idle"
        self.capture = _Capture(target, n_channels, now, duration)

    @property
    def capturing(self) -> str | None:
        return self.capture.target if self.capture else None

    def add(self, i: int, raw: float | None, filtered: float | None, now: float) -> None:
        if self.capture is not None:
            self.capture.add(i, raw, filtered, now)

    def update(self, now: float) -> bool:
        """Закончить замер, если вышло время. True — состояние изменилось."""
        cap = self.capture
        if cap is None or now - cap.started < cap.duration:
            return False
        self.capture = None
        self.results[cap.target] = cap.result()
        self.step = "review" if cap.target == "fist" else cap.target + "_done"
        return True

    # ---------- итог ----------
    def summary(self) -> list[dict]:
        if self.step != "review":
            return []
        rows = []
        for o, m, f in zip(self.results["open"], self.results["middle"], self.results["fist"]):
            span = f["level"] - o["level"] if o["level"] is not None and f["level"] is not None else None
            noise = max(o["noise"], m["noise"], f["noise"])
            a = m["level"] - o["level"] if m["level"] is not None and o["level"] is not None else None
            b = f["level"] - m["level"] if f["level"] is not None and m["level"] is not None else None
            if span is None or a is None or b is None:
                g = "no_data"
            elif abs(span) < MIN_CAL_SPAN:
                g = "flat"
            elif a * b <= 0:
                g = "non_monotonic"
            elif min(abs(a), abs(b)) < MIN_CAL_SPAN:
                g = "short_segment"
            elif min(abs(a), abs(b)) < MIN_SNR * noise:
                g = "noisy"
            else:
                g = "weak" if "weak" in (grade(a, noise), grade(b, noise)) else "good"
            rows.append({
                "version": THREE_POINT,
                "open": o["level"], "middle": m["level"], "fist": f["level"],
                "span": span, "segments": [a, b], "noise": noise,
                "poses": {"open": dict(o), "middle": dict(m), "fist": dict(f)},
                "grade": g, "grade_text": GRADE_TEXT[g],
            })
        return rows

    def levels(self) -> tuple[list[float | None], list[float | None], list[float | None]]:
        rows = self.summary()
        if not rows:
            raise RuntimeError("Калибровка ещё не завершена: нужны три замера")
        return tuple([r[key] for r in rows] for key in ("open", "middle", "fist"))

    def snapshot(self, now: float) -> dict:
        return {
            "version": THREE_POINT,
            "step": self.step,
            "capturing": self.capturing,
            "progress": round(self.capture.progress(now), 2) if self.capture else None,
            "duration": self.capture.duration if self.capture else CAPTURE_S,
            "summary": self.summary(),
        }

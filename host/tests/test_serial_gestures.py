"""Последовательные байты → настоящий parser/Engine → обучение/событие → аудиозаглушка."""
import pytest
import serial

from flexglove.engine import Engine
from flexglove.sources import SerialSource
from flexglove.storage import Storage
from serial_helpers import Clock, InlineLoop, ScheduledSerial


class AudioStub:
    def __init__(self):
        self.jobs = []
        self.pending = []

    def stop(self):
        self.pending.clear()

    def resolve(self, name):
        return name

    def enqueue(self, gesture_id, audio):
        self.jobs.append((gesture_id, audio))
        self.pending.append((gesture_id, audio))
        return {"status": "queued", "message": "тест без устройства"}


class Rig:
    def __init__(self, tmp_path, *, serial_format="sensors", n_channels=2):
        self.clock = Clock()
        self.storage = Storage(tmp_path / "serial-test.db")
        opens = [200 + 100 * i for i in range(n_channels)]
        self.storage.put("calibration", {"open": opens, "fist": [v + 1000 for v in opens]})
        self.serial_format = serial_format
        self.device_ms = 543210
        self.audio = AudioStub()
        self.engine = Engine(self.storage, tmp_path, clock=self.clock, audio=self.audio)
        self.engine.on_source_status(kind="serial", connected=True)
        self.source = SerialSource(self.on_raw, self.engine.on_source_status, "test", serial_format=serial_format)
        self.source._loop = InlineLoop()

    def on_raw(self, data):
        self.engine.on_raw(data, serial_format=self.serial_format)
        self.engine.tick(self.clock())
        self.remaining -= 1
        if self.remaining == 0:
            self.source._stop.set()

    def pose(self, values, seconds):
        start = self.clock()
        line = (";".join(map(str, values)) + "\n").encode()
        arrivals = [(round(start + i * .02, 8), line) for i in range(1, round(seconds / .02) + 1)]
        self.deliver(arrivals)

    def esp32_pose(self, values, count, *, start=None, delays=None):
        start = self.clock() if start is None else start
        arrivals = []
        for i in range(1, count + 1):
            self.device_ms += 50
            line = ";".join(map(str, [self.device_ms, *values])) + "\r\n"
            arrival = round(start + i * .05 + (delays or {}).get(i, 0), 8)
            arrivals.append((arrival, line.encode()))
        self.deliver(arrivals)

    def deliver(self, arrivals):
        self.remaining = sum(data.count(b"\n") for _, data in arrivals)
        self.source._stop.clear()
        self.source._ser = ScheduledSerial(self.clock, arrivals, self.source._stop.set)
        self.source._reader()
        assert self.clock() == pytest.approx(arrivals[-1][0], abs=1e-8, rel=0)

    def train(self):
        self.pose([1000, 400], .8)
        self.engine.train_gesture("Тестовая поза")
        self.pose([1000, 400], 1.04)
        assert self.engine.gestures.training_result["status"] == "saved"
        gesture_id = self.engine.gestures.training_result["id"]
        self.engine.edit_gesture(gesture_id, audio="stub.mp3", assign_audio=True)
        assert self.engine.gestures.templates[0]["context"]["profile"] == "glove"
        return gesture_id


@pytest.mark.parametrize("gap,tick_during_gap", [(.16, False), (.6, True)])
def test_serial_training_hold_gap_recovery_and_rearm(tmp_path, gap, tick_during_gap):
    rig = Rig(tmp_path)
    try:
        gesture_id = rig.train()
        rig.pose([1000, 400], 2)
        assert rig.audio.jobs == []  # обучение в удержанной позе не запускает фразу
        rig.pose([300, 400], 1)
        rig.pose([1000, 400], .5)
        assert rig.audio.jobs == []  # короткого удержания недостаточно
        rig.pose([1000, 400], 1.2)
        assert rig.audio.jobs == [(gesture_id, "stub.mp3")]
        rig.pose([1000, 400], 2)
        assert rig.engine.gestures.sequence == 1
        assert len(rig.audio.jobs) == 1

        # Настоящий разрыв во время незавершённого удержания сбрасывает прогресс.
        rig.pose([300, 400], 1)
        rig.pose([1000, 400], .5)
        rig.clock.now += gap
        if tick_during_gap:
            rig.engine.tick(rig.clock())
            assert not rig.audio.pending
        rig.pose([1000, 400], 2)
        assert rig.engine.gestures.gated
        assert rig.engine.gestures.sequence == 1
        assert len(rig.audio.jobs) == 1  # восстановление в позе не запускает аудио
        rig.pose([300, 400], 1)
        rig.pose([1000, 400], 1.7)
        assert rig.engine.gestures.sequence == 2
        assert len(rig.audio.jobs) == 2
    finally:
        rig.storage.close()


@pytest.mark.parametrize("n_channels", range(1, 7))
@pytest.mark.parametrize("phase", [.001, .024, .049])
def test_esp32_trains_at_20_hz_with_phase_jitter_and_batch(tmp_path, n_channels, phase):
    rig = Rig(tmp_path, serial_format="esp32-timestamp", n_channels=n_channels)
    pose = [1000 + 100 * i for i in range(n_channels)]
    try:
        rig.esp32_pose(pose, 16)
        start = rig.clock()
        rig.clock.now += phase
        rig.engine.train_gesture("Тестовая поза на 20 Гц")
        rig.engine.tick(rig.clock())  # отсчёт до запроса не считается
        rig.esp32_pose(pose, 19, start=start, delays={2: .024, 5: .017, 6: .052, 7: .002, 19: .055})
        assert len(rig.engine.gestures.training["samples"]) == 19
        if phase == .001:
            assert rig.clock() - rig.engine.gestures.training["started"] > 1.0
        rig.esp32_pose(pose, 1, start=start + 19 * .05, delays={1: .06})
        gesture, = rig.storage.gestures()
        assert gesture["samples"] == 20 and gesture["duration_s"] >= .88
        assert gesture["reference"] == pytest.approx([.8] * n_channels)
        assert [ch.raw for ch in rig.engine.channels] == pose
        assert [ch.cal.open for ch in rig.engine.channels] == [200 + 100 * i for i in range(n_channels)]
        assert len(gesture["context"]["channels"]) == n_channels
        if n_channels == 6:
            assert gesture["context"]["channels"][5]["finger"] is None
    finally:
        rig.storage.close()


@pytest.mark.parametrize("n", range(1, 7))
def test_esp32_incomplete_and_duplicate_frames_cannot_change_layout_or_refresh_it(tmp_path, n):
    rig = Rig(tmp_path, serial_format="esp32-timestamp", n_channels=n)
    try:
        pose = [1000, 650, 550, 850, 1100, 1700][:n]
        rig.esp32_pose(pose, 1)
        last_data_time = rig.engine.last_data_time
        last_device_time_ms = rig.device_ms
        # Все иные допустимые числа сенсоров отвергаются до переподключения.
        bad = [f"{rig.device_ms - 100};" + ";".join(["3"] * k)
               for k in range(1, 7) if k != n]
        bad += [f"{rig.device_ms};" + ";".join(["9"] * n),
                f"{rig.device_ms + 50};1;;3", f"{rig.device_ms + 50};1;2;"]
        rig.deliver([(rig.clock() + .05, ("\r\n".join(bad) + "\r\n").encode())])
        assert [ch.raw for ch in rig.engine.channels] == pose
        assert [ch.count for ch in rig.engine.channels] == [1] * n
        assert rig.engine.last_data_time == last_data_time
        assert rig.engine.last_device_time_ms == last_device_time_ms
        assert rig.engine.unparsed_total == len(bad)
        assert rig.engine.gestures.sequence == 0 and rig.audio.jobs == []
        rig.esp32_pose(pose, 1)
        assert [ch.count for ch in rig.engine.channels] == [2] * n
    finally:
        rig.storage.close()


@pytest.mark.parametrize("n", range(1, 7))
def test_esp32_channel_lock_survives_representation_change(tmp_path, n):
    rig = Rig(tmp_path, serial_format="esp32-timestamp", n_channels=n)
    values = [1000 + 100 * i for i in range(n)]
    try:
        rig.esp32_pose(values, 1)
        previous = rig.engine.last_device_time_ms
        rig.engine.set_settings(pose_version="joints-v1")
        assert not rig.engine.channels
        other = values[:n-1] if n > 1 else [1000, 1100]
        rig.esp32_pose(other, 1)
        assert not rig.engine.channels
        rig.deliver([(rig.clock() + .05, (";".join(map(str, [previous, *values])) + "\n").encode())])
        assert not rig.engine.channels  # повтор времени не становится первым кадром
        rig.esp32_pose(values, 1)
        assert [ch.raw for ch in rig.engine.channels] == values
        assert [ch.count for ch in rig.engine.channels] == [1] * n
    finally:
        rig.storage.close()


@pytest.mark.parametrize("n", range(1, 7))
def test_esp32_calibration_and_reconnect_use_only_measured_channels(tmp_path, n):
    rig = Rig(tmp_path, serial_format="esp32-timestamp", n_channels=n)
    values = [1569, 4095, 2000, 2500, 3000, 3500][:n]
    try:
        rig.esp32_pose(values, 1)
        rig.engine.start_calibration("open", duration=3)
        rig.esp32_pose(values, 20)
        capture = rig.engine.capture
        assert capture is not None
        assert len(capture.samples) == n
        assert all(samples == [value] * 20 for samples, value in zip(capture.samples, values))
        # Уменьшение времени сбрасывает замер и фильтры, сохраняя число каналов.
        rig.device_ms = 0
        rig.esp32_pose(values, 1)
        assert rig.engine.capture is None and rig.engine.gestures.gated
        assert [ch.filtered for ch in rig.engine.channels] == values
        assert [ch.count for ch in rig.engine.channels] == [1] * n
        # При новом подключении число сенсоров определяется заново первым кадром.
        rig.engine.on_source_status(kind=None, connected=False)
        rig.engine.on_source_status(kind="serial", connected=True)
        new_values = values[:n-1] if n > 1 else [1569, 4095]
        rig.esp32_pose(new_values, 1)
        assert [ch.raw for ch in rig.engine.channels] == new_values
        assert len(rig.engine.bits) == len(new_values)
    finally:
        rig.storage.close()


@pytest.mark.parametrize("interruption", ["clock-reset", "reconnect", "delivery-gap"])
@pytest.mark.parametrize("n", range(1, 7))
def test_esp32_hold_and_recovery_without_automatic_audio(tmp_path, interruption, n):
    rig = Rig(tmp_path, serial_format="esp32-timestamp", n_channels=n)
    bent = [1000 + 100 * i for i in range(n)]
    neutral = [300 + 100 * i for i in range(n)]
    try:
        rig.esp32_pose(bent, 16)
        rig.engine.train_gesture("Сгиб")
        rig.esp32_pose(bent, 21)
        gesture_id = rig.engine.gestures.training_result["id"]
        rig.engine.edit_gesture(gesture_id, audio="stub.mp3", assign_audio=True)
        rig.esp32_pose(bent, 30)
        assert not rig.audio.jobs
        rig.esp32_pose(neutral, 20)
        rig.device_ms += 60000   # скачок вперёд не сокращает удержание на ПК
        rig.esp32_pose(bent, 12)
        assert not rig.audio.jobs
        hold_started = rig.engine.gestures.since[1]
        rig.esp32_pose(bent, 20)
        assert rig.engine.gestures.last_event["at"] - hold_started == pytest.approx(.7)
        assert rig.audio.jobs == [(gesture_id, "stub.mp3")]
        rig.esp32_pose(bent, 30)
        assert rig.engine.gestures.sequence == 1

        rig.esp32_pose(neutral, 20)
        rig.esp32_pose(bent, 12)
        assert rig.engine.gestures.since is not None
        if interruption == "clock-reset":
            rig.device_ms = 0
        elif interruption == "reconnect":
            rig.engine.on_source_status(kind=None, connected=False)
            assert rig.engine.last_device_time_ms is None
            rig.engine.on_source_status(kind="serial", connected=True)
        else:
            rig.clock.now += .18
        rig.esp32_pose(bent, 35)
        assert rig.engine.gestures.gated and not rig.audio.pending
        assert rig.audio.jobs == [(gesture_id, "stub.mp3")]

        rig.esp32_pose(neutral, 20)
        rig.esp32_pose(bent, 35)
        assert rig.engine.gestures.sequence == 2 and len(rig.audio.jobs) == 2
    finally:
        rig.storage.close()


def test_serial_read_error_reaches_engine_and_cancels_audio(tmp_path):
    rig = Rig(tmp_path)
    callbacks = []

    class DeferredLoop:
        def call_soon_threadsafe(self, callback, *args):
            callbacks.append((callback, args))

    class Unplugged:
        in_waiting = 0
        closed = False

        def read(self, size):
            raise serial.SerialException("test unplugged")

        def close(self):
            self.closed = True

    try:
        rig.train()
        rig.pose([300, 400], 1)
        rig.pose([1000, 400], 1.7)
        assert rig.audio.pending
        rig.source._stop.clear()
        rig.source._ser, rig.source._loop = Unplugged(), DeferredLoop()
        rig.source._reader()
        for callback, args in callbacks:
            callback(*args)
        assert rig.source._ser.closed
        assert not rig.engine.source_info["connected"]
        assert "test unplugged" in rig.engine.source_info["message"]
        assert rig.engine.gestures.gated
        assert not rig.audio.pending
    finally:
        rig.storage.close()

"""HTTP/WebSocket-сервер: REST для настроек и подключения, WebSocket для живого состояния."""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .actions import ACTIONS, catalog
from .dsp import presets as dsp_presets
from .dsp.filters import FILTERS
from .imu import mount_catalog
from .engine import FINGERS, Engine
from .parser import SerialFormat
from .sources import BleSource, MockSource, ReplaySource, SerialSource, Source, list_serial_ports, scan_ble
from .storage import Storage
from .recording_import import MappedReplaySource, adc_extent, read_table, select_samples

log = logging.getLogger("flexglove")
# На Windows реестр иногда сопоставляет .js с text/plain — тогда браузер откажется загружать ES-модуль
# (hand3d.js, three.module.min.js). Задаём тип явно.
mimetypes.add_type("text/javascript", ".js")
WEB_DIR = Path(__file__).parent / "web"
STATIC_VERSION_TOKEN = "__V__"     # в index.html заменяется на версию приложения: /static/app.js?v=0.6.0


class RevalidatedStaticFiles(StaticFiles):
    """Статика с Cache-Control: no-cache — браузер может хранить файлы, но перед использованием обязан
    сверить их с сервером (ETag / Last-Modified, ответ 304 без тела). Так после обновления приложения
    не бывает «новый index.html + старые app.js/style.css из кэша» (баг v0.5.0)."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def render_index() -> str:
    """index.html с версией в ссылках на статику (?v=…): новая версия — новые адреса — гарантированно свежие файлы."""
    return (WEB_DIR / "index.html").read_text(encoding="utf-8").replace(STATIC_VERSION_TOKEN, __version__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB = DATA_DIR / "flexglove.db"


class ConnectRequest(BaseModel):
    kind: Literal["ble", "serial", "mock", "replay"]
    address: str | None = None
    name: str | None = None
    port: str | None = None
    baud: int = 115200
    serial_format: SerialFormat = "sensors"
    text: str | None = Field(default=None, max_length=50_000_000)   # содержимое CSV для replay
    recording: str | None = None                                     # или имя файла из data/recordings
    loop: bool = True
    n_channels: int = Field(default=5, ge=1, le=8)                   # число сенсоров в демо-режиме


class BindingRequest(BaseModel):
    combo: str = Field(pattern=r"^[01]{1,8}$")
    action_id: str | None = None


class InspectRecordingRequest(BaseModel):
    name: str = Field(max_length=255)
    data_base64: str = Field(max_length=34_000_000)
    sheet: str | None = None
    client_id: str = Field(default="legacy", pattern=r"^[A-Za-z0-9_-]{1,80}$")
    revision: int | None = Field(default=None, ge=1)


class OpenRecordingRequest(BaseModel):
    token: str
    time_column: int
    adc_column: int
    angle_column: int | None = None
    time_unit: str
    first_row: int = 2
    mode: Literal["adc", "reference", "relative"]
    finger: str | None = None
    joint: int | None = None
    view_min: float | None = Field(default=None, allow_inf_nan=False)
    view_max: float | None = Field(default=None, allow_inf_nan=False)
    direction: Literal["increasing", "decreasing"] = "increasing"


class PlaybackRequest(BaseModel):
    action: Literal["pause", "resume", "restart"]


class RoleModel(BaseModel):
    grip: bool = True      # канал задаёт сжатие захвата
    cmd: bool = True       # канал участвует в жестах-командах


class SettingsRequest(BaseModel):
    finger_map: list[str | None] | None = None
    joint_map: list[dict | None] | None = None
    pose_version: Literal["joints-v1", "finger-bend-v1"] | None = None
    effects_enabled: bool | None = None
    debounce_ms: int | None = Field(default=None, ge=0, le=2000)
    channel_roles: list[RoleModel] | None = Field(default=None, max_length=8)
    imu_mount: str | None = None
    hand: Literal["right", "left"] | None = None


class PipelineRequest(BaseModel):
    preset: str                                  # basic | one_euro | smooth | custom
    config: list[dict] | None = Field(default=None, max_length=16)   # для custom


class MockRequest(BaseModel):
    bits: str | None = Field(default=None, pattern=r"^[01]{1,8}$")
    bends: list[float] | None = None
    auto: bool | None = None
    tour: bool | None = None                                      # режим «обзор»: плавные движения кисти и пальцев
    roll: float | None = Field(default=None, ge=-180, le=180)     # имитация IMU: целевые углы кисти, °
    pitch: float | None = Field(default=None, ge=-180, le=180)
    yaw: float | None = Field(default=None, ge=-180, le=180)


class TrainGestureRequest(BaseModel):
    attempt_id: str = Field(default_factory=lambda: uuid.uuid4().hex, min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    template_id: str | None = None
    effect: Literal["none", "attention", "talk", "together"] | None = None


class EditGestureRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    audio: str | None = None
    effect: Literal["none", "attention", "talk", "together"] | None = None


class CancelGestureRequest(BaseModel):
    attempt_id: str = Field(min_length=1, max_length=80)


class AppState:
    def __init__(self, db_path: Path | str):
        self.storage = Storage(db_path)
        data_dir = Path(db_path).parent if str(db_path) != ":memory:" else DATA_DIR
        self.engine = Engine(self.storage, data_dir)
        self.source: Source | None = None
        self.lock = asyncio.Lock()
        self.recording_table = None
        self.recording_token = None
        self.recording_revisions: dict[str, int] = {}
        self.recording_inspection = 0

    async def disconnect(self) -> None:
        if self.source is not None:
            try:
                await self.source.stop()
            finally:
                self.source = None
        self.engine.on_source_status(kind=None, name=None, connected=False, playback=None,
                                    recording_view=None, reference_view=False, relative_view=False, message="Не подключено")

    async def connect(self, req: ConnectRequest) -> None:
        async with self.lock:
            await self.disconnect()
            on_raw, on_status = self.engine.on_raw, self.engine.on_source_status
            if req.kind == "mock":
                src: Source = MockSource(on_raw, on_status, n_channels=req.n_channels)
            elif req.kind == "serial":
                if not req.port:
                    raise HTTPException(400, "Не указан порт")
                src = SerialSource(partial(on_raw, serial_format=req.serial_format), on_status,
                                   req.port, req.baud, serial_format=req.serial_format)
            elif req.kind == "replay":
                text, name = req.text, req.name or "запись"
                if req.recording:
                    path = self.engine.recorder.folder / Path(req.recording).name
                    if not path.exists():
                        raise HTTPException(404, "Запись не найдена")
                    text, name = path.read_text(encoding="utf-8-sig"), path.name
                if not text:
                    raise HTTPException(400, "Нет данных для воспроизведения")
                try:
                    src = ReplaySource(on_raw, on_status, text, name=name, loop=req.loop)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
            else:
                if not req.address:
                    raise HTTPException(400, "Не указан адрес BLE-устройства")
                src = BleSource(on_raw, on_status, req.address, req.name)
            try:
                await src.start()
            except Exception as exc:  # noqa: BLE001 - показываем причину в интерфейсе
                log.exception("connect failed")
                try:
                    await src.stop()
                except Exception:  # noqa: BLE001
                    pass
                self.engine.on_source_status(kind=None, name=None, connected=False, message=f"Ошибка подключения: {exc}")
                raise HTTPException(502, f"Не удалось подключиться: {exc}") from exc
            self.source = src
            if req.kind == "serial":
                self.engine.set_serial_format(req.serial_format)


def create_app(db_path: Path | str = DEFAULT_DB, demo: bool = False) -> FastAPI:
    state = AppState(db_path)
    engine = state.engine

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        engine.start()
        if demo:
            await state.connect(ConnectRequest(kind="mock", n_channels=6 if engine.pose_version == "joints-v1" else 5))
        yield
        await state.disconnect()
        await engine.stop()
        state.storage.close()

    app = FastAPI(title="FlexGlove host", lifespan=lifespan)
    app.state.flex = state

    # ---------- статика ----------
    @app.get("/")
    async def index():
        return HTMLResponse(render_index(), headers={"Cache-Control": "no-store"})

    app.mount("/static", RevalidatedStaticFiles(directory=WEB_DIR), name="static")

    # ---------- служебное ----------
    @app.get("/api/ping")
    async def ping():
        # версия и папка — чтобы ярлык не открыл вместо новой версии уже запущенную старую (desktop.py)
        return {"app": "flexglove", "version": __version__, "root": str(PROJECT_ROOT)}

    @app.post("/api/shutdown")
    async def shutdown():
        """Остановить приложение (вызывает новая копия при запуске, если работает другая версия или папка)."""
        stop = getattr(app.state, "shutdown", None)
        if stop is None:
            raise HTTPException(409, "Остановка доступна только у приложения, запущенного ярлыком")
        asyncio.get_running_loop().call_later(0.2, stop)
        return {"stopping": True}

    @app.get("/api/state")
    async def get_state():
        return engine.snapshot()

    @app.get("/api/meta")
    async def meta():
        return {"actions": catalog(), "fingers": FINGERS, "version": __version__, "imu_mounts": mount_catalog()}

    @app.post("/api/gestures/train")
    async def train_gesture(req: TrainGestureRequest):
        try:
            engine.train_gesture(req.name, req.template_id, req.effect, req.attempt_id)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"detail": str(exc), "attempt_id": req.attempt_id})
        return engine.gestures.snapshot(engine.clock())

    @app.post("/api/gestures/cancel")
    async def cancel_gesture(req: CancelGestureRequest | None = None):
        if req is None:
            engine.gestures.suspend("Обучение отменено")
        else:
            engine.gestures.cancel_attempt(req.attempt_id)
        return {}

    @app.patch("/api/gestures/{gesture_id}")
    async def edit_gesture(gesture_id: str, req: EditGestureRequest):
        try:
            return engine.edit_gesture(gesture_id, name=req.name, audio=req.audio,
                                       assign_audio="audio" in req.model_fields_set, effect=req.effect)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/api/gestures/{gesture_id}")
    async def delete_gesture(gesture_id: str):
        try:
            engine.edit_gesture(gesture_id, delete=True)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {}

    @app.get("/api/audio/files")
    async def audio_files():
        return {"folder": str(engine.audio.folder), "files": engine.audio.files()}

    @app.post("/api/audio/test/{gesture_id}")
    async def test_audio(gesture_id: str):
        if engine.recording_preview:
            raise HTTPException(409, "В просмотре записи аудио отключено")
        gesture = next((t for t in engine.gestures.templates if t["id"] == gesture_id), None)
        if gesture is None:
            raise HTTPException(404, "Жест не найден")
        return engine.audio.enqueue(gesture_id, gesture.get("audio"), "test")

    @app.post("/api/audio/stop")
    async def stop_audio():
        engine.audio.stop()
        return engine.audio.snapshot()

    # ---------- подключение ----------
    @app.post("/api/recording/inspect")
    async def inspect_recording(req: InspectRecordingRequest):
        # Резервируем выбор ДО чтения в потоке. Порядок завершения потоков
        # и доставка HTTP-ответов не должны определять текущую таблицу.
        async with state.lock:
            previous = state.recording_revisions.get(req.client_id, 0)
            revision = req.revision if req.revision is not None else previous + 1
            if revision <= previous:
                raise HTTPException(409, "Выбор записи уже изменён")
            state.recording_revisions[req.client_id] = revision
            state.recording_inspection += 1
            inspection = state.recording_inspection
            state.recording_token = state.recording_table = None
        try:
            table = await asyncio.to_thread(read_table, req.name, req.data_base64, req.sheet)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        async with state.lock:
            if inspection != state.recording_inspection:
                raise HTTPException(409, "Выбор записи уже изменён")
            state.recording_token = uuid.uuid4().hex
            state.recording_table = table
            return {**table.describe(), "token": state.recording_token, "revision": revision}

    @app.post("/api/recording/range")
    async def recording_range(req: OpenRecordingRequest):
        async with state.lock:
            if req.token != state.recording_token or state.recording_table is None:
                raise HTTPException(409, "Выберите файл заново: таблица просмотра уже заменена")
            try:
                samples = await asyncio.to_thread(select_samples, state.recording_table, req.time_column,
                    req.adc_column, None, req.time_unit, req.first_row)
                return adc_extent(samples)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

    @app.post("/api/recording/open")
    async def open_recording(req: OpenRecordingRequest):
        async with state.lock:
            if req.token != state.recording_token or state.recording_table is None:
                raise HTTPException(409, "Выберите файл заново: таблица просмотра уже заменена")
            try:
                samples = await asyncio.to_thread(select_samples, state.recording_table, req.time_column,
                    req.adc_column, None if req.mode == "relative" else req.angle_column, req.time_unit, req.first_row)
                src = MappedReplaySource(engine.on_raw, engine.on_source_status, state.recording_table,
                                         samples, req.mode, req.finger, req.joint,
                                         req.view_min, req.view_max, req.direction)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            await state.disconnect()
            if req.mode in ("reference", "relative"):
                engine.recorder.stop()
            state.source = src
            await src.start()
            return engine.snapshot()["source"]

    @app.post("/api/replay/control")
    async def playback_control(req: PlaybackRequest):
        async with state.lock:
            if not isinstance(state.source, ReplaySource):
                raise HTTPException(409, "Нет источника воспроизведения")
            if req.action == "restart":
                engine._suspend_gestures("Повтор записи: сначала выйдите из позы")
                await state.source.restart()
            else:
                if req.action == "pause":
                    engine._suspend_gestures("Пауза записи: новые измерения не поступают")
                state.source.set_paused(req.action == "pause")
            return engine.snapshot()["source"]

    @app.get("/api/ble/scan")
    async def ble_scan(timeout: float = 5.0):
        try:
            return await scan_ble(timeout)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Поиск BLE не удался: {exc}. Проверьте, что Bluetooth включён.") from exc

    @app.get("/api/serial/ports")
    async def serial_ports():
        return list_serial_ports()

    @app.post("/api/connect")
    async def connect(req: ConnectRequest):
        await state.connect(req)
        return engine.snapshot()["source"]

    @app.post("/api/disconnect")
    async def disconnect():
        async with state.lock:
            await state.disconnect()
        return engine.snapshot()["source"]

    @app.post("/api/mock")
    async def mock(req: MockRequest):
        if not isinstance(state.source, MockSource):
            raise HTTPException(409, "Демо-режим не включён")
        if req.bits is not None:
            state.source.set_bits(req.bits)
        if req.bends is not None:
            state.source.set_bends(req.bends)
        if req.auto is not None:
            state.source.set_auto(req.auto)
        if any(v is not None for v in (req.roll, req.pitch, req.yaw)):
            state.source.set_angles(req.roll, req.pitch, req.yaw)
        if req.tour is not None:
            state.source.set_tour(req.tour)
        return {"bits": state.source.bits, "auto": state.source.auto, "tour": state.source.tour,
                "angles": state.source.angle_target}

    # ---------- калибровка ----------
    # Мастер: прямо → промежуточно → комфортный полный сгиб → итог.
    @app.post("/api/calibration/wizard/{target}")
    async def wizard_step(target: Literal["open", "middle", "fist"], duration: float | None = None):
        if duration is not None and not 0.5 <= duration <= 10:
            raise HTTPException(400, "Длительность замера — от 0,5 до 10 с")
        try:
            engine.wizard_start(target, duration)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return engine.snapshot()["wizard"]

    @app.post("/api/calibration/wizard-save")
    async def wizard_save():
        try:
            return engine.wizard_save()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/calibration/wizard-cancel")
    async def wizard_cancel():
        engine.wizard_cancel()
        return engine.snapshot()["wizard"]

    @app.post("/api/calibration/{target}")
    async def calibrate(target: Literal["open", "fist"]):
        try:
            engine.start_calibration(target)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"started": target}

    @app.delete("/api/calibration")
    async def reset_calibration():
        try:
            engine.reset_calibration()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {}

    # ---------- запись ----------
    @app.post("/api/recording/start")
    async def rec_start():
        try:
            return {"file": engine.start_recording()}
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/recording/stop")
    async def rec_stop():
        return {"file": engine.stop_recording()}

    @app.get("/api/recordings")
    async def recordings():
        return engine.recorder.list()

    @app.get("/api/recordings/{name}")
    async def recording_file(name: str):
        path = engine.recorder.folder / Path(name).name
        if not path.exists():
            raise HTTPException(404, "Запись не найдена")
        return FileResponse(path, filename=path.name, media_type="text/csv")

    # ---------- привязки и настройки ----------
    @app.post("/api/bindings")
    async def set_binding(req: BindingRequest):
        if req.action_id is not None and req.action_id not in ACTIONS:
            raise HTTPException(400, "Неизвестное действие")
        if req.action_id is not None and set(req.combo) == {"0"}:
            raise HTTPException(400, "Комбинация «все пальцы разогнуты» — состояние покоя, её нельзя привязать")
        engine.set_binding(req.combo, req.action_id)
        return state.storage.bindings()

    @app.delete("/api/bindings")
    async def clear_bindings():
        state.storage.clear_bindings()
        engine.set_settings()
        return {}

    @app.post("/api/settings")
    async def settings(req: SettingsRequest):
        if req.finger_map is not None and any(f is not None and f not in FINGERS for f in req.finger_map):
            raise HTTPException(400, "Неизвестный палец")
        roles = [r.model_dump() for r in req.channel_roles] if req.channel_roles is not None else None
        try:
            engine.set_settings(req.finger_map, req.debounce_ms, roles, req.imu_mount, req.hand,
                                req.joint_map, req.pose_version, req.effects_enabled)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"finger_map": engine.finger_map, "debounce_ms": engine.debounce_ms,
                "joint_map": engine.joint_map, "pose_version": engine.pose_version,
                "effects_enabled": engine.effects_enabled,
                "channel_roles": [r.as_dict() for r in engine.roles()],
                "imu_mount": engine.imu_tracker.mount, "hand": engine.hand}

    # ---------- ориентация (IMU) ----------
    @app.post("/api/imu/zero")
    async def imu_zero():
        try:
            engine.imu_zero()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return engine.snapshot()["orientation"]

    @app.post("/api/imu/calibrate")
    async def imu_calibrate():
        try:
            engine.imu_calibrate()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return engine.snapshot()["orientation"]

    # ---------- фильтрация (dsp) ----------
    @app.get("/api/pipelines")
    async def pipelines():
        return {"presets": dsp_presets.catalog(), "filters": sorted(FILTERS),
                "current": engine.snapshot()["pipeline"]}

    @app.post("/api/pipeline")
    async def set_pipeline(req: PipelineRequest):
        try:
            engine.set_pipeline(req.preset, req.config)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return engine.snapshot()["pipeline"]

    @app.post("/api/actions/{action_id}/toggle")
    async def toggle(action_id: str):
        if action_id not in ACTIONS:
            raise HTTPException(404, "Неизвестное действие")
        engine.toggle_action(action_id, source="manual")
        return engine.action_state()

    @app.post("/api/actions/reset")
    async def reset():
        engine.reset_actions()
        return engine.action_state()

    # ---------- живое состояние ----------
    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        q = engine.subscribe()
        await websocket.send_json(engine.snapshot())
        try:
            while True:
                await websocket.send_json(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            engine.unsubscribe(q)

    return app

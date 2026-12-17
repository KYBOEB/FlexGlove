"""Явный выбор столбцов записи. Угол хранится отдельно от сенсорного вектора."""
from __future__ import annotations

import base64
import binascii
import csv
import io
import math
import re
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from .sources.replay import ReplaySource

MAX_ROWS = 200_000
MAX_COLUMNS = 256
JOINT_LIMITS = {"thumb": (35, 50, 70), **{f: (85, 100, 67) for f in ("index", "middle", "ring", "pinky")}}
MIN_VIEW_SPAN = 15.0


def adc_extent(samples) -> dict:
    low, high = min(s[1] for s in samples), max(s[1] for s in samples)
    span = high - low
    valid = math.isfinite(span) and span >= max(MIN_VIEW_SPAN, max(abs(low), abs(high)) * 1e-12)
    return {"min": low, "max": high, "valid": valid, "minimum_span": MIN_VIEW_SPAN,
            "message": "" if valid else "Сигнал постоянный или диапазон слишком мал: требуется не менее 15 единиц АЦП. Относительное движение недоступно, чтобы не растягивать шум."}


@dataclass
class RecordingTable:
    name: str
    sheet: str
    sheets: list[str]
    rows: list[list]

    def describe(self) -> dict:
        header = self.rows[0]
        combined = self.sheet == "Совмещенные данные" and len(header) >= 4
        old_adc = self.sheet == "CSV" and str(header[0]).strip().lower() == "time (s)" and len(header) > 1 and all(
            re.fullmatch(r"(?:S[1-8](?: \(ADC\))?|Sensor Value \(ADC\)|(?:ax|ay|az|gx|gy|gz)(?: \([^)]*\))?)",
                         str(v).strip(), re.IGNORECASE) for v in header[1:])
        return {"name": self.name, "sheet": self.sheet, "sheets": self.sheets,
            "legacy_csv": old_adc,
            "columns": [{"index": i, "label": f"{get_column_letter(i + 1)} — {v}"}
                        for i, v in enumerate(header)],
            "first_row": 2 if any(isinstance(v, str) and not _is_number(v) for v in header) else 1,
            "suggestion": {"time_column": 0, "adc_column": 1,
                "angle_column": 3 if combined else None, "time_unit": "s" if combined else ""},
            "preview": self.rows[:5]}


def _is_number(value) -> bool:
    try:
        return math.isfinite(float(str(value).strip().replace(",", ".")))
    except (ValueError, TypeError):
        return False


def read_table(name: str, data_base64: str, sheet: str | None = None) -> RecordingTable:
    try:
        data = base64.b64decode(data_base64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Не удалось прочитать содержимое файла") from exc
    if len(data) > 25_000_000:
        raise ValueError("Файл больше 25 МБ")
    suffix = Path(name).suffix.lower()
    if suffix == ".xlsx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(i.file_size for i in archive.infolist()) > 100_000_000:
                    raise ValueError("Распакованный XLSX больше 100 МБ")
            book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            try:
                sheets = book.sheetnames
                selected = sheet or ("Совмещенные данные" if "Совмещенные данные" in sheets else sheets[0])
                if selected not in sheets:
                    raise ValueError("Лист не найден")
                ws = book[selected]
                if (ws.max_row or 0) > MAX_ROWS or (ws.max_column or 0) > MAX_COLUMNS:
                    raise ValueError("Лист превышает предел 200000 строк или 256 столбцов")
                rows = [list(row) for row in ws.iter_rows(values_only=True)]
            finally:
                book.close()
        except (zipfile.BadZipFile, InvalidFileException, ParseError, KeyError, OSError) as exc:
            raise ValueError("Повреждённый или неподдерживаемый XLSX") from exc
    elif suffix in (".csv", ".txt"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("CSV должен быть в UTF-8") from exc
        sample = text[:2048]
        delimiter = ";" if ";" in sample else "\t" if "\t" in sample else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        sheets, selected = ["CSV"], "CSV"
    else:
        raise ValueError("Выберите XLSX или CSV")
    while rows and not any(v is not None and str(v).strip() for v in rows[-1]):
        rows.pop()
    if not rows or len(rows) > MAX_ROWS or max(map(len, rows)) > MAX_COLUMNS:
        raise ValueError("Пустая или слишком большая таблица")
    width = max(map(len, rows))
    rows = [r + [None] * (width - len(r)) for r in rows]
    # В описании JSON не допускает NaN/даты. Выбранные значения проверяются
    # отдельно с указанием строки; нечисловой столбец не становится сенсором.
    rows = [[v if v is None or isinstance(v, (str, int, float)) and not isinstance(v, bool)
             and (not isinstance(v, float) or math.isfinite(v)) else str(v) for v in r] for r in rows]
    return RecordingTable(name, selected, sheets, rows)


def select_samples(table: RecordingTable, time_column: int, adc_column: int,
                   angle_column: int | None, time_unit: str, first_row: int) -> list[tuple[float, float, float | None]]:
    if time_unit not in ("s", "ms"):
        raise ValueError("Явно выберите единицы времени: секунды или миллисекунды")
    columns = [time_column, adc_column] + ([] if angle_column is None else [angle_column])
    if len(set(columns)) != len(columns) or any(c < 0 or c >= len(table.rows[0]) for c in columns):
        raise ValueError("Выберите разные существующие столбцы времени, АЦП и угла")
    if not 1 <= first_row <= len(table.rows):
        raise ValueError("Неверная первая строка данных")
    samples = []
    for row_number, row in enumerate(table.rows[first_row - 1:], first_row):
        numbers = []
        for col in columns:
            v = row[col]
            if v is None or isinstance(v, bool) or not _is_number(v):
                raise ValueError(f"Строка {row_number}, {get_column_letter(col + 1)}: требуется непустое конечное число")
            numbers.append(float(str(v).strip().replace(",", ".")))
        t, adc = numbers[:2]
        t = t if time_unit == "s" else t / 1000
        if t < 0 or samples and t <= samples[-1][0]:
            raise ValueError(f"Строка {row_number}: время должно строго возрастать и быть неотрицательным")
        samples.append((t, adc, numbers[2] if angle_column is not None else None))
    if not samples:
        raise ValueError("Нет отсчётов")
    return samples


class MappedReplaySource(ReplaySource):
    mapped = True

    def __init__(self, on_raw, on_status, table: RecordingTable, samples, mode: str,
                 finger: str | None, joint: int | None, view_min: float | None = None,
                 view_max: float | None = None, direction: str = "increasing"):
        super().__init__(on_raw, on_status, "0;0", name=table.name, loop=False)
        if mode not in ("adc", "reference", "relative"):
            raise ValueError("Неизвестный режим просмотра")
        if mode == "reference" and (finger not in JOINT_LIMITS or joint not in (1, 2, 3)
                                    or any(s[2] is None for s in samples)):
            raise ValueError("Для просмотра угла выберите столбец угла и один сустав")
        self.extent = adc_extent(samples)
        if mode == "relative":
            if finger not in JOINT_LIMITS or joint not in (1, 2, 3):
                raise ValueError("Выберите один сустав записи вручную")
            if not self.extent["valid"]:
                raise ValueError(self.extent["message"])
            if (view_min is None or view_max is None or not math.isfinite(view_min)
                    or not math.isfinite(view_max) or not math.isfinite(view_max - view_min)
                    or view_max - view_min < max(MIN_VIEW_SPAN, max(abs(view_min), abs(view_max)) * 1e-12)):
                raise ValueError("Задайте конечные границы просмотра: максимум должен быть выше минимума не менее чем на 15 единиц АЦП")
            if direction not in ("increasing", "decreasing"):
                raise ValueError("Выберите направление сгиба")
        self.view_min, self.view_max, self.direction = view_min, view_max, direction
        self.samples, self.mode, self.finger, self.joint = samples, mode, finger, joint
        self.rows = [(t, [adc]) for t, adc, _ in samples]
        self.sheet = table.sheet

    async def start(self) -> None:
        self.on_status(kind=self.kind, name=self.name, connected=True, reference_view=self.mode == "reference",
                       relative_view=self.mode == "relative",
                       recording_view=None, message=f"Запись: {self.sheet} · {len(self.rows)} отсчётов")
        await self.restart()

    def _emit(self, t, values) -> None:
        angle = self.samples[self.position][2]
        limit = JOINT_LIMITS[self.finger][self.joint - 1] if self.mode in ("reference", "relative") else None
        bend = None
        if self.mode == "relative":
            fraction = (values[0] - self.view_min) / (self.view_max - self.view_min)
            bend = min(1., max(0., fraction if self.direction == "increasing" else 1 - fraction))
            displayed, clamped = bend * limit, fraction < 0 or fraction > 1
        else:
            displayed = min(limit, max(0, angle)) if limit is not None else None
            bend = displayed / limit if limit is not None else None
            clamped = displayed != angle if limit is not None else False
        self.on_status(recording_view={"time": t, "adc": values[0], "angle": angle,
            "finger": self.finger, "joint": self.joint, "model_angle": displayed,
            "limit": limit, "clamped": clamped, "mode": self.mode,
            "bend": bend, "sheet": self.sheet,
            "view_range": {**self.extent, "low": self.view_min, "high": self.view_max,
                           "direction": self.direction} if self.mode == "relative" else None})
        if self.mode == "adc":
            self.on_raw(format(Decimal(repr(values[0])), "f") + "\n")

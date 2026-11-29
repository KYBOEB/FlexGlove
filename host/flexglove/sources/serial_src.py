"""Последовательный порт: USB-кабель или Bluetooth Classic (SPP).

На macOS ESP32 с BluetoothSerial после сопряжения появляется как /dev/cu.<имя>,
на Windows — как COM-порт. Каждая строка — одно сообщение.
"""
from __future__ import annotations

import asyncio
import threading
from functools import partial

import serial
from serial.tools import list_ports

from ..parser import SerialFormat
from .base import Source

MAX_LINE_BYTES = 4096


def list_serial_ports() -> list[dict]:
    ports = []
    for p in list_ports.comports():
        ports.append({"port": p.device, "description": p.description or "", "hwid": p.hwid or ""})
    return ports


class SerialSource(Source):
    kind = "serial"

    def __init__(self, on_raw, on_status, port: str, baud: int = 115200, *,
                 serial_format: SerialFormat = "sensors"):
        super().__init__(on_raw, on_status)
        self.port = port
        self.baud = baud
        self.serial_format = serial_format
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ser: serial.Serial | None = None

    async def start(self) -> None:
        self._stop.clear()
        self._loop = asyncio.get_running_loop()
        self.on_status(kind=self.kind, name=self.port, connected=False, message=f"Открываю {self.port}…")
        # открываем порт в отдельном потоке, чтобы не блокировать сервер
        self._ser = await asyncio.to_thread(serial.Serial, self.port, self.baud, timeout=0.2)
        self.on_status(kind=self.kind, name=self.port, connected=True, message=f"Порт {self.port}, {self.baud} бод")
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        assert self._ser is not None and self._loop is not None
        buf = b""
        discard_line = False
        strict_lines = self.serial_format == "esp32-timestamp"
        try:
            while not self._stop.is_set():
                # Ждём только первый байт; остаток читаем без ожидания наполнения.
                # На пустом порту read(1) блокируется до timeout, не занимая CPU.
                chunk = self._ser.read(max(1, min(256, self._ser.in_waiting)))
                if self._stop.is_set():
                    break
                if not chunk:
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not strict_lines or (not discard_line and len(line) <= MAX_LINE_BYTES):
                        self._loop.call_soon_threadsafe(self._deliver, line + b"\n")
                    discard_line = False
                if len(buf) > MAX_LINE_BYTES or discard_line:
                    if strict_lines:
                        discard_line = True  # не принимать хвост повреждённой строки до LF
                    else:
                        self._loop.call_soon_threadsafe(self._deliver, buf)
                    buf = b""
        except (serial.SerialException, OSError) as exc:
            if not self._stop.is_set():
                # exc очищается Python при выходе из except: сохраняем текст сейчас.
                self._loop.call_soon_threadsafe(partial(self._report_error, f"Порт закрыт: {exc}"))
        finally:
            self._ser.close()

    def _deliver(self, data: bytes) -> None:
        if not self._stop.is_set():
            self.on_raw(data)

    def _report_error(self, message: str) -> None:
        if not self._stop.is_set():
            self.on_status(kind=self.kind, name=self.port, connected=False, message=message)

    async def stop(self) -> None:
        self._stop.set()
        if self._thread:
            # read ограничен timeout=0.2; ждём завершения до смены источника.
            await asyncio.to_thread(self._thread.join)
        elif self._ser:
            await asyncio.to_thread(self._ser.close)
        self.on_status(kind=None, name=None, connected=False, message="Не подключено")

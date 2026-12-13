import struct

import pytest

from flexglove.parser import parse_message


@pytest.mark.parametrize("line, timestamp, values", [
    (b"0;1\r\n", 0, (1,)),
    (b"50;0;2;3;4;5;6\n", 50, (0, 2, 3, 4, 5, 6)),
    ("4294967295;213.5", 4294967295, (213.5,)),
    (b"174400;1569\r\n", 174400, (1569,)),
    (b"207250;3759;4095\r\n", 207250, (3759, 4095)),
    (b"50;1;2;3\n", 50, (1, 2, 3)),
    (b"50;1;2;3;4\r\n", 50, (1, 2, 3, 4)),
    (b"50;1;2;3;4;5\n", 50, (1, 2, 3, 4, 5)),
])
def test_esp32_timestamp_is_separate_from_sensor_values(line, timestamp, values):
    frame, = parse_message(line, serial_format="esp32-timestamp")
    assert (frame.t_ms, frame.values, frame.n, frame.imu) == (timestamp, values, len(values), None)
    legacy, = parse_message(line, prefer_values=True)
    assert legacy.t_ms is None and legacy.values == (timestamp, *values)


@pytest.mark.parametrize("line", [
    b"50\r\n", b"50;1;2;3;4;5;6;7\n",
    b"50;1;;3;4;5;6\n", b"50;1;2;3;4;5;\n", b"50;1;\n", b";1\n",
    b"-1;213\n", b"0.1;213\n", b"4294967296;213\n", b"50;nan\n",
    b"50;" + b"9" * 400 + b"\n", b"50;1\xff\n", b"50;1 2\n",
    b"50;1\r60;2\n", b"50;1\n60;2\n", b"50;1|1;2;3;4;5;6\n",
])
def test_esp32_damaged_line_has_no_fallback(line):
    assert parse_message(line, serial_format="esp32-timestamp") == []


# ---------- значения АЦП (основной формат) ----------
@pytest.mark.parametrize("msg, values", [
    (b"213", (213,)), (b"213\r\n", (213,)), (b"213.0", (213,)),
    (b"213;215;210;220;218", (213, 215, 210, 220, 218)),
    (b"213,215,210,220,218\n", (213, 215, 210, 220, 218)),
    (b"213 215\t210", (213, 215, 210)), (b"adc: 213", (213,)),
])
def test_text_values(msg, values):
    (f,) = parse_message(msg)
    assert f.kind == "values" and f.values == tuple(float(v) for v in values)


def test_binary_uint16_values():
    (f,) = parse_message(struct.pack("<5H", 213, 900, 210, 220, 218))
    assert f.kind == "values" and f.values == (213, 900, 210, 220, 218)


def test_binary_single_uint16_and_int32():
    assert parse_message(struct.pack("<H", 213))[0].values == (213,)
    assert parse_message(struct.pack("<i", 213))[0].values == (213,)


def test_binary_v01():
    pkt = struct.pack("<BBHIB", 1, 2, 7, 1000, 0b10) + struct.pack("<2H", 1500, 2500)
    (f,) = parse_message(pkt)
    assert f.fmt == "v0.1-bin" and f.values == (1500, 2500) and f.combo == "01" and f.t_ms == 1000


# ---------- метки каналов ----------
@pytest.mark.parametrize("msg, tags", [
    (b"S1:213", {1: 213}), (b"ch2=215", {2: 215}), (b"A0: 210", {0: 210}), (b"3:220", {3: 220}),
    (b"S1:213 S2:215", {1: 213, 2: 215}),
])
def test_tagged(msg, tags):
    (f,) = parse_message(msg)
    assert f.kind == "tagged" and f.tags == {k: float(v) for k, v in tags.items()}


# ---------- биты (совместимость с этапом 0) ----------
@pytest.mark.parametrize("msg, combo", [(b"01", "01"), (b"1 0", "10"), (b"[1,0]", "10"), ("bits=01", "01"), (b"11111", "11111")])
def test_bits(msg, combo):
    (f,) = parse_message(msg)
    assert f.kind == "bits" and f.combo == combo


def test_ambiguous_01_becomes_values_when_stream_is_values():
    assert parse_message(b"1", prefer_values=True)[0].kind == "values"
    assert parse_message(b"10", prefer_values=True)[0].values == (10,)


def test_single_byte_mask():
    assert parse_message(bytes([1]))[0].combo == "10"


@pytest.mark.parametrize("msg", [b"", b"hello", b"\n\n", b"# debug ch1=213", b"1;2;3;4;5;6;7;8;9"])
def test_garbage(msg):
    assert parse_message(msg) == []


# ---------- протокол v0.3: гибкие + MPU6050 ----------
def test_v03_flex_and_imu():
    (f,) = parse_message(b"213;300|12;-4;998;5;-12;3\n")
    assert f.kind == "values" and f.values == (213, 300)
    assert f.imu == (12, -4, 998, 5, -12, 3) and f.fmt == "text-values+imu"


def test_v03_five_flex_sensors_fit():
    """5 гибких + 6 IMU = 11 чисел — больше MAX_CHANNELS, но IMU не считается каналами."""
    (f,) = parse_message("213;215;210;220;218|0;0;1000;0;0;0")
    assert f.n == 5 and f.imu == (0, 0, 1000, 0, 0, 0)


def test_v02_line_has_no_imu():
    (f,) = parse_message(b"213;300\n")
    assert f.imu is None and f.fmt == "text-values"


@pytest.mark.parametrize("msg, values", [(b"213|215", (213, 215)), (b"1|2|3|4|5|6|7", (1, 2, 3, 4, 5, 6, 7))])
def test_pipe_without_six_imu_numbers_is_plain_separator(msg, values):
    (f,) = parse_message(msg, prefer_values=True)
    assert f.imu is None and f.values == tuple(float(v) for v in values)


@pytest.mark.parametrize("msg", [b"213;300|12;-4;998", b"213;300|12", b"213;300|a;b;c;d;e;f", b"213;300|1;2;3;4;5;6;7;8;9"])
def test_v03_broken_imu_is_rejected(msg):
    assert parse_message(msg) == []

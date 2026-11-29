from types import SimpleNamespace

import pytest

from rov_firmware.sensors import smp2000 as smp2000_module
from rov_firmware.sensors.smp2000 import (
    SMP2000_I2C_ADDRESS,
    START_MEASUREMENT,
    STATUS_COMMAND_MODE,
    STATUS_DIAGNOSTIC_FAULT,
    Smp2000,
    Smp2000Calibration,
    Smp2000Error,
    Smp2000Frame,
    to_celsius,
)


# The vendor communication instruction's worked example: a 20-120 kPa part
# returning the frame 04 9B B0 C5 56 AA.
EXAMPLE_BRIDGE_COUNTS = 0x9BB0C5
EXAMPLE_TEMPERATURE_COUNTS = 0x56AA
FULL_SCALE = 16777216


def test_pressure_conversion_matches_the_vendor_worked_example():
    sensor = Smp2000(
        Smp2000Calibration(
            pressure_min_kpa=20.0,
            pressure_max_kpa=120.0,
            span_min_counts=int(0.15 * FULL_SCALE),
            span_max_counts=int(0.85 * FULL_SCALE),
        )
    )

    assert sensor.to_kilopascal(EXAMPLE_BRIDGE_COUNTS) == pytest.approx(
        85.45229, abs=1e-3
    )


def test_temperature_conversion_matches_the_vendor_worked_example():
    assert to_celsius(EXAMPLE_TEMPERATURE_COUNTS) == pytest.approx(24.32, abs=0.01)


class FakeBus:
    def __init__(self, _bus_number):
        self.closed = False

    def close(self):
        self.closed = True


def _sensor_with_frames(monkeypatch, frames):
    buses = []

    def open_bus(bus_number):
        buses.append(FakeBus(bus_number))
        return buses[-1]

    monkeypatch.setattr(smp2000_module, "SMBus", open_bus)
    remaining = iter(frames)
    sensor = Smp2000(
        Smp2000Calibration(
            pressure_min_kpa=0.0,
            pressure_max_kpa=1000.0,
            span_min_counts=int(0.15 * FULL_SCALE),
            span_max_counts=int(0.85 * FULL_SCALE),
        )
    )
    monkeypatch.setattr(sensor, "_measure_frame", lambda: next(remaining))
    return sensor, buses


@pytest.mark.parametrize(
    "status", [STATUS_COMMAND_MODE, STATUS_DIAGNOSTIC_FAULT], ids=["command", "fault"]
)
def test_open_rejects_a_frame_that_is_not_a_valid_conversion(monkeypatch, status):
    sensor, buses = _sensor_with_frames(monkeypatch, [Smp2000Frame(status, 0, 0)])

    with pytest.raises(Smp2000Error):
        sensor.open()

    assert buses[0].closed


def test_open_rejects_a_conversion_that_times_out(monkeypatch):
    sensor, buses = _sensor_with_frames(monkeypatch, [None])

    with pytest.raises(Smp2000Error):
        sensor.open()

    assert buses[0].closed


class FakeMessage:
    def __init__(self, kind, address, data):
        self.kind = kind
        self.address = address
        self.data = list(data)

    def __iter__(self):
        return iter(self.data)


class FakeI2cMsg:
    @staticmethod
    def write(address, data):
        return FakeMessage("write", address, data)

    @staticmethod
    def read(address, length):
        return FakeMessage("read", address, [0] * length)


class ProtocolBus:
    """Answers each read with the next scripted frame, repeating the last."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.writes = []
        self.reads = 0

    def i2c_rdwr(self, message):
        if message.kind == "write":
            self.writes.append((message.address, message.data))
            return
        self.reads += 1
        frame = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        message.data = list(frame)

    def close(self):
        pass


def _protocol_sensor(monkeypatch, frames):
    bus = ProtocolBus(frames)
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(smp2000_module, "SMBus", lambda _bus_number: bus)
    monkeypatch.setattr(smp2000_module, "i2c_msg", FakeI2cMsg)
    monkeypatch.setattr(
        smp2000_module,
        "time",
        SimpleNamespace(sleep=sleep, perf_counter=lambda: clock[0]),
    )
    sensor = Smp2000(
        Smp2000Calibration(
            pressure_min_kpa=20.0,
            pressure_max_kpa=120.0,
            span_min_counts=int(0.15 * FULL_SCALE),
            span_max_counts=int(0.85 * FULL_SCALE),
        )
    )
    return sensor, bus


# The vendor example frame, then the same frame with the stale status bit set.
VALID_FRAME = (0x04, 0x9B, 0xB0, 0xC5, 0x56, 0xAA)
STALE_FRAME = (0x44, *VALID_FRAME[1:])


def test_a_measurement_starts_with_one_command_byte_and_decodes_the_frame(
    monkeypatch,
):
    sensor, bus = _protocol_sensor(monkeypatch, [VALID_FRAME])
    sensor.open()
    bus.writes.clear()

    measurement = sensor.measure()

    assert bus.writes == [(SMP2000_I2C_ADDRESS, [START_MEASUREMENT])]
    assert START_MEASUREMENT == 0xB3
    assert measurement is not None
    assert measurement.pressure_kpa == pytest.approx(85.45229, abs=1e-3)
    assert measurement.temperature_c == pytest.approx(24.32, abs=0.01)


def test_stale_frames_are_polled_until_the_conversion_completes(monkeypatch):
    sensor, bus = _protocol_sensor(
        monkeypatch, [VALID_FRAME, STALE_FRAME, STALE_FRAME, VALID_FRAME]
    )
    sensor.open()

    measurement = sensor.measure()

    assert measurement is not None
    assert measurement.pressure_kpa == pytest.approx(85.45229, abs=1e-3)
    assert bus.reads == 4


def test_a_conversion_that_stays_stale_times_out(monkeypatch):
    sensor, _ = _protocol_sensor(monkeypatch, [VALID_FRAME, STALE_FRAME])
    sensor.open()

    assert sensor.measure() is None

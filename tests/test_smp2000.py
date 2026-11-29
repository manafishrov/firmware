import pytest

from rov_firmware.sensors import smp2000 as smp2000_module
from rov_firmware.sensors.smp2000 import (
    STATUS_COMMAND_MODE,
    STATUS_DIAGNOSTIC_FAULT,
    Smp2000,
    Smp2000Calibration,
    Smp2000Error,
    Smp2000Frame,
    Smp2000Measurement,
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


def test_average_stops_at_the_first_timed_out_measurement(monkeypatch):
    calls = []

    def measure():
        calls.append(None)
        return None if len(calls) == 2 else Smp2000Measurement(100.0, 20.0)

    sensor, _ = _sensor_with_frames(monkeypatch, [])
    monkeypatch.setattr(sensor, "measure", measure)

    assert sensor.measure_average(25) is None
    assert len(calls) == 2

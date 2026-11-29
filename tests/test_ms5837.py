import pytest

from rov_firmware.sensors import ms5837_30ba
from rov_firmware.sensors.ms5837_30ba import Ms5837


class FakeMs5837Library:
    instances = 0
    bus_available = True

    def __init__(self):
        FakeMs5837Library.instances += 1
        # Like the library, a bus that fails to open leaves no bus behind.
        self._bus = object() if FakeMs5837Library.bus_available else None

    def init(self):
        return self._bus is not None

    def read(self):
        return True

    def pressure(self, conversion):
        # The library reports mbar scaled by the requested unit.
        return 1013.25 * conversion

    def temperature(self):
        return 11.5


@pytest.fixture
def library(monkeypatch):
    FakeMs5837Library.instances = 0
    FakeMs5837Library.bus_available = True
    monkeypatch.setattr(ms5837_30ba, "MS5837_30BA", FakeMs5837Library)
    return FakeMs5837Library


@pytest.mark.usefixtures("library")
def test_measurement_is_reported_in_kilopascal():
    sensor = Ms5837()
    sensor.open()

    measurement = sensor.measure()

    assert measurement is not None
    assert measurement.pressure_kpa == pytest.approx(101.325)
    assert measurement.temperature_c == pytest.approx(11.5)


def test_open_fails_without_valid_calibration(library, monkeypatch):
    monkeypatch.setattr(library, "init", lambda _self: False)

    with pytest.raises(OSError, match="MS5837"):
        Ms5837().open()


def test_reopening_reuses_the_library_instance(library):
    sensor = Ms5837()

    sensor.open()
    sensor.open()

    assert library.instances == 1


def test_a_bus_that_failed_to_open_is_retried(library):
    sensor = Ms5837()
    library.bus_available = False
    with pytest.raises(OSError, match="MS5837"):
        sensor.open()

    library.bus_available = True
    sensor.open()

    assert library.instances == 2
    assert sensor.measure() is not None


def test_a_failed_read_is_no_measurement(library, monkeypatch):
    monkeypatch.setattr(library, "read", lambda _self: False)
    sensor = Ms5837()
    sensor.open()

    assert sensor.measure() is None


def test_measure_before_open_is_no_measurement():
    assert Ms5837().measure() is None

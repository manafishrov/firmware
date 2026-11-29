from typing import Any, cast

from rov_firmware.sensors.pressure_driver import (
    PressureMeasurement,
    measure_average,
    measure_slowest_cycle,
)


class ScriptedDriver:
    def __init__(self, readings):
        self.readings = list(readings)
        self.calls = 0

    def measure(self):
        self.calls += 1
        return self.readings.pop(0)


def test_average_is_the_mean_of_every_reading():
    driver = ScriptedDriver(PressureMeasurement(p, 20.0) for p in (99.0, 101.0))

    assert measure_average(cast(Any, driver), 2) == 100.0


def test_average_stops_at_the_first_failed_measurement():
    driver = ScriptedDriver([PressureMeasurement(100.0, 20.0), None, None])

    assert measure_average(cast(Any, driver), 25) is None
    assert driver.calls == 2


def test_timing_probe_stops_at_the_first_failed_measurement():
    driver = ScriptedDriver([PressureMeasurement(100.0, 20.0), None, None])

    measure_slowest_cycle(cast(Any, driver), samples=5)

    assert driver.calls == 2

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from rov_firmware.constants import (
    DENSITY_SALTWATER,
    GRAVITY,
    PRESSURE_SENSOR_RECONNECT_INTERVAL_S,
)
from rov_firmware.sensors import pressure as pressure_module
from rov_firmware.sensors.pressure import PressureSensor, open_pressure_driver
from rov_firmware.sensors.pressure_driver import PressureMeasurement


class StopLoopError(Exception):
    pass


class FakeDriver:
    def __init__(self, name="SMP2000", read_frequency=20, connected=True):
        self.name = name
        self.read_frequency = read_frequency
        self.depth_derivative_ema_tau = 0.1
        self.connected = connected
        self.open_calls = 0
        self.measure_calls = 0
        self.pressure_kpa = 106.325

    def open(self):
        self.open_calls += 1
        if not self.connected:
            raise OSError(121, "Remote I/O error")

    def measure(self):
        self.measure_calls += 1
        if not self.connected:
            raise OSError(5, "Input/output error")
        return PressureMeasurement(pressure_kpa=self.pressure_kpa, temperature_c=18.0)


def run_read_loop(sensor, rov_state, monkeypatch, script, stop_at):
    clock = [0.0]
    health = []

    def sleep(seconds):
        clock[0] += max(seconds, 0.001)
        script(clock[0])
        health.append((clock[0], rov_state.system_health.pressure_sensor_healthy))
        if clock[0] >= stop_at:
            raise StopLoopError

    monkeypatch.setattr(
        pressure_module,
        "time",
        SimpleNamespace(
            sleep=sleep, monotonic=lambda: clock[0], perf_counter=lambda: clock[0]
        ),
    )
    with pytest.raises(StopLoopError):
        sensor._blocking_read_loop()
    return health


def test_pressure_sensor_reconnects_after_being_unplugged(rov_state, monkeypatch):
    smp2000 = FakeDriver()
    sensor = PressureSensor(rov_state, drivers=(smp2000,))
    sensor.sensor = cast(Any, smp2000)
    # The fake reads 5 kPa above this reference, so depth should stay put while
    # the sensor drops out and comes back. The loop picks the density itself
    # from the config, so derive the expected depth the same way.
    sensor.surface_pressure_pa = 101_325.0
    expected_depth = 5_000.0 / (DENSITY_SALTWATER * GRAVITY)
    rov_state.system_health.pressure_sensor_healthy = True

    def script(now):
        smp2000.connected = not 1.0 <= now < 25.0

    health = run_read_loop(sensor, rov_state, monkeypatch, script, stop_at=40.0)

    lost = next(now for now, healthy in health if not healthy)
    restored = next(now for now, healthy in health if now > lost and healthy)
    assert lost < 2.0
    assert 25.0 <= restored <= 25.0 + PRESSURE_SENSOR_RECONNECT_INTERVAL_S + 1.5
    # One failed attempt per interval while unplugged, then the successful one.
    assert smp2000.open_calls == 3
    assert rov_state.pressure.depth == pytest.approx(expected_depth)


def test_pressure_sensor_missing_at_boot_is_retried(rov_state, monkeypatch):
    smp2000 = FakeDriver()
    sensor = PressureSensor(rov_state, drivers=(smp2000,))
    rov_state.system_health.pressure_sensor_healthy = False

    run_read_loop(sensor, rov_state, monkeypatch, lambda _now: None, stop_at=12.0)

    assert sensor.sensor is smp2000
    assert rov_state.system_health.pressure_sensor_healthy


def test_reconnect_does_not_rezero_the_surface_reference(rov_state, monkeypatch):
    # An outage that ends underwater must not re-zero depth at that depth.
    smp2000 = FakeDriver()
    sensor = PressureSensor(rov_state, drivers=(smp2000,))
    sensor.sensor = cast(Any, smp2000)
    sensor.surface_pressure_pa = 99_000.0
    rov_state.system_health.pressure_sensor_healthy = True

    def script(now):
        smp2000.connected = not 1.0 <= now < 15.0

    run_read_loop(sensor, rov_state, monkeypatch, script, stop_at=30.0)

    assert sensor.surface_pressure_pa == pytest.approx(99_000.0)


def test_depth_rate_restarts_from_zero_after_a_reconnect(rov_state, monkeypatch):
    # A descent before the outage must not leak into the depth-hold D term once
    # the sensor comes back with the ROV holding still.
    smp2000 = FakeDriver()
    sensor = PressureSensor(rov_state, drivers=(smp2000,))
    sensor.sensor = cast(Any, smp2000)
    rov_state.system_health.pressure_sensor_healthy = True
    rates_after_reconnect = []

    def script(now):
        smp2000.connected = not 1.0 <= now < 15.0
        if now < 1.0:
            smp2000.pressure_kpa = 106.325 + 5.0 * now
        else:
            smp2000.pressure_kpa = 120.0
        if now >= 15.0 and rov_state.system_health.pressure_sensor_healthy:
            rates_after_reconnect.append(rov_state.pressure.depth_change)

    run_read_loop(sensor, rov_state, monkeypatch, script, stop_at=30.0)

    assert rates_after_reconnect
    assert rates_after_reconnect[-1] == pytest.approx(0.0)
    assert all(rate == pytest.approx(0.0) for rate in rates_after_reconnect[1:])


def test_falls_back_to_the_ms5837_at_its_own_rate(rov_state, monkeypatch):
    smp2000 = FakeDriver(connected=False)
    ms5837 = FakeDriver(name="MS5837", read_frequency=15)
    sensor = PressureSensor(rov_state, drivers=(smp2000, ms5837))
    rov_state.system_health.pressure_sensor_healthy = False
    reads_at = {}

    def script(now):
        reads_at.setdefault(round(now), ms5837.measure_calls)

    run_read_loop(sensor, rov_state, monkeypatch, script, stop_at=22.0)

    assert sensor.sensor is ms5837
    assert smp2000.measure_calls == 0
    assert reads_at[21] - reads_at[11] == pytest.approx(150, abs=2)


def test_a_reconnect_detects_a_swapped_sensor(rov_state, monkeypatch):
    smp2000 = FakeDriver()
    ms5837 = FakeDriver(name="MS5837", read_frequency=15, connected=False)
    sensor = PressureSensor(rov_state, drivers=(smp2000, ms5837))
    sensor.sensor = cast(Any, smp2000)
    rov_state.system_health.pressure_sensor_healthy = True

    def script(now):
        if now >= 1.0:
            smp2000.connected = False
            ms5837.connected = True

    run_read_loop(sensor, rov_state, monkeypatch, script, stop_at=15.0)

    assert sensor.sensor is ms5837
    assert rov_state.system_health.pressure_sensor_healthy


def test_detection_reports_every_sensor_when_none_respond():
    drivers = (
        FakeDriver(connected=False),
        FakeDriver(name="MS5837", read_frequency=15, connected=False),
    )

    with pytest.raises(OSError, match=r"SMP2000: .*; MS5837: "):
        open_pressure_driver(cast(Any, drivers))


def test_initialize_detects_the_sensor_and_zeroes_depth(rov_state, monkeypatch):
    toasts = []
    monkeypatch.setattr(pressure_module, "toast_error", lambda **kw: toasts.append(kw))
    smp2000 = FakeDriver(connected=False)
    ms5837 = FakeDriver(name="MS5837", read_frequency=15)
    ms5837.pressure_kpa = 99.5
    sensor = PressureSensor(rov_state, drivers=(smp2000, ms5837))

    asyncio.run(sensor.initialize())

    assert sensor.sensor is ms5837
    assert sensor.surface_pressure_pa == pytest.approx(99_500.0)
    assert rov_state.system_health.pressure_sensor_healthy
    assert not toasts


def test_initialize_without_a_sensor_reports_it_unhealthy(rov_state, monkeypatch):
    toasts = []
    monkeypatch.setattr(pressure_module, "toast_error", lambda **kw: toasts.append(kw))
    sensor = PressureSensor(
        rov_state,
        drivers=(
            FakeDriver(connected=False),
            FakeDriver(name="MS5837", read_frequency=15, connected=False),
        ),
    )
    rov_state.system_health.pressure_sensor_healthy = True

    asyncio.run(sensor.initialize())

    assert sensor.sensor is None
    assert not rov_state.system_health.pressure_sensor_healthy
    assert [toast["content"].message_key for toast in toasts] == [
        "toasts_pressure_sensor_init_failed"
    ]

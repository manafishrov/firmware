"""Pressure sensor interface for the ROV firmware."""

import asyncio
from collections.abc import Sequence
import math
import time

from ..constants import (
    DENSITY_FRESHWATER,
    DENSITY_SALTWATER,
    GRAVITY,
    MBAR_PER_KILOPASCAL,
    PASCAL_PER_KILOPASCAL,
    PRESSURE_SENSOR_RECONNECT_INTERVAL_S,
    SMP2000_PRESSURE_MAX_KPA,
    SMP2000_PRESSURE_MIN_KPA,
    SMP2000_SPAN_MAX_COUNTS,
    SMP2000_SPAN_MIN_COUNTS,
    SURFACE_PRESSURE_CAPTURE_SAMPLES,
    SURFACE_PRESSURE_MAX_ABOVE_PA,
    SURFACE_PRESSURE_MAX_BELOW_PA,
    SURFACE_PRESSURE_PA,
    SYSTEM_FAILURE_THRESHOLD,
)
from ..log import log_error, log_info, log_warn
from ..models.config import FluidType
from ..models.sensors import PressureData
from ..rov_state import RovState
from ..toast import ToastContent, toast_error
from .ms5837_30ba import Ms5837
from .pressure_driver import PressureDriver, measure_average, measure_slowest_cycle
from .smp2000 import Smp2000, Smp2000Calibration


def create_pressure_drivers() -> tuple[PressureDriver, ...]:
    """Create a driver for every supported pressure sensor, in probe order.

    The models sit at different I2C addresses, so probing one never disturbs
    the other. Creating a driver does not touch the bus.

    Returns:
        The SMP2000 driver, then the MS5837 driver.
    """
    smp2000 = Smp2000(
        Smp2000Calibration(
            pressure_min_kpa=SMP2000_PRESSURE_MIN_KPA,
            pressure_max_kpa=SMP2000_PRESSURE_MAX_KPA,
            span_min_counts=SMP2000_SPAN_MIN_COUNTS,
            span_max_counts=SMP2000_SPAN_MAX_COUNTS,
        )
    )
    return (smp2000, Ms5837())


def open_pressure_driver(drivers: Sequence[PressureDriver]) -> PressureDriver:
    """Open the first sensor that responds.

    Args:
        drivers: The supported sensors, in probe order.

    Returns:
        The driver of the sensor that is fitted.

    Raises:
        OSError: If none of the sensors responds.
    """
    errors: list[str] = []
    for driver in drivers:
        try:
            driver.open()
        except Exception as e:
            errors.append(f"{driver.name}: {e}")
            continue
        return driver
    message = "no pressure sensor responded (" + "; ".join(errors) + ")"
    raise OSError(message)


class DepthRate:
    """Low-pass filtered depth derivative, in metres per second."""

    def __init__(self) -> None:
        """Start with no previous reading."""
        self.reset()

    def reset(self) -> None:
        """Forget the previous reading and the filtered rate.

        Called when the sensor drops out, so the rate after a reconnect does
        not carry over motion from before the outage.
        """
        self.value: float = 0.0
        self._previous_depth: float = 0.0
        self._previous_time: float = 0.0

    def update(self, depth: float, now: float, tau: float) -> float:
        """Fold in a new depth reading.

        Args:
            depth: The new depth in metres.
            now: When it was read, in `time.perf_counter` seconds.
            tau: The filter time constant in seconds.

        Returns:
            The filtered rate, which stays at zero for the first reading.
        """
        if self._previous_time > 0.0:
            dt = now - self._previous_time
            raw_rate = (depth - self._previous_depth) / dt
            alpha = math.exp(-dt / tau)
            self.value = alpha * self.value + (1.0 - alpha) * raw_rate
        self._previous_depth = depth
        self._previous_time = now
        return self.value


class PressureSensor:
    """Pressure sensor class."""

    def __init__(
        self, state: RovState, drivers: Sequence[PressureDriver] | None = None
    ):
        """Initialize the pressure sensor.

        Args:
            state: The ROV state.
            drivers: The sensors to probe for, in order. Defaults to every
                supported model.
        """
        self.state: RovState = state
        self.drivers: Sequence[PressureDriver] = (
            create_pressure_drivers() if drivers is None else drivers
        )
        self.sensor: PressureDriver | None = None
        self.current_fluid_type: FluidType | None = None
        self.fluid_density: float = DENSITY_FRESHWATER
        self.surface_pressure_pa: float = SURFACE_PRESSURE_PA
        self._next_reconnect_time: float = 0.0
        self._reconnect_failure_logged: bool = False

    async def initialize(self) -> None:
        """Asynchronously initialize the pressure sensor."""
        try:
            log_info("Attempting to initialize pressure sensor...")
            sensor = await asyncio.to_thread(self._open_sensor)
            self.surface_pressure_pa = await asyncio.to_thread(
                self._capture_surface_pressure, sensor
            )
            self.state.system_health.pressure_sensor_healthy = True
            log_info(f"{sensor.name} pressure sensor initialized successfully.")
            await asyncio.to_thread(self._check_achievable_read_rate, sensor)
        except Exception as e:
            self.state.system_health.pressure_sensor_healthy = False
            log_error(
                f"Failed to initialize pressure sensor. Is it connected? Error: {e}"
            )
            toast_error(
                identifier=None,
                content=ToastContent(
                    message_key="toasts_pressure_sensor_init_failed",
                    description_key="toasts_pressure_sensor_init_failed_description",
                ),
                action=None,
            )

    def _open_sensor(self) -> PressureDriver:
        """Detect and open whichever supported sensor is fitted.

        Probes every model on each attempt, so a sensor that is missing at boot
        or swapped while the ROV is off is picked up on the next reconnect. The
        drivers are reused across attempts, so probing does not leak bus
        handles.

        Returns:
            The driver of the sensor that responded.
        """
        sensor = open_pressure_driver(self.drivers)
        self.sensor = sensor
        self._update_fluid_density()
        return sensor

    def _capture_surface_pressure(self, sensor: PressureDriver) -> float:
        """Measure the pressure to treat as zero depth.

        Runs once at startup, before the read loop, so depth is relative to the
        actual surface pressure at this place and time. A capture outside the
        plausible band around standard atmospheric pressure falls back to the
        standard value, which keeps a Pi that boots underwater from silently
        zeroing depth at the wrong level.

        Deliberately not repeated when the sensor reconnects: an outage that
        ends underwater would otherwise re-zero depth at that depth.

        Args:
            sensor: The opened sensor to read.

        Returns:
            The surface reference pressure in pascal.
        """
        standard_kpa = SURFACE_PRESSURE_PA / PASCAL_PER_KILOPASCAL
        try:
            pressure_kpa = measure_average(sensor, SURFACE_PRESSURE_CAPTURE_SAMPLES)
        except Exception as e:
            log_error(
                f"Could not capture surface pressure, using {standard_kpa:.3f} kPa: {e}"
            )
            return SURFACE_PRESSURE_PA
        if pressure_kpa is None:
            log_warn(
                f"No surface pressure reading, using {standard_kpa:.3f} kPa. "
                "Depth will drift with the weather until the next restart."
            )
            return SURFACE_PRESSURE_PA
        pressure_pa = pressure_kpa * PASCAL_PER_KILOPASCAL
        lowest = SURFACE_PRESSURE_PA - SURFACE_PRESSURE_MAX_BELOW_PA
        highest = SURFACE_PRESSURE_PA + SURFACE_PRESSURE_MAX_ABOVE_PA
        if not lowest <= pressure_pa <= highest:
            log_warn(
                f"Captured surface pressure {pressure_kpa:.3f} kPa is outside the "
                f"plausible {lowest / PASCAL_PER_KILOPASCAL:.0f}-"
                f"{highest / PASCAL_PER_KILOPASCAL:.0f} kPa range, so depth is "
                f"measured against {standard_kpa:.3f} kPa instead. If the ROV was "
                "powered on underwater, restart it at the surface to zero depth."
            )
            return SURFACE_PRESSURE_PA
        log_info(f"Surface pressure captured: {pressure_kpa:.3f} kPa.")
        return pressure_pa

    def _check_achievable_read_rate(self, sensor: PressureDriver) -> None:
        """Warn if the sensor cannot keep up with its read frequency.

        A sensor slower than its interval makes the loop run late and the depth
        derivative filter mistuned, which the depth hold D-term is sensitive to.

        Args:
            sensor: The initialized sensor to time.
        """
        try:
            slowest = measure_slowest_cycle(sensor)
        except Exception as e:
            log_error(f"Could not time {sensor.name} measurements: {e}")
            return
        frequency = sensor.read_frequency
        interval = 1.0 / frequency
        log_info(
            f"{sensor.name} slowest measurement took {slowest * 1000:.1f} ms "
            f"({frequency} Hz needs {interval * 1000:.1f} ms)."
        )
        if slowest > interval:
            log_warn(
                f"{sensor.name} cannot sustain {frequency} Hz. Depth hold will "
                "run slower than its depth derivative filter was tuned for."
            )

    def _schedule_reconnect(self) -> None:
        self._next_reconnect_time = (
            time.monotonic() + PRESSURE_SENSOR_RECONNECT_INTERVAL_S
        )

    def _reconnect_if_due(self) -> bool:
        """Periodically try to bring a disconnected sensor back.

        Returns whether the sensor is healthy again. Only the first failed
        attempt of an outage is logged.
        """
        if time.monotonic() < self._next_reconnect_time:
            return False
        self._schedule_reconnect()
        try:
            sensor = self._open_sensor()
        except Exception as e:
            if not self._reconnect_failure_logged:
                log_warn(
                    "Pressure sensor is unavailable; retrying every "
                    f"{PRESSURE_SENSOR_RECONNECT_INTERVAL_S:.0f} s. Error: {e}"
                )
                self._reconnect_failure_logged = True
            return False
        self._reconnect_failure_logged = False
        self.state.system_health.pressure_sensor_healthy = True
        log_info(f"{sensor.name} pressure sensor reconnected.")
        return True

    def _update_fluid_density(self) -> None:
        """Update the fluid density used for the depth calculation from config."""
        if self.state.rov_config.fluid_type == FluidType.SALTWATER:
            self.fluid_density = DENSITY_SALTWATER
        else:
            self.fluid_density = DENSITY_FRESHWATER
        self.current_fluid_type = self.state.rov_config.fluid_type

    def read_data(self) -> PressureData | None:
        """Read pressure data from the sensor.

        Reads absolute pressure and temperature from the fitted sensor and derives
        depth from the configured fluid density, relative to the surface
        pressure captured at startup. Units are pressure in mbar, temperature
        in °C, and depth in meters.

        Returns:
            PressureData if successful (containing pressure in mbar, temperature
            in °C, depth in m), None otherwise.
        """
        if self.sensor is None:
            return None
        try:
            measurement = self.sensor.measure()
            if measurement is None:
                return None
            pressure_pa = measurement.pressure_kpa * PASCAL_PER_KILOPASCAL
            depth = (pressure_pa - self.surface_pressure_pa) / (
                self.fluid_density * GRAVITY
            )
            return PressureData(
                pressure=measurement.pressure_kpa * MBAR_PER_KILOPASCAL,
                temperature=measurement.temperature_c,
                depth=depth,
            )
        except Exception as e:
            log_error(f"Error reading pressure sensor data: {e}")
            return None

    def _read_and_publish(self, sensor: PressureDriver, depth_rate: DepthRate) -> bool:
        """Take one reading and publish it with its filtered depth rate.

        Args:
            sensor: The open sensor, whose filter time constant applies.
            depth_rate: The depth derivative filter carried between readings.

        Returns:
            Whether a reading was published.
        """
        try:
            data = self.read_data()
        except Exception as e:
            log_error(f"Pressure sensor read_loop error: {e}")
            return False
        if data is None:
            return False
        now = time.perf_counter()
        data.depth_change = depth_rate.update(
            data.depth, now, sensor.depth_derivative_ema_tau
        )
        data.sample_time = now
        self.state.pressure = data
        return True

    def _blocking_read_loop(self) -> None:
        """Pressure sensor read loop running in a dedicated background thread.

        Runs entirely outside the asyncio event loop so the read rate is not
        affected by event-loop callback latency. State writes are safe without
        a lock because CPython's GIL makes single object-reference assignments atomic.
        """
        failure_count = 0
        next_tick: float | None = None
        depth_rate = DepthRate()
        self._schedule_reconnect()
        while True:
            if self.state.rov_config.fluid_type != self.current_fluid_type:
                self._update_fluid_density()
            if (
                not self.state.system_health.pressure_sensor_healthy
                and not self._reconnect_if_due()
            ):
                time.sleep(1)
                next_tick = None
                continue
            sensor = self.sensor
            if sensor is None:
                # Health is only ever set once a sensor has opened.
                self.state.system_health.pressure_sensor_healthy = False
                continue
            # Each model has its own rate and filter, and a reconnect may find
            # a different one, so both follow whichever sensor is open now.
            interval = 1.0 / sensor.read_frequency
            if next_tick is None:
                next_tick = time.perf_counter() + interval
            if self._read_and_publish(sensor, depth_rate):
                failure_count = 0
            else:
                failure_count += 1
            if failure_count >= SYSTEM_FAILURE_THRESHOLD:
                self.state.system_health.pressure_sensor_healthy = False
                failure_count = 0
                depth_rate.reset()
                self._schedule_reconnect()
                log_error(
                    "Pressure sensor failed 3 times, disabling pressure sensor until "
                    "it reconnects"
                )
            sleep_time = next_tick - time.perf_counter()
            if sleep_time > 0:
                time.sleep(sleep_time)
            next_tick += interval
            now = time.perf_counter()
            if next_tick < now:
                next_tick = now + interval

    async def read_loop(self) -> None:
        """Run the pressure sensor read loop in a dedicated background thread."""
        await asyncio.to_thread(self._blocking_read_loop)

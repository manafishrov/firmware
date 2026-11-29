"""This script tests that the fitted pressure sensor is working correctly by reading and printing pressure, temperature, and depth data."""

import logging
import time

from rov_firmware.constants import (
    DENSITY_FRESHWATER,
    GRAVITY,
    PASCAL_PER_KILOPASCAL,
    SURFACE_PRESSURE_CAPTURE_SAMPLES,
)
from rov_firmware.sensors.pressure import (
    create_pressure_drivers,
    open_pressure_driver,
)
from rov_firmware.sensors.pressure_driver import PressureDriver, measure_average
from rov_firmware.sensors.smp2000 import Smp2000


READ_INTERVAL_SECONDS = 0.1
TIMING_PROBE_SAMPLES = 5


def slowest_cycle(sensor: PressureDriver) -> float:
    """Time a few measurements, stopping at the first that fails.

    Args:
        sensor: The opened sensor to time.

    Returns:
        The slowest measurement observed, in seconds.
    """
    slowest = 0.0
    for _ in range(TIMING_PROBE_SAMPLES):
        started = time.perf_counter()
        measurement = sensor.measure()
        slowest = max(slowest, time.perf_counter() - started)
        if measurement is None:
            break
    return slowest


def main() -> None:
    """Run the pressure sensor test script."""
    logger = logging.getLogger(__name__)

    try:
        sensor = open_pressure_driver(create_pressure_drivers())
    except Exception as e:
        logger.error(f"Failed to initialize pressure sensor: {e}")
        return

    logger.info(f"Detected {sensor.name} ({sensor.read_frequency} Hz in firmware)")
    smp2000 = sensor if isinstance(sensor, Smp2000) else None
    if smp2000 is not None:
        frame = smp2000.read_frame()
        logger.info(f"Status field: {frame.status} (0 = valid, 1 = stale, 3 = fault)")
        logger.info(f"Raw pressure counts: {frame.pressure_counts}")
        cal = smp2000.calibration
        logger.info(
            f"Calibrated for {cal.pressure_min_kpa:.0f}-{cal.pressure_max_kpa:.0f} kPa "
            f"across counts {cal.span_min_counts}-{cal.span_max_counts}"
        )
    interval_ms = 1000 / sensor.read_frequency
    logger.info(
        f"Slowest cycle: {slowest_cycle(sensor) * 1000:.1f} ms "
        f"(firmware allows {interval_ms:.1f} ms)"
    )

    try:
        # Zero depth at the pressure where the tool starts, as the firmware does.
        surface_kpa = measure_average(sensor, SURFACE_PRESSURE_CAPTURE_SAMPLES)
        if surface_kpa is None:
            logger.error("Could not capture a surface reference pressure")
            return
        logger.info(f"Surface reference: {surface_kpa:.3f} kPa")

        while True:
            measurement = sensor.measure()
            if measurement is None:
                logger.error("Sensor did not return a measurement")
                break
            depth = (
                (measurement.pressure_kpa - surface_kpa) * PASCAL_PER_KILOPASCAL
            ) / (DENSITY_FRESHWATER * GRAVITY)
            # Repeated SMP2000 reads return the last completed conversion, so
            # this is the frame behind the measurement above.
            counts = (
                f"Counts: {smp2000.read_frame().pressure_counts:8d}  "
                if smp2000 is not None
                else ""
            )
            logger.info(
                f"{counts}"
                f"Pressure: {measurement.pressure_kpa:8.3f} kPa  "
                f"Temperature: {measurement.temperature_c:6.2f} °C  "
                f"Depth: {depth:7.3f} m (freshwater)"
            )
            time.sleep(READ_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        if smp2000 is not None:
            smp2000.close()

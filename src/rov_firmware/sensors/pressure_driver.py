"""What the ROV needs from a pressure sensor driver.

The ROV supports more than one pressure sensor model and uses whichever one is
fitted. Each driver reports absolute pressure and temperature, and declares how
fast it can be read and how much its depth derivative needs filtering at that
rate. Depth, fluid density and health reporting stay with the caller.
"""

import time
from typing import Final, NamedTuple, Protocol


TIMING_PROBE_SAMPLES: Final = 5


class PressureMeasurement(NamedTuple):
    """A converted pressure and temperature sample."""

    pressure_kpa: float
    temperature_c: float


class PressureDriver(Protocol):
    """A pressure sensor the ROV can read."""

    name: str
    read_frequency: int
    depth_derivative_ema_tau: float

    def open(self) -> None:
        """Open the sensor, or reopen it after an outage.

        Raises:
            Exception: If the sensor does not respond.
        """
        ...

    def measure(self) -> PressureMeasurement | None:
        """Take one measurement, or return None if the sensor produced none."""
        ...


def measure_average(driver: PressureDriver, samples: int) -> float | None:
    """Average the pressure over several measurements.

    Stops at the first measurement that fails, so a misbehaving sensor cannot
    hold up the caller for every remaining sample.

    Args:
        driver: The opened sensor to read.
        samples: How many measurements to take.

    Returns:
        Mean pressure in kilopascal, or None if a measurement failed.
    """
    total = 0.0
    for _ in range(samples):
        measurement = driver.measure()
        if measurement is None:
            return None
        total += measurement.pressure_kpa
    return total / samples


def measure_slowest_cycle(
    driver: PressureDriver, samples: int = TIMING_PROBE_SAMPLES
) -> float:
    """Time a few complete measurement cycles.

    Args:
        driver: The opened sensor to time.
        samples: How many measurement cycles to time.

    Returns:
        The slowest cycle observed, in seconds. A cycle that fails ends the
        probe, since it already shows the sensor cannot keep up.
    """
    slowest = 0.0
    for _ in range(samples):
        started = time.perf_counter()
        measurement = driver.measure()
        slowest = max(slowest, time.perf_counter() - started)
        if measurement is None:
            break
    return slowest

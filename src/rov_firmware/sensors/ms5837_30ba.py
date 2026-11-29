"""Blue Robotics MS5837-30BA pressure sensor, the ROV's original depth sensor."""

from ms5837 import MS5837_30BA, UNITS_kPa

from .pressure_driver import PressureMeasurement


class Ms5837:
    """MS5837-30BA on I2C bus 1, adapted to the ROV's pressure driver interface."""

    name: str = "MS5837"
    # A full OSR 8192 read converts pressure and temperature in turn, which the
    # 15 Hz loop has always allowed for. The derivative filter is the value
    # depth hold was tuned with on this sensor.
    read_frequency: int = 15
    depth_derivative_ema_tau: float = 0.03

    def __init__(self) -> None:
        """Initialize the driver without touching the bus."""
        self._sensor: MS5837_30BA | None = None

    def open(self) -> None:
        """Reset the sensor and reload its calibration PROM.

        Reuses the library's I2C bus once it is open, so probing for a missing
        sensor every reconnect interval does not leak bus handles. The library
        swallows a failed bus open and keeps no bus, so an instance without
        one is replaced on the next attempt.

        Raises:
            OSError: If the sensor does not return valid calibration data.
        """
        if self._sensor is None or self._sensor._bus is None:
            self._sensor = MS5837_30BA()
        if not self._sensor.init():
            message = "MS5837 did not respond with valid calibration data"
            raise OSError(message)

    def measure(self) -> PressureMeasurement | None:
        """Take one pressure and temperature measurement.

        Returns:
            The converted sample, or None if the sensor is not open or the read
            failed.
        """
        if self._sensor is None or not self._sensor.read():
            return None
        return PressureMeasurement(
            pressure_kpa=self._sensor.pressure(UNITS_kPa),
            temperature_c=self._sensor.temperature(),
        )

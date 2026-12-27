"""ROV status data models for the ROV firmware."""

from .base import CamelCaseModel
from .system import DeviceInfo, EscFirmwareUpdate, SystemHealth


class RovStatus(CamelCaseModel):
    """Model for ROV status."""

    auto_stabilization: bool
    depth_hold: bool
    battery_percentage: int | None
    current_draw: float | None
    pi_undervoltage: bool
    thruster_control_ready: bool
    thruster_protocol_state: str
    thruster_protocol_error: str | None
    health: SystemHealth
    device_info: DeviceInfo
    esc_firmware_update: EscFirmwareUpdate

"""WebSocket message types for the ROV firmware."""

from enum import StrEnum


class MessageType(StrEnum):
    """Enum for WebSocket message types."""

    GET_CONFIG = "getConfig"
    SET_CONFIG = "setConfig"
    IMPORT_CONFIG = "importConfig"
    CONFIG = "config"
    CONFIRM_CONFIG = "confirmConfig"
    START_THRUSTER_TEST = "startThrusterTest"
    CANCEL_THRUSTER_TEST = "cancelThrusterTest"
    SHOW_TOAST = "showToast"
    LOG_MESSAGE = "logMessage"
    STATUS_UPDATE = "statusUpdate"
    TELEMETRY = "telemetry"
    FLASH_MCU_FIRMWARE = "flashMcuFirmware"
    FLASH_ESC_FIRMWARE = "flashEscFirmware"
    FLASH_ESCS = "flashEscs"
    SCAN_ESCS = "scanEscs"
    ESC_SCAN = "escScan"

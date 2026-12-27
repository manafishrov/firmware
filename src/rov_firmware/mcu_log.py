"""Pico log packets shared by the normal serial reader and ESC updater."""

from .constants import LOG_LEVEL_ERROR, LOG_LEVEL_WARN, LOG_PACKET_HEADER_SIZE
from .log import log_error, log_info, log_warn
from .models.log import LogOrigin


def consume_mcu_log(buffer: bytearray, start: int) -> int | None:
    """Consume a log starting at its marker, or wait for a complete packet."""
    header_end = start + LOG_PACKET_HEADER_SIZE
    if len(buffer) < header_end:
        return None
    end = header_end + buffer[start + 2] + 1
    if len(buffer) < end:
        return None
    checksum = 0
    for byte in buffer[start:end]:
        checksum ^= byte
    if checksum:
        return end
    message = buffer[header_end : end - 1].decode("utf-8", errors="replace")
    level = buffer[start + 1]
    emit = {LOG_LEVEL_WARN: log_warn, LOG_LEVEL_ERROR: log_error}.get(level, log_info)
    emit(message, origin=LogOrigin.MCU)
    return end

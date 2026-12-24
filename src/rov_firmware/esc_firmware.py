"""Manual ESC firmware updates through the thruster MCU."""

import asyncio
from collections.abc import Callable, Iterable
import contextlib
from enum import IntEnum
from pathlib import Path
import re
import struct
import time
import zlib

from .constants import (
    ESC_FIRMWARE_APPLICATION_ADDRESS,
    ESC_FIRMWARE_EEPROM_ADDRESS,
    ESC_FIRMWARE_FLASH_TOAST_ID,
    ESC_FIRMWARE_IMAGE_SIZE,
    ESC_FIRMWARE_TARGET_F421_PB4_32K,
    ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE,
    ESC_FIRMWARE_USB_CONTROL_START_BYTE,
    ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
    ESC_FIRMWARE_USB_DATA_START_BYTE,
    ESC_FIRMWARE_USB_STATUS_PACKET_SIZE,
    ESC_FIRMWARE_USB_STATUS_START_BYTE,
    LOG_PACKET_START_BYTE,
    NUM_MOTORS,
)
from .diagnostics import log_diagnostic
from .esc_recovery import (
    clear_recovery_required,
    failed_esc_slots,
    mark_recovery_required,
)
from .log import log_error, log_info, log_warn
from .mcu_log import consume_mcu_log
from .models.config import ThrusterProtocol
from .models.system import EscFirmwareUpdateStage
from .models.toast import ToastContent
from .motor_safety import disruptive_motor_operation_blocker
from .rov_state import RovState
from .serial import SerialManager
from .toast import toast_error, toast_loading, toast_success, toast_warn
from .version import is_valid_semver, semver_sort_key


_TARGET_NAME = b"SKYSTARS_AM60_V2_F421"
_RELEASE_MAGIC = b"MANAESC1:"
_ALL_ESCS = 0xFF
_STATUS_TIMEOUT_S = 8.0
_UPLOAD_ACK_TIMEOUT_S = 2.0
_UPLOAD_RETRY_ATTEMPTS = 3
_DISARM_SETTLE_S = 0.25
_TELEMETRY_CONFIRMATION_TIMEOUT_S = 15.0
_HEX_RECORD_OVERHEAD = 5
_HEX_DATA = 0
_HEX_EOF = 1
_HEX_EXTENDED_LINEAR_ADDRESS = 4
_HEX_START_LINEAR_ADDRESS = 5
_HEX_EXTENDED_ADDRESS_SIZE = 2
_HEX_START_ADDRESS_SIZE = 4
_SRAM_START = 0x20000000
_SRAM_END = 0x20010000


class _Command(IntEnum):
    BEGIN = 1
    COMMIT = 2
    ABORT = 3
    RECOVER_BEGIN = 4
    QUERY_OFFSET = 5


class _Status(IntEnum):
    READY = 1
    RECEIVED = 2
    ENTERING_BOOTLOADER = 3
    MOTOR_BEGIN = 4
    MOTOR_DONE = 5
    COMPLETE = 6
    FAILED = 7
    ABORTED = 8
    RECOVERY_REQUIRED = 9
    MOTOR_SKIPPED = 10


class _Error(IntEnum):
    NONE = 0
    BAD_PACKET = 1
    NOT_DSHOT = 2
    THRUSTERS_ACTIVE = 3
    INVALID_IMAGE = 4
    BAD_SEQUENCE = 5
    IMAGE_CRC = 6
    BOOTLOADER_CONNECT = 7
    WRONG_TARGET = 8
    PROGRAM = 9
    VERIFY = 10
    WRONG_BOARD = 11


_ERROR_MESSAGES = {
    _Error.BAD_PACKET: "the Pico received a damaged updater packet",
    _Error.NOT_DSHOT: "DShot is not configured and ready",
    _Error.THRUSTERS_ACTIVE: "the thrusters are not neutral",
    _Error.INVALID_IMAGE: "the firmware image is invalid or targets different hardware",
    _Error.BAD_SEQUENCE: "the firmware upload arrived out of order",
    _Error.IMAGE_CRC: "the uploaded image failed its checksum",
    _Error.BOOTLOADER_CONNECT: "the ESC bootloader did not respond",
    _Error.WRONG_TARGET: "the connected ESC is not the supported F421/PB4 target",
    _Error.PROGRAM: "writing flash failed; the ESCs remain stopped for a safe retry",
    _Error.VERIFY: "flash verification failed; the ESCs remain stopped for a safe retry",
    _Error.WRONG_BOARD: "it is not the board this firmware is for, or did not say which board it is",
}


class EscFirmwareUpdateError(RuntimeError):
    """Raised when an ESC firmware image or update transaction is invalid."""


class _PicoStatusTimeoutError(EscFirmwareUpdateError):
    """Raised when the Pico does not acknowledge an updater packet in time."""


class _PostCommitFailureError(EscFirmwareUpdateError):
    """Updater failure with an explicit Pico recovery-state result."""

    def __init__(
        self, message: str, *, recovery_required: bool, failed_slot: int | None = None
    ) -> None:
        super().__init__(message)
        self.recovery_required = recovery_required
        self.failed_slot = failed_slot


type _UploadTransport = tuple[
    asyncio.StreamReader,
    asyncio.StreamWriter,
    bytearray,
]
type _ExpectedUploadAck = tuple[_Status, int, int, int | None]


def resolve_esc_firmware() -> tuple[Path, str] | None:
    """Return the newest bundled ESC firmware image and its SemVer."""
    firmware_dir = Path.home() / "esc-firmware"
    candidates: list[tuple[Path, str]] = []
    for path in firmware_dir.glob("esc-v*.*"):
        match = re.fullmatch(r"esc-v(.+)\.(?:bin|hex)", path.name)
        if match is not None and is_valid_esc_firmware_version(match.group(1)):
            candidates.append((path, match.group(1)))
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda candidate: (
            semver_sort_key(candidate[1]),
            candidate[0].suffix == ".bin",
        ),
    )


def is_valid_esc_firmware_version(version: str) -> bool:
    """Return whether a reported ESC release string is valid SemVer."""
    return is_valid_semver(version)


def _toast_esc_flash_error(error: str) -> None:
    toast_error(
        identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
        content=ToastContent(
            message_key="toasts_esc_flash_failed",
            description_key="toasts_esc_flash_failed_description",
            description_args={"error": error},
        ),
        action=None,
    )


def _toast_esc_flash_progress(percent: int, motor: int | None) -> None:
    toast_loading(
        identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
        content=ToastContent(
            message_key="toasts_esc_flash_in_progress",
            message_args={"percent": percent},
            description_key=(
                "toasts_esc_flash_uploading"
                if motor is None
                else "toasts_esc_flash_motor_progress"
            ),
            description_args=(
                None if motor is None else {"esc": motor + 1, "total": NUM_MOTORS}
            ),
        ),
        action=None,
    )


class _EscFlashProgress:
    """Publish live update state and deduplicated toast progress."""

    def __init__(self, state: RovState, show_toasts: bool) -> None:
        self._state = state
        self._show_toasts = show_toasts
        self._last_percent = -1
        self._last_motor: int | None = None

    def __call__(self, percent: int, motor: int | None) -> None:
        if percent == self._last_percent and motor == self._last_motor:
            return
        self._last_percent = percent
        self._last_motor = motor
        update = self._state.esc_firmware_update
        update.progress = percent
        update.current_esc = None if motor is None else motor + 1
        update.stage = (
            EscFirmwareUpdateStage.UPLOADING
            if motor is None
            else EscFirmwareUpdateStage.PROGRAMMING
        )
        if self._show_toasts:
            _toast_esc_flash_progress(percent, motor)


def _notify_esc_flash_error(show_toasts: bool, error: str) -> None:
    if show_toasts:
        _toast_esc_flash_error(error)


def _format_updater_failure(motor: int, error: int) -> str:
    if motor == _ALL_ESCS and error == _Error.BOOTLOADER_CONNECT:
        return "No ESC bootloader responded, so there was no ESC to flash"
    scope = "ESC firmware updater" if motor == _ALL_ESCS else f"ESC {motor + 1}"
    try:
        updater_error = _Error(error)
    except ValueError:
        return f"{scope} failed with unknown error {error}"
    detail = _ERROR_MESSAGES.get(
        updater_error, "the updater reported an unspecified failure"
    )
    return f"{scope} failed because {detail}"


def set_esc_firmware_recovery_required(
    state: RovState, target_version: str | None, *, failed_slot: int | None = None
) -> None:
    """Persist and expose the ESC bank's recovery-only state."""
    expected = tuple(
        index
        for index, version in enumerate(state.device_info.esc_firmware_versions)
        if version is not None
    )
    mark_recovery_required(target_version, failed_slot=failed_slot, expected=expected)
    state.esc_firmware_recovery_required = True
    state.esc_firmware_update.recovery_required = True
    state.system_status.thruster_control_ready = False


def clear_esc_firmware_recovery_required(state: RovState) -> None:
    """Clear recovery state after a verified success or pre-write failure."""
    clear_recovery_required()
    state.esc_firmware_recovery_required = False
    state.esc_firmware_update.recovery_required = False


def _decode_hex_record(line: str, line_number: int) -> tuple[int, int, int, bytes]:
    if not line.startswith(":"):
        msg = f"ESC firmware Intel HEX has an invalid record on line {line_number}"
        raise EscFirmwareUpdateError(msg)
    try:
        record = bytes.fromhex(line[1:])
    except ValueError as error:
        msg = f"ESC firmware Intel HEX contains non-hex data on line {line_number}"
        raise EscFirmwareUpdateError(msg) from error
    if (
        len(record) < _HEX_RECORD_OVERHEAD
        or len(record) != record[0] + _HEX_RECORD_OVERHEAD
        or sum(record) & 0xFF
    ):
        msg = f"ESC firmware Intel HEX checksum/length failed on line {line_number}"
        raise EscFirmwareUpdateError(msg)
    length = record[0]
    address = (record[1] << 8) | record[2]
    return length, address, record[3], record[4 : 4 + length]


def _store_hex_data(
    buffers: tuple[bytearray, bytearray],
    upper_address: int,
    address: int,
    data: bytes,
    line_number: int,
) -> None:
    image, written = buffers
    absolute_address = upper_address + address
    end_address = absolute_address + len(data)
    if (
        absolute_address < ESC_FIRMWARE_APPLICATION_ADDRESS
        or end_address > ESC_FIRMWARE_EEPROM_ADDRESS
    ):
        msg = f"ESC firmware image writes outside the application region on line {line_number}"
        raise EscFirmwareUpdateError(msg)
    offset = absolute_address - ESC_FIRMWARE_APPLICATION_ADDRESS
    if any(written[offset : offset + len(data)]):
        msg = f"ESC firmware Intel HEX overlaps data on line {line_number}"
        raise EscFirmwareUpdateError(msg)
    image[offset : offset + len(data)] = data
    written[offset : offset + len(data)] = b"\x01" * len(data)


def _validate_hex_control_record(
    length: int, address: int, expected_length: int, name: str, line_number: int
) -> None:
    if length != expected_length or address != 0:
        msg = f"ESC firmware Intel HEX has an invalid {name} on line {line_number}"
        raise EscFirmwareUpdateError(msg)


def _parse_intel_hex(path: Path) -> bytes:
    image = bytearray([0xFF]) * ESC_FIRMWARE_IMAGE_SIZE
    written = bytearray(ESC_FIRMWARE_IMAGE_SIZE)
    buffers = (image, written)
    upper_address = 0
    eof_seen = False

    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except OSError as error:
        msg = f"Could not read ESC firmware image: {error}"
        raise EscFirmwareUpdateError(msg) from error

    for line_number, line in enumerate(lines, start=1):
        if eof_seen:
            msg = f"ESC firmware Intel HEX has data after EOF on line {line_number}"
            raise EscFirmwareUpdateError(msg)
        length, address, record_type, data = _decode_hex_record(line, line_number)
        if record_type == _HEX_DATA:
            _store_hex_data(buffers, upper_address, address, data, line_number)
        elif record_type == _HEX_EOF:
            _validate_hex_control_record(length, address, 0, "EOF", line_number)
            eof_seen = True
        elif record_type == _HEX_EXTENDED_LINEAR_ADDRESS:
            _validate_hex_control_record(
                length,
                address,
                _HEX_EXTENDED_ADDRESS_SIZE,
                "linear address",
                line_number,
            )
            upper_address = int.from_bytes(data, "big") << 16
        elif record_type == _HEX_START_LINEAR_ADDRESS:
            _validate_hex_control_record(
                length,
                address,
                _HEX_START_ADDRESS_SIZE,
                "start address",
                line_number,
            )
        else:
            msg = f"ESC firmware Intel HEX uses unsupported record type {record_type}"
            raise EscFirmwareUpdateError(msg)

    if not eof_seen:
        msg = "ESC firmware Intel HEX is missing its EOF record"
        raise EscFirmwareUpdateError(msg)
    return bytes(image)


def _validate_embedded_release_version(image: bytes, path: Path) -> None:
    metadata_start = image.find(_RELEASE_MAGIC)
    if metadata_start < 0:
        msg = "ESC firmware image does not contain Manafish release metadata"
        raise EscFirmwareUpdateError(msg)
    version_start = metadata_start + len(_RELEASE_MAGIC)
    version_end = image.find(b"\0", version_start, version_start + 32)
    if version_end < 0:
        msg = "ESC firmware image has invalid Manafish release metadata"
        raise EscFirmwareUpdateError(msg)
    try:
        embedded_version = image[version_start:version_end].decode("ascii")
    except UnicodeDecodeError as error:
        msg = "ESC firmware image has non-ASCII release metadata"
        raise EscFirmwareUpdateError(msg) from error
    if not is_valid_esc_firmware_version(embedded_version):
        msg = "ESC firmware image has an invalid embedded release version"
        raise EscFirmwareUpdateError(msg)
    name_match = re.fullmatch(r"esc-v(.+)\.(?:bin|hex)", path.name)
    if name_match is None or name_match.group(1) != embedded_version:
        msg = (
            f"ESC firmware filename version does not match embedded {embedded_version}"
        )
        raise EscFirmwareUpdateError(msg)


def load_esc_firmware_image(path: Path) -> bytes:
    """Load and strictly validate the Manafish F421 application image."""
    try:
        image = _parse_intel_hex(path) if path.suffix == ".hex" else path.read_bytes()
    except OSError as error:
        msg = f"Could not read ESC firmware image: {error}"
        raise EscFirmwareUpdateError(msg) from error

    if len(image) != ESC_FIRMWARE_IMAGE_SIZE:
        msg = f"ESC firmware image is {len(image)} bytes; expected {ESC_FIRMWARE_IMAGE_SIZE}"
        raise EscFirmwareUpdateError(msg)
    stack_pointer, reset_handler = struct.unpack_from("<II", image)
    if not _SRAM_START <= stack_pointer <= _SRAM_END:
        msg = "ESC firmware image has an invalid initial stack pointer"
        raise EscFirmwareUpdateError(msg)
    if (
        not ESC_FIRMWARE_APPLICATION_ADDRESS
        <= reset_handler
        < ESC_FIRMWARE_EEPROM_ADDRESS
        or reset_handler & 1 == 0
    ):
        msg = "ESC firmware image has an invalid reset handler"
        raise EscFirmwareUpdateError(msg)
    if not image[-32:].startswith(_TARGET_NAME):
        msg = "ESC firmware image is not for SKYSTARS_AM60_V2_F421"
        raise EscFirmwareUpdateError(msg)
    _validate_embedded_release_version(image, path)
    return image


def _checksum(data: bytes | bytearray) -> int:
    checksum = 0
    for value in data:
        checksum ^= value
    return checksum


def _control_packet(
    command: _Command, transaction_id: int, image: bytes | None = None
) -> bytes:
    if command in (_Command.BEGIN, _Command.RECOVER_BEGIN):
        if image is None:
            msg = "BEGIN requires an ESC firmware image"
            raise ValueError(msg)
        packet = bytearray(
            struct.pack(
                "<BBBHIBB",
                ESC_FIRMWARE_USB_CONTROL_START_BYTE,
                command,
                transaction_id,
                len(image),
                zlib.crc32(image),
                ESC_FIRMWARE_TARGET_F421_PB4_32K,
                0,
            )
        )
    else:
        packet = bytearray(ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE - 1)
        packet[0] = ESC_FIRMWARE_USB_CONTROL_START_BYTE
        packet[1] = command
        packet[2] = transaction_id
    if len(packet) != ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE - 1:
        msg = "ESC firmware control packet layout does not match its configured size"
        raise EscFirmwareUpdateError(msg)
    packet.append(_checksum(packet))
    return bytes(packet)


def _data_packet(
    image: bytes, transaction_id: int, sequence: int, offset: int
) -> tuple[bytes, int]:
    chunk = image[offset : offset + ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE]
    packet = bytearray(
        struct.pack(
            "<BBHHB",
            ESC_FIRMWARE_USB_DATA_START_BYTE,
            transaction_id,
            sequence,
            offset,
            len(chunk),
        )
    )
    packet.extend(chunk.ljust(ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE, b"\0"))
    packet.append(_checksum(packet))
    return bytes(packet), offset + len(chunk)


async def _write_packet(writer: asyncio.StreamWriter, packet: bytes) -> None:
    control = packet[0] == ESC_FIRMWARE_USB_CONTROL_START_BYTE
    if control:
        log_diagnostic(
            "esc_control_attempt",
            command=_Command(packet[1]).name,
            transaction=packet[2],
        )
    writer.write(packet)
    try:
        async with asyncio.timeout(_UPLOAD_ACK_TIMEOUT_S):
            await writer.drain()
    except TimeoutError as error:
        msg = "Timed out writing to the Pico ESC firmware updater"
        raise EscFirmwareUpdateError(msg) from error
    if control:
        log_diagnostic(
            "esc_control_written",
            command=_Command(packet[1]).name,
            transaction=packet[2],
        )


def _find_status(buffer: bytearray) -> int:
    # The flasher owns the serial port. Preserve the Pico's per-attempt
    # diagnostics, including log packets split across USB reads.
    while True:
        status = buffer.find(ESC_FIRMWARE_USB_STATUS_START_BYTE)
        log = buffer.find(LOG_PACKET_START_BYTE)
        if log < 0 or 0 <= status < log:
            return status
        # Never let a damaged log length consume a subsequent status.
        end = consume_mcu_log(buffer if status < 0 else buffer[:status], log)
        if end is None:
            if status >= 0:
                return status
            del buffer[:log]
            return -1
        del buffer[:end]


async def _read_status(
    reader: asyncio.StreamReader,
    read_buffer: bytearray,
    *,
    timeout: float = _STATUS_TIMEOUT_S,
) -> tuple[_Status, int, int, int, int, int]:
    deadline = time.monotonic() + timeout
    invalid_packets = 0
    last_invalid_hex: str | None = None
    while True:
        start = _find_status(read_buffer)
        if (
            start >= 0
            and len(read_buffer) >= start + ESC_FIRMWARE_USB_STATUS_PACKET_SIZE
        ):
            packet = read_buffer[start : start + ESC_FIRMWARE_USB_STATUS_PACKET_SIZE]
            if _checksum(packet[:-1]) != packet[-1]:
                invalid_packets += 1
                last_invalid_hex = packet[:32].hex()
                del read_buffer[: start + 1]
                continue
            try:
                status = _Status(packet[1])
            except ValueError:
                invalid_packets += 1
                last_invalid_hex = packet[:32].hex()
                del read_buffer[: start + 1]
                continue
            del read_buffer[: start + ESC_FIRMWARE_USB_STATUS_PACKET_SIZE]
            value = struct.unpack_from("<I", packet, 4)[0]
            sequence = struct.unpack_from("<H", packet, 9)[0]
            return status, packet[2], packet[3], value, packet[8], sequence
        if start > 0:
            del read_buffer[:start]
        elif start < 0 and LOG_PACKET_START_BYTE not in read_buffer:
            read_buffer.clear()

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log_diagnostic(
                "esc_status_timeout",
                invalid_packets=invalid_packets,
                last_invalid_hex=last_invalid_hex,
                buffered_bytes=len(read_buffer),
                buffer_tail_hex=read_buffer[-32:].hex(),
            )
            msg = "Timed out waiting for the Pico ESC firmware updater"
            raise _PicoStatusTimeoutError(msg)
        try:
            data = await asyncio.wait_for(reader.read(128), timeout=remaining)
        except TimeoutError as error:
            log_diagnostic(
                "esc_status_timeout",
                invalid_packets=invalid_packets,
                last_invalid_hex=last_invalid_hex,
                buffered_bytes=len(read_buffer),
                buffer_tail_hex=read_buffer[-32:].hex(),
            )
            msg = "Timed out waiting for the Pico ESC firmware updater"
            raise _PicoStatusTimeoutError(msg) from error
        if not data:
            msg = "MCU serial stream closed during ESC firmware update"
            raise EscFirmwareUpdateError(msg)
        read_buffer.extend(data)


async def _expect_status(  # noqa: PLR0913 - wire status policy is explicit at each call
    reader: asyncio.StreamReader,
    read_buffer: bytearray,
    expected: _Status,
    expected_value: int | None = None,
    expected_transaction: int | None = None,
    expected_sequence: int | None = None,
    *,
    timeout: float = _STATUS_TIMEOUT_S,
    ignore_recovery_notice: bool = False,
) -> tuple[int, int]:
    while True:
        status, motor, error, value, transaction_id, sequence = await _read_status(
            reader, read_buffer, timeout=timeout
        )
        if expected_transaction is not None and transaction_id != expected_transaction:
            continue
        if status == _Status.ABORTED:
            # A best-effort abort from the previous attempt can still be in
            # the serial stream when the user starts a recovery retry.
            continue
        if status == _Status.RECOVERY_REQUIRED:
            if ignore_recovery_notice:
                # A recovery notice sent in response to an earlier runtime-
                # config packet can still precede RECOVER_BEGIN's READY.
                continue
            msg = "The Pico reports that ESC firmware recovery is required. Retry the update"
            raise _PostCommitFailureError(
                msg,
                recovery_required=True,
            )
        if status == _Status.FAILED:
            raise EscFirmwareUpdateError(_format_updater_failure(motor, error))
        if (
            status == expected
            and (expected_value is None or value == expected_value)
            and (expected_sequence is None or sequence == expected_sequence)
        ):
            return motor, value
        if (
            status == _Status.RECEIVED
            and expected == _Status.RECEIVED
            and expected_value is not None
            and value < expected_value
        ):
            # A delayed acknowledgement from an earlier retry can remain in
            # the stream. Ignore it and wait for the current cumulative
            # offset instead of failing the whole upload.
            continue
        msg = f"Unexpected Pico ESC firmware status {status.name} (value {value})"
        raise EscFirmwareUpdateError(msg)


async def _write_with_ack_retry(
    transport: _UploadTransport,
    packet: bytes,
    expected_ack: _ExpectedUploadAck,
    *,
    uploaded_bytes: int,
    ignore_recovery_notice: bool = False,
) -> None:
    reader, writer, read_buffer = transport
    expected, expected_value, transaction_id, expected_sequence = expected_ack
    for attempt in range(1, _UPLOAD_RETRY_ATTEMPTS + 1):
        await _write_packet(writer, packet)
        try:
            await _expect_status(
                reader,
                read_buffer,
                expected,
                expected_value,
                transaction_id,
                expected_sequence,
                timeout=_UPLOAD_ACK_TIMEOUT_S,
                ignore_recovery_notice=ignore_recovery_notice,
            )
            return
        except _PicoStatusTimeoutError:
            log_diagnostic(
                "esc_upload_retry",
                transaction=transaction_id,
                sequence=expected_sequence,
                last_acknowledged_bytes=uploaded_bytes,
                expected_bytes=expected_value,
                attempt=attempt,
            )
            await _write_packet(
                writer, _control_packet(_Command.QUERY_OFFSET, transaction_id)
            )
            try:
                _, current_offset = await _expect_status(
                    reader,
                    read_buffer,
                    _Status.RECEIVED,
                    expected_transaction=transaction_id,
                    timeout=_UPLOAD_ACK_TIMEOUT_S,
                )
                log_diagnostic(
                    "esc_query_offset",
                    transaction=transaction_id,
                    received_bytes=current_offset,
                    expected_bytes=expected_value,
                )
                if current_offset == expected_value:
                    return
            except _PicoStatusTimeoutError:
                pass
            if attempt < _UPLOAD_RETRY_ATTEMPTS:
                log_warn(
                    "Pico ESC firmware upload acknowledgement timed out at "
                    f"byte {uploaded_bytes}; retrying ({attempt + 1}/"
                    f"{_UPLOAD_RETRY_ATTEMPTS})."
                )
                continue
            msg = (
                "Upload to the Pico timed out at "
                f"{uploaded_bytes} bytes after {_UPLOAD_RETRY_ATTEMPTS} attempts. "
                "No ESC was modified."
            )
            raise EscFirmwareUpdateError(msg) from None


async def _upload_image(  # noqa: PLR0913 - transport and update policy are separate inputs
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    image: bytes,
    read_buffer: bytearray,
    progress: Callable[[int, int | None], None] | None = None,
    *,
    transaction_id: int,
    recovery: bool = False,
) -> None:
    transport = (reader, writer, read_buffer)
    log_diagnostic(
        "esc_upload_begin",
        transaction=transaction_id,
        image_bytes=len(image),
        image_crc32=f"{zlib.crc32(image):08x}",
        recovery=recovery,
        commit_sent=False,
    )
    await _write_with_ack_retry(
        transport,
        _control_packet(
            _Command.RECOVER_BEGIN if recovery else _Command.BEGIN,
            transaction_id,
            image,
        ),
        (_Status.READY, len(image), transaction_id, 0),
        uploaded_bytes=0,
        ignore_recovery_notice=recovery,
    )

    for sequence, offset in enumerate(
        range(0, len(image), ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE), start=1
    ):
        packet, received = _data_packet(image, transaction_id, sequence, offset)
        await _write_with_ack_retry(
            transport,
            packet,
            (_Status.RECEIVED, received, transaction_id, sequence),
            uploaded_bytes=offset,
        )
        if sequence in (1, 10) or sequence % 64 == 0 or received == len(image):
            log_diagnostic(
                "esc_upload_ack",
                transaction=transaction_id,
                sequence=sequence,
                acknowledged_bytes=received,
                commit_sent=False,
            )
        if progress is not None:
            progress(max(1, received * 10 // len(image)), None)


def _precommit_error(error: Exception) -> EscFirmwareUpdateError:
    message = str(error).rstrip(". ")
    if "No ESC was modified" not in message:
        message = f"{message}. No ESC was modified"
    return EscFirmwareUpdateError(f"{message}.")


async def _flash_all_escs(
    reader: asyncio.StreamReader,
    read_buffer: bytearray,
    image_size: int,
    progress: Callable[[int, int | None], None] | None = None,
    *,
    transaction_id: int,
) -> frozenset[int]:
    """Program the bank and return the zero-based slots the Pico skipped."""
    skipped: set[int] = set()
    verified: set[int] = set()
    while True:
        status_packet = await _read_status(reader, read_buffer)
        if status_packet[4] != transaction_id:
            continue
        status, motor, error, value, _, _ = status_packet
        if status in (_Status.MOTOR_SKIPPED, _Status.MOTOR_BEGIN, _Status.MOTOR_DONE):
            if motor >= NUM_MOTORS or motor in verified or motor in skipped:
                msg = "Conflicting ESC slot reports. Retry the update."
                raise EscFirmwareUpdateError(msg)
            if status == _Status.MOTOR_DONE and not error and value == image_size:
                verified.add(motor)
        if status == _Status.COMPLETE and (
            error
            or value != image_size
            or not verified
            or verified | skipped != set(range(NUM_MOTORS))
        ):
            msg = "Missing ESC verification reports. Retry the update."
            raise EscFirmwareUpdateError(msg)
        if _handle_flash_status(status_packet, image_size, progress, skipped):
            return frozenset(skipped)


def _log_flash_status(status_packet: tuple[_Status, int, int, int, int, int]) -> None:
    status, motor, error, value, transaction, sequence = status_packet
    if status != _Status.MOTOR_BEGIN or value % 4096 == 0:
        log_diagnostic(
            "esc_programming_status",
            transaction=transaction,
            sequence=sequence,
            status=status.name,
            esc=motor + 1 if motor < NUM_MOTORS else None,
            error=error,
            value=value,
            commit_sent=True,
        )


def _flash_progress(
    status: _Status, motor: int, written: int, image_size: int, skipped: set[int]
) -> tuple[int, int | None] | None:
    if status == _Status.ENTERING_BOOTLOADER:
        return 10, None
    # The Pico reports every skipped slot before its first write, so progress
    # covers only the ESCs that are actually being programmed.
    present = [index for index in range(NUM_MOTORS) if index not in skipped]
    if status == _Status.COMPLETE:
        return 100, max(present, default=NUM_MOTORS - 1)
    if status == _Status.MOTOR_DONE:
        written = image_size
    elif status != _Status.MOTOR_BEGIN:
        return None
    completed = sum(index < motor for index in present) * image_size + written
    return 10 + completed * 90 // (max(1, len(present)) * image_size), motor


def _handle_flash_status(
    status_packet: tuple[_Status, int, int, int, int, int],
    image_size: int,
    progress: Callable[[int, int | None], None] | None,
    skipped: set[int],
) -> bool:
    status, motor, error, value, _, _ = status_packet
    _log_flash_status(status_packet)
    if status == _Status.FAILED:
        raise _PostCommitFailureError(
            _format_updater_failure(motor, error),
            recovery_required=value != 0,
            failed_slot=(
                motor
                if motor < NUM_MOTORS and error in (_Error.PROGRAM, _Error.VERIFY)
                else None
            ),
        )
    if status == _Status.MOTOR_SKIPPED:
        skipped.add(motor)
        log_warn(f"Skipping ESC {motor + 1}/8 because its bootloader did not respond.")
    elif status == _Status.MOTOR_BEGIN and value == 0:
        log_info(f"Flashing ESC firmware on ESC {motor + 1}/8...")
    elif status == _Status.MOTOR_DONE:
        log_info(f"Verified ESC firmware on ESC {motor + 1}/8.")
    update = _flash_progress(status, motor, value, image_size, skipped)
    if progress is not None and update is not None:
        progress(*update)
    return status == _Status.COMPLETE


async def _run_update(  # noqa: PLR0913 - transaction hooks remain explicit for safety
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    image: bytes,
    progress: Callable[[int, int | None], None] | None = None,
    *,
    on_commit_started: Callable[[], None] | None = None,
    recovery: bool = False,
    transaction_id: int | None = None,
) -> frozenset[int]:
    read_buffer = bytearray()
    transaction_id = transaction_id or (time.monotonic_ns() & 0xFF) or 1
    try:
        await _upload_image(
            reader,
            writer,
            image,
            read_buffer,
            progress,
            transaction_id=transaction_id,
            recovery=recovery,
        )
    except _PostCommitFailureError:
        raise
    except (EscFirmwareUpdateError, TimeoutError, OSError, RuntimeError) as error:
        raise _precommit_error(error) from error

    if on_commit_started is not None:
        try:
            on_commit_started()
        except EscFirmwareUpdateError:
            raise
        except OSError as error:
            raise _precommit_error(error) from error
    await _write_packet(writer, _control_packet(_Command.COMMIT, transaction_id))
    return await _flash_all_escs(
        reader,
        read_buffer,
        len(image),
        progress,
        transaction_id=transaction_id,
    )


def _resolve_validated_image() -> tuple[Path, str, bytes] | None:
    resolved = resolve_esc_firmware()
    if resolved is None:
        log_error("ESC firmware update failed: no bundled firmware image found.")
        return None
    path, version = resolved
    try:
        return path, version, load_esc_firmware_image(path)
    except EscFirmwareUpdateError as error:
        log_error(f"ESC firmware update failed: {error}")
        return None


def _start_update(state: RovState) -> None:
    update = state.esc_firmware_update
    update.active = True
    update.stage = EscFirmwareUpdateStage.PREFLIGHT
    update.progress = 0
    update.current_esc = None
    update.target_version = None
    update.error = None


async def _preflight_update(
    state: RovState, serial_manager: SerialManager
) -> tuple[Path, str, bytes]:
    if state.rov_config.thruster_protocol != ThrusterProtocol.DSHOT:
        msg = "DShot must be selected before flashing ESC firmware."
        raise EscFirmwareUpdateError(msg)
    if not await serial_manager.ensure_connection():
        msg = "The thruster MCU is not connected."
        raise EscFirmwareUpdateError(msg)
    desired_config = (
        ThrusterProtocol.DSHOT.value,
        state.rov_config.dshot_speed,
    )
    if not state.esc_firmware_recovery_required and (
        not state.system_status.thruster_control_ready
        or serial_manager.mcu_protocol_config != desired_config
    ):
        msg = (
            "The thruster MCU has not acknowledged the selected DShot configuration. "
            "Wait for thruster control to become ready before flashing ESC firmware."
        )
        raise EscFirmwareUpdateError(msg)
    blocker = disruptive_motor_operation_blocker(
        state,
        allow_esc_recovery=True,
    )
    if blocker is not None:
        msg = f"ESC firmware flashing is blocked because {blocker}."
        raise EscFirmwareUpdateError(msg)
    resolved = _resolve_validated_image()
    if resolved is None:
        msg = "No valid bundled ESC firmware image was found."
        raise EscFirmwareUpdateError(msg)
    return resolved


async def _perform_update(
    state: RovState,
    serial_manager: SerialManager,
    release: tuple[Path, str, bytes],
    *,
    show_toasts: bool,
) -> frozenset[int]:
    """Flash the bank and return the zero-based slots the Pico skipped."""
    path, version, image = release
    recovery = state.esc_firmware_recovery_required
    if state.pico is not None:
        await state.pico.enter_maintenance()
    state.mcu_flashing = True
    state.system_status.thruster_control_ready = False
    state.thrusters.direction_vector = None
    progress = _EscFlashProgress(state, show_toasts)
    progress(0, None)
    # Normal thruster writes stop while mcu_flashing is set. Give the Pico's
    # 200 ms command watchdog time to force every channel to neutral before
    # asking it to enter the ESC bootloaders.
    await asyncio.sleep(_DISARM_SETTLE_S)
    async with serial_manager.write_lock, serial_manager.io_lock:
        reader = serial_manager.get_reader()
        writer = serial_manager.get_writer()
        log_info(f"Flashing present ESCs with ESC firmware {version} from {path}")

        # Live telemetry may be absent on a recovery boot. Persist each newly
        # observed slot before accepting more progress, even if USB drops.
        recorded: set[int] = set()

        def record_progress(percent: int, motor: int | None) -> None:
            if motor is not None and motor not in recorded:
                set_esc_firmware_recovery_required(state, version, failed_slot=motor)
                recorded.add(motor)
            progress(percent, motor)

        def mark_commit_started() -> None:
            set_esc_firmware_recovery_required(state, version)

        if recovery:
            skipped = await _run_update(
                reader,
                writer,
                image,
                record_progress,
                on_commit_started=mark_commit_started,
                recovery=True,
            )
        else:
            skipped = await _run_update(
                reader,
                writer,
                image,
                record_progress,
                on_commit_started=mark_commit_started,
            )
        if missing := skipped.intersection(failed_esc_slots()):
            msg = (
                f"Update skipped expected ESCs {_format_escs(missing)}. "
                "Check their connections and retry. If still missing, wait until "
                "flashing stops, then cycle separate ESC power with the Pico on."
            )
            raise EscFirmwareUpdateError(msg)
        # Force the normal serial reader to request and observe a fresh config
        # acknowledgement. That request starts a new version-discovery round
        # after the updater has released exclusive ownership of the reader.
        serial_manager.invalidate_mcu_protocol_config()
        clear_esc_firmware_recovery_required(state)
    return skipped


def _format_escs(escs: Iterable[int]) -> str:
    return ", ".join(str(index + 1) for index in sorted(escs))


def _esc_flash_outcome_content(state: RovState, message_key: str) -> ToastContent:
    flashed = state.esc_firmware_confirmation_escs
    skipped = [index for index in range(NUM_MOTORS) if index not in flashed]
    if not skipped:
        return ToastContent(message_key=message_key)
    return ToastContent(
        message_key=message_key,
        description_key="toasts_esc_flash_skipped_description",
        description_args={"escs": _format_escs(skipped)},
    )


def _finish_successful_update(
    state: RovState,
    version: str,
    skipped: frozenset[int],
    *,
    show_toasts: bool,
) -> None:
    flashed = tuple(index for index in range(NUM_MOTORS) if index not in skipped)
    if skipped:
        log_warn(
            f"ESC firmware {version} flashed and verified on ESCs "
            f"{_format_escs(flashed)}; skipped ESCs {_format_escs(skipped)} "
            "because their bootloader did not respond."
        )
    else:
        log_info(f"ESC firmware {version} flashed and verified on all eight ESCs.")
    state.esc_firmware_confirmation_escs = flashed
    # Programming verification proves the bytes written correctly, but
    # installed identity remains live telemetry. Clear stale reports and let
    # the restarted ESCs repopulate them over DShot.
    state.device_info.esc_firmware_versions = [None] * NUM_MOTORS
    update = state.esc_firmware_update
    update.stage = EscFirmwareUpdateStage.AWAITING_TELEMETRY
    update.progress = 100
    update.current_esc = None
    update.active = False
    update.recovery_required = False
    state.esc_firmware_confirmation_deadline = (
        time.monotonic() + _TELEMETRY_CONFIRMATION_TIMEOUT_S
    )
    state.esc_firmware_confirmation_toasts = show_toasts
    if show_toasts:
        toast_loading(
            identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
            content=_esc_flash_outcome_content(state, "toasts_esc_flash_confirming"),
            action=None,
        )


def check_esc_firmware_confirmation(
    state: RovState, *, now: float | None = None
) -> None:
    """Finish bounded live-version confirmation after programming succeeds."""
    update = state.esc_firmware_update
    if update.stage != EscFirmwareUpdateStage.AWAITING_TELEMETRY:
        return

    versions = state.device_info.esc_firmware_versions
    flashed = state.esc_firmware_confirmation_escs
    target = update.target_version
    complete = all(versions[index] is not None for index in flashed)
    show_toasts = state.esc_firmware_confirmation_toasts
    if complete and target is not None:
        mismatched = [index for index in flashed if versions[index] != target]
        state.esc_firmware_confirmation_deadline = None
        state.esc_firmware_confirmation_toasts = False
        if not mismatched:
            update.stage = EscFirmwareUpdateStage.SUCCEEDED
            if show_toasts:
                toast_success(
                    identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
                    content=_esc_flash_outcome_content(
                        state, "toasts_esc_flash_success"
                    ),
                    action=None,
                )
            return

        joined = _format_escs(mismatched)
        update.stage = EscFirmwareUpdateStage.VERSION_MISMATCH
        update.error = f"Live firmware version did not match on ESCs {joined}."
        if show_toasts:
            toast_warn(
                identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
                content=ToastContent(
                    message_key="toasts_esc_flash_version_mismatch",
                    description_key="toasts_esc_flash_version_mismatch_description",
                    description_args={"escs": joined},
                ),
                action=None,
            )
        return

    deadline = state.esc_firmware_confirmation_deadline
    current_time = time.monotonic() if now is None else now
    if deadline is None or current_time < deadline:
        return

    joined = _format_escs(index for index in flashed if versions[index] is None)
    update.stage = EscFirmwareUpdateStage.UNCONFIRMED
    update.error = f"Live firmware version was not reported by ESCs {joined}."
    state.esc_firmware_confirmation_deadline = None
    state.esc_firmware_confirmation_toasts = False
    if show_toasts:
        toast_warn(
            identifier=ESC_FIRMWARE_FLASH_TOAST_ID,
            content=ToastContent(
                message_key="toasts_esc_flash_unconfirmed",
                description_key="toasts_esc_flash_unconfirmed_description",
                description_args={"escs": joined},
            ),
            action=None,
        )


async def _abort_update(state: RovState, serial_manager: SerialManager) -> None:
    if not state.mcu_flashing:
        return  # Preflight has no upload to abort. ABORT also inhibits live control.
    with contextlib.suppress(OSError, RuntimeError):
        async with serial_manager.write_lock:
            await _write_packet(
                serial_manager.get_writer(), _control_packet(_Command.ABORT, 0)
            )


def _release_maintenance(state: RovState, *, pico_maintenance_started: bool) -> None:
    state.mcu_flashing = False
    if pico_maintenance_started and state.pico is not None:
        state.pico.leave_maintenance()
    state.esc_firmware_update.active = False


def _update_busy(state: RovState, *, show_toasts: bool) -> bool:
    update = state.esc_firmware_update
    if update.stage == EscFirmwareUpdateStage.AWAITING_TELEMETRY:
        log_info("ESC firmware version confirmation is still running.")
        return True
    if state.mcu_flash_lock.locked():
        if update.active:
            log_info("ESC firmware update is already running.")
            if show_toasts:
                motor = None if update.current_esc is None else update.current_esc - 1
                _toast_esc_flash_progress(update.progress, motor)
        else:
            message = "Another firmware update is already running."
            log_warn(message)
            _notify_esc_flash_error(show_toasts, message)
        return True
    return False


async def flash_esc_firmware(
    state: RovState,
    serial_manager: SerialManager,
    *,
    show_toasts: bool = True,
) -> bool:
    """Validate and flash the bundled ESC firmware image to every present ESC."""
    if _update_busy(state, show_toasts=show_toasts):
        return False

    update = state.esc_firmware_update
    async with state.mcu_flash_lock:
        recovering = state.esc_firmware_recovery_required
        _start_update(state)
        release = None
        try:
            release = await _preflight_update(state, serial_manager)
            _, version, _ = release
            update.target_version = version
            skipped = await _perform_update(
                state,
                serial_manager,
                release,
                show_toasts=show_toasts,
            )
            _finish_successful_update(state, version, skipped, show_toasts=show_toasts)
            return True
        except asyncio.CancelledError:
            update.active = False
            update.stage = EscFirmwareUpdateStage.FAILED
            update.error = "ESC firmware update was cancelled."
            await _abort_update(state, serial_manager)
            raise
        except (EscFirmwareUpdateError, TimeoutError, OSError, RuntimeError) as error:
            if isinstance(error, _PostCommitFailureError):
                try:
                    if error.recovery_required:
                        set_esc_firmware_recovery_required(
                            state, update.target_version, failed_slot=error.failed_slot
                        )
                    elif not recovering:
                        # A pre-write failure on a retry says nothing about the
                        # partial write that put the bank into recovery.
                        clear_esc_firmware_recovery_required(state)
                except OSError as journal_error:
                    log_error(f"Could not update ESC recovery journal: {journal_error}")
            reason = (
                str(error) or "Timed out waiting for the Pico to enter maintenance."
            )
            log_error(f"ESC firmware update failed: {reason}")
            update.active = False
            update.stage = EscFirmwareUpdateStage.FAILED
            update.error = reason
            _notify_esc_flash_error(show_toasts, reason)
            await _abort_update(state, serial_manager)
            return False
        finally:
            # After preflight, _perform_update latches maintenance before its first
            # suspension. Even a failed entry ACK must release that host latch.
            _release_maintenance(state, pico_maintenance_started=release is not None)
            if update.stage in (
                EscFirmwareUpdateStage.PREFLIGHT,
                EscFirmwareUpdateStage.UPLOADING,
                EscFirmwareUpdateStage.PROGRAMMING,
            ):
                update.stage = EscFirmwareUpdateStage.FAILED
                update.error = (
                    update.error or "ESC firmware update stopped unexpectedly."
                )

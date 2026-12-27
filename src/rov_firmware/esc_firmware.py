"""Manual ESC firmware updates through the thruster MCU."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
import contextlib
from dataclasses import dataclass
from enum import IntEnum
from itertools import count
import struct
import time
import zlib

from .constants import (
    ESC_FIRMWARE_FLASH_TOAST_ID,
    ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE,
    ESC_FIRMWARE_USB_CONTROL_START_BYTE,
    ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
    ESC_FIRMWARE_USB_DATA_START_BYTE,
    ESC_FIRMWARE_USB_ESC_PACKET_SIZE,
    ESC_FIRMWARE_USB_ESC_START_BYTE,
    ESC_FIRMWARE_USB_STATUS_PACKET_SIZE,
    ESC_FIRMWARE_USB_STATUS_START_BYTE,
    LOG_PACKET_START_BYTE,
    NUM_MOTORS,
)
from .diagnostics import log_diagnostic
from .esc_bundle import EscBundle, load_esc_bundle
from .esc_plan import (
    EscJob,
    EscReport,
    describe_scan,
    plan_jobs,
    select_tested_boards,
)
from .esc_recovery import (
    chosen_esc_images,
    clear_recovery_required,
    failed_esc_slots,
    keep_recovery_required,
    mark_recovery_required,
    record_flashed_image,
)
from .log import log_error, log_info, log_warn
from .mcu_log import consume_mcu_log
from .models.config import ThrusterProtocol
from .models.esc import EscEngine, EscScan, EscSelection, EscState
from .models.system import EscFirmwareUpdateStage
from .models.toast import ToastContent
from .motor_safety import disruptive_motor_operation_blocker
from .rov_state import RovState
from .serial import SerialManager
from .toast import toast_error, toast_loading, toast_success, toast_warn
from .version import is_valid_semver


_ALL_ESCS = 0xFF
_STATUS_TIMEOUT_S = 8.0
_UPLOAD_ACK_TIMEOUT_S = 2.0
_UPLOAD_RETRY_ATTEMPTS = 3
_DISARM_SETTLE_S = 0.25
_TELEMETRY_CONFIRMATION_TIMEOUT_S = 15.0
# The wire values of each engine, and the flag for a board the user named.
_ENGINES = {EscEngine.AM32: 2, EscEngine.BLUEJAY: 3}
_CHOSEN_BY_HAND = 0x80
_ESC_STATES = (
    EscState.ABSENT,
    EscState.DETECTED,
    EscState.NOT_DETECTED,
    EscState.UNSUPPORTED,
)


class _Command(IntEnum):
    BEGIN = 1
    COMMIT = 2
    ABORT = 3
    RECOVER_BEGIN = 4
    QUERY_OFFSET = 5
    SCAN = 6
    RECOVER_SCAN = 7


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
    SCAN_COMPLETE = 11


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
    _Error.WRONG_TARGET: "its chip does not match the firmware, or cannot be flashed safely",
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
        self.skipped: frozenset[int] = frozenset()


type _UploadTransport = tuple[
    asyncio.StreamReader,
    asyncio.StreamWriter,
    bytearray,
]
type _ExpectedUploadAck = tuple[_Status, int, int, int | None]
type _Progress = Callable[[int, int | None], None]


@dataclass(frozen=True)
class _Upload:
    """An image and the ESCs the Pico must flash it to."""

    image: bytes
    engine: EscEngine
    slots: tuple[int, ...] = tuple(range(NUM_MOTORS))
    chosen_by_hand: bool = False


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
    state: RovState, target_version: str | None, *, slots: tuple[int, ...] = ()
) -> None:
    """Persist and expose the ESC bank's recovery-only state."""
    mark_recovery_required(target_version, slots=slots)
    _latch_recovery(state)


def _latch_recovery(state: RovState) -> None:
    state.esc_firmware_recovery_required = True
    state.esc_firmware_update.recovery_required = True
    state.system_status.thruster_control_ready = False


def clear_esc_firmware_recovery_required(state: RovState) -> None:
    """Clear recovery state after a verified success or pre-write failure."""
    clear_recovery_required()
    state.esc_firmware_recovery_required = False
    state.esc_firmware_update.recovery_required = False


def _checksum(data: bytes | bytearray) -> int:
    checksum = 0
    for value in data:
        checksum ^= value
    return checksum


def _control_packet(
    command: _Command, transaction_id: int, upload: _Upload | None = None
) -> bytes:
    if command in (_Command.BEGIN, _Command.RECOVER_BEGIN):
        if upload is None:
            msg = "BEGIN requires an ESC firmware image"
            raise ValueError(msg)
        packet = bytearray(
            struct.pack(
                "<BBBHIBB",
                ESC_FIRMWARE_USB_CONTROL_START_BYTE,
                command,
                transaction_id,
                len(upload.image),
                zlib.crc32(upload.image),
                _ENGINES[upload.engine]
                | (_CHOSEN_BY_HAND if upload.chosen_by_hand else 0),
                sum(1 << slot for slot in upload.slots),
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
    upload: _Upload,
    read_buffer: bytearray,
    progress: _Progress | None = None,
    *,
    transaction_id: int,
    recovery: bool = False,
) -> None:
    transport = (reader, writer, read_buffer)
    image = upload.image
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
            upload,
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


async def _flash_escs(
    reader: asyncio.StreamReader,
    read_buffer: bytearray,
    upload: _Upload,
    progress: _Progress | None = None,
    *,
    transaction_id: int,
) -> frozenset[int]:
    """Program the selected ESCs and return the zero-based slots the Pico skipped."""
    image_size = len(upload.image)
    skipped: set[int] = set()
    verified: set[int] = set()
    while True:
        status_packet = await _read_status(reader, read_buffer)
        if status_packet[4] != transaction_id:
            continue
        status, motor, error, value, _, _ = status_packet
        if status in (_Status.MOTOR_SKIPPED, _Status.MOTOR_BEGIN, _Status.MOTOR_DONE):
            if motor not in upload.slots or motor in verified or motor in skipped:
                msg = "Conflicting ESC slot reports. Retry the update."
                raise EscFirmwareUpdateError(msg)
            if status == _Status.MOTOR_DONE and not error and value == image_size:
                verified.add(motor)
        if status == _Status.COMPLETE and (
            error
            or value != image_size
            or not verified
            or verified | skipped != set(upload.slots)
        ):
            msg = "Missing ESC verification reports. Retry the update."
            raise EscFirmwareUpdateError(msg)
        try:
            complete = _handle_flash_status(status_packet, upload, progress, skipped)
        except _PostCommitFailureError as failure:
            failure.skipped = frozenset(skipped)
            raise
        if complete:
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
    status: _Status, motor: int, written: int, upload: _Upload, skipped: set[int]
) -> tuple[int, int | None] | None:
    image_size = len(upload.image)
    if status == _Status.ENTERING_BOOTLOADER:
        return 10, None
    # The Pico reports every skipped slot before its first write, so progress
    # covers only the ESCs that are actually being programmed.
    present = [index for index in upload.slots if index not in skipped]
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
    upload: _Upload,
    progress: _Progress | None,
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
    update = _flash_progress(status, motor, value, upload, skipped)
    if progress is not None and update is not None:
        progress(*update)
    return status == _Status.COMPLETE


async def _run_update(  # noqa: PLR0913 - transaction hooks remain explicit for safety
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upload: _Upload,
    progress: _Progress | None = None,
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
            upload,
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
    return await _flash_escs(
        reader,
        read_buffer,
        upload,
        progress,
        transaction_id=transaction_id,
    )


def _take_scan_packet(buffer: bytearray) -> bytes | None:
    """Remove and return the next valid ESC or status packet, passing logs on."""
    sizes = {
        ESC_FIRMWARE_USB_ESC_START_BYTE: ESC_FIRMWARE_USB_ESC_PACKET_SIZE,
        ESC_FIRMWARE_USB_STATUS_START_BYTE: ESC_FIRMWARE_USB_STATUS_PACKET_SIZE,
    }
    while buffer:
        if buffer[0] == LOG_PACKET_START_BYTE:
            end = consume_mcu_log(buffer, 0)
            if end is None:
                return None
            del buffer[:end]
            continue
        size = sizes.get(buffer[0], 0)
        if size > len(buffer):
            return None
        if size and _checksum(buffer[:size]) == 0:
            packet = bytes(buffer[:size])
            del buffer[:size]
            return packet
        del buffer[:1]
    return None


def _read_esc_report(packet: bytes) -> EscReport:
    _, _, slot, state, engine, chip, flags = packet[:7]
    engines = {value: engine for engine, value in _ENGINES.items()}
    name = packet[7:-1].split(b"\0")[0].decode("ascii", errors="replace")
    return EscReport(
        slot=slot,
        state=_ESC_STATES[state],
        engine=engines.get(engine),
        chip=chip,
        interrupted=flags & 1 != 0,
        board=name or None,
    )


def _scan_finished(packet: bytes, transaction_id: int) -> bool:
    status, motor, error = packet[1:4]
    if status == _Status.FAILED:
        if error == _Error.BAD_PACKET:
            msg = "The Pico firmware is too old to identify ESCs. Flash the Pico first"
            raise EscFirmwareUpdateError(msg)
        raise EscFirmwareUpdateError(_format_updater_failure(motor, error))
    return status == _Status.SCAN_COMPLETE and packet[8] == transaction_id


async def _scan_escs(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    reports: dict[int, EscReport],
    *,
    transaction_id: int,
    recovery: bool,
) -> None:
    """Ask the Pico what every ESC is, and fill in each report as it arrives."""
    command = _Command.RECOVER_SCAN if recovery else _Command.SCAN
    await _write_packet(writer, _control_packet(command, transaction_id))
    buffer = bytearray()
    while True:
        packet = _take_scan_packet(buffer)
        if packet is None:
            # An empty slot takes the Pico about four seconds.
            try:
                data = await asyncio.wait_for(reader.read(128), _STATUS_TIMEOUT_S)
            except TimeoutError as error:
                msg = "Timed out waiting for the Pico to identify the ESCs"
                raise _PicoStatusTimeoutError(msg) from error
            if not data:
                msg = "MCU serial stream closed while identifying the ESCs"
                raise EscFirmwareUpdateError(msg)
            buffer.extend(data)
        elif packet[0] == ESC_FIRMWARE_USB_ESC_START_BYTE:
            if packet[1] == transaction_id and packet[2] < NUM_MOTORS:
                reports[packet[2]] = _read_esc_report(packet)
        elif _scan_finished(packet, transaction_id):
            if len(reports) != NUM_MOTORS:
                msg = "The Pico did not report every ESC. Try again"
                raise EscFirmwareUpdateError(msg)
            return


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
) -> EscBundle:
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
    return load_esc_bundle()


@contextlib.asynccontextmanager
async def _updater_access(
    state: RovState, serial_manager: SerialManager
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    """Stop the thrusters and take the Pico's serial port from normal control."""
    if state.pico is not None:
        await state.pico.enter_maintenance()
    state.mcu_flashing = True
    state.system_status.thruster_control_ready = False
    state.thrusters.direction_vector = None
    # Normal thruster writes stop while mcu_flashing is set. Give the Pico's
    # 200 ms command watchdog time to force every channel to neutral before
    # asking it to enter the ESC bootloaders.
    await asyncio.sleep(_DISARM_SETTLE_S)
    async with serial_manager.write_lock, serial_manager.io_lock:
        yield serial_manager.get_reader(), serial_manager.get_writer()
        # Force the normal serial reader to request and observe a fresh config
        # acknowledgement. That request starts a new version-discovery round
        # after the updater has released exclusive ownership of the reader.
        serial_manager.invalidate_mcu_protocol_config()


def _transaction_ids() -> Iterable[int]:
    first = time.monotonic_ns()
    return ((first + index) % 0xFF + 1 for index in count())


async def _find_escs(
    state: RovState,
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    version: str,
    *,
    transaction_id: int,
) -> list[EscReport]:
    """Identify every ESC, and lock the thrusters if an earlier flash is unfinished.

    An ESC can say so even if this Pi has no record of it, for example after a new SD
    card. That counts even if the rest of the scan fails or it cannot be recorded.
    """
    reports: dict[int, EscReport] = {}
    try:
        await _scan_escs(
            *streams,
            reports,
            transaction_id=transaction_id,
            recovery=state.esc_firmware_recovery_required,
        )
    finally:
        slots = _interrupted(reports.values())
        if slots:
            _latch_recovery(state)
            try:
                mark_recovery_required(version, slots=tuple(slots))
            except OSError as error:
                log_error(f"Could not update ESC recovery journal: {error}")
    return [reports[slot] for slot in range(NUM_MOTORS)]


def _interrupted(reports: Iterable[EscReport]) -> set[int]:
    return {report.slot for report in reports if report.interrupted}


def _settle_failed_job(
    state: RovState,
    failure: _PostCommitFailureError,
    version: str,
    unresolved: set[int],
) -> None:
    """Keep the lock for the ESCs that a failed job left, or may have left, unfinished."""
    if failure.recovery_required:
        # The Pico skips an ESC only before it writes anything, so a skipped one is as
        # good as it was. The state of the others is unknown.
        slots = failed_esc_slots() - (failure.skipped - unresolved)
        if failure.failed_slot is not None:
            slots.add(failure.failed_slot)
        keep_recovery_required(version, slots)
        _latch_recovery(state)
    elif unresolved:
        keep_recovery_required(version, unresolved)
    else:
        clear_esc_firmware_recovery_required(state)


async def _perform_update(
    state: RovState,
    serial_manager: SerialManager,
    bundle: EscBundle,
    selection: EscSelection | None,
    *,
    show_toasts: bool,
) -> list[EscJob]:
    """Flash the selected ESCs and return what went where."""
    recovery = state.esc_firmware_recovery_required
    async with _updater_access(state, serial_manager) as (reader, writer):
        transactions = iter(_transaction_ids())
        # The boards can have been replaced since the user looked at them.
        reports = await _find_escs(
            state,
            (reader, writer),
            bundle.version,
            transaction_id=next(transactions),
        )
        scan = describe_scan(reports, bundle, chosen_esc_images())
        jobs = plan_jobs(selection or select_tested_boards(scan), scan, bundle)
        unresolved = failed_esc_slots() | _interrupted(reports)
        if missing := unresolved.difference(*(job.slots for job in jobs)):
            msg = (
                f"ESCs {_format_escs(missing)} still need firmware from an earlier "
                "update, but were not found or not selected. Check their connections "
                "and select them. If one is still missing, cycle separate ESC power "
                "with the Pico on"
            )
            raise EscFirmwareUpdateError(msg)
        uploads = [
            _Upload(job.image.read(), job.image.engine, job.slots, job.chosen_by_hand)
            for job in jobs
        ]
        progress = _EscFlashProgress(state, show_toasts)
        progress(0, None)
        total = sum(job.image.size * len(job.slots) for job in jobs)
        done = 0
        for job, upload in zip(jobs, uploads, strict=True):
            weight = job.image.size * len(job.slots)
            try:
                skipped = await _flash_job(
                    state,
                    (reader, writer),
                    job,
                    upload,
                    _scaled_progress(progress, done, weight, total),
                    version=bundle.version,
                    transaction_id=next(transactions),
                    recovery=recovery,
                )
            except _PostCommitFailureError as failure:
                try:
                    _settle_failed_job(state, failure, bundle.version, unresolved)
                except OSError as error:
                    log_error(f"Could not update ESC recovery journal: {error}")
                raise
            done += weight
            # The Pico verified every ESC it did not skip, and skips only before it
            # writes anything. What is left was unresolved before.
            unresolved -= set(job.slots) - skipped
            if unresolved:
                keep_recovery_required(bundle.version, unresolved)
            else:
                clear_esc_firmware_recovery_required(state)
            if skipped:
                msg = (
                    f"ESCs {_format_escs(skipped)} stopped responding before they were "
                    "flashed. Check their connections and retry"
                )
                raise EscFirmwareUpdateError(msg)
    return jobs


def _scaled_progress(
    progress: _Progress, done: int, weight: int, total: int
) -> _Progress:
    """Turn the percentage of one image into that of the whole update."""

    def report(percent: int, motor: int | None) -> None:
        progress((done * 100 + weight * percent) // total, motor)

    return report


async def _flash_job(  # noqa: PLR0913 - transaction inputs remain explicit for safety
    state: RovState,
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    job: EscJob,
    upload: _Upload,
    progress: _Progress,
    *,
    version: str,
    transaction_id: int,
    recovery: bool,
) -> frozenset[int]:
    """Flash one image and return the slots the Pico skipped."""
    log_info(
        f"Flashing {job.image.id} {version} to ESCs {_format_escs(job.slots)}"
        f"{' as chosen by hand' if job.chosen_by_hand else ''}"
    )

    def mark_commit_started() -> None:
        # From here on, losing power or USB can leave any of these incomplete.
        set_esc_firmware_recovery_required(state, version, slots=job.slots)
        record_flashed_image(job.slots, job.image.id, chosen_by_hand=job.chosen_by_hand)

    return await _run_update(
        *streams,
        upload,
        progress,
        on_commit_started=mark_commit_started,
        recovery=recovery,
        transaction_id=transaction_id,
    )


def _format_escs(escs: Iterable[int]) -> str:
    return ", ".join(str(index + 1) for index in sorted(escs))


def _finish_successful_update(
    state: RovState, version: str, jobs: list[EscJob], *, show_toasts: bool
) -> None:
    flashed = tuple(sorted(slot for job in jobs for slot in job.slots))
    log_info(
        f"ESC firmware {version} flashed and verified on ESCs {_format_escs(flashed)}."
    )
    # Bluejay cannot report its version, so its verified bytes have to do.
    state.esc_firmware_confirmation_escs = tuple(
        sorted(
            slot
            for job in jobs
            if job.image.engine == EscEngine.AM32
            for slot in job.slots
        )
    )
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
            content=ToastContent(message_key="toasts_esc_flash_confirming"),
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
                    content=ToastContent(message_key="toasts_esc_flash_success"),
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
    selection: EscSelection | None = None,
    *,
    show_toasts: bool = True,
) -> bool:
    """Flash the selected images, or every ESC if all are boards we have tested."""
    if _update_busy(state, show_toasts=show_toasts):
        return False

    update = state.esc_firmware_update
    async with state.mcu_flash_lock:
        _start_update(state)
        bundle = None
        try:
            bundle = await _preflight_update(state, serial_manager)
            update.target_version = bundle.version
            jobs = await _perform_update(
                state,
                serial_manager,
                bundle,
                selection,
                show_toasts=show_toasts,
            )
            _finish_successful_update(
                state, bundle.version, jobs, show_toasts=show_toasts
            )
            return True
        except asyncio.CancelledError:
            update.active = False
            update.stage = EscFirmwareUpdateStage.FAILED
            update.error = "ESC firmware update was cancelled."
            await _abort_update(state, serial_manager)
            raise
        except (TimeoutError, OSError, RuntimeError) as error:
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
            _release_maintenance(state, pico_maintenance_started=bundle is not None)
            if update.stage in (
                EscFirmwareUpdateStage.PREFLIGHT,
                EscFirmwareUpdateStage.UPLOADING,
                EscFirmwareUpdateStage.PROGRAMMING,
            ):
                update.stage = EscFirmwareUpdateStage.FAILED
                update.error = (
                    update.error or "ESC firmware update stopped unexpectedly."
                )


async def scan_escs(
    state: RovState, serial_manager: SerialManager, *, show_toasts: bool = True
) -> EscScan | None:
    """Stop the thrusters briefly to find out which board every ESC is."""
    if _update_busy(state, show_toasts=show_toasts):
        return None
    update = state.esc_firmware_update
    async with state.mcu_flash_lock:
        _start_update(state)
        bundle = None
        try:
            bundle = await _preflight_update(state, serial_manager)
            async with _updater_access(state, serial_manager) as streams:
                reports = await _find_escs(
                    state,
                    streams,
                    bundle.version,
                    transaction_id=next(iter(_transaction_ids())),
                )
            update.stage = EscFirmwareUpdateStage.IDLE
            return describe_scan(reports, bundle, chosen_esc_images())
        except (TimeoutError, OSError, RuntimeError) as error:
            reason = str(error) or "Timed out waiting for the Pico."
            log_error(f"Could not identify the ESCs: {reason}")
            update.stage = EscFirmwareUpdateStage.FAILED
            update.error = reason
            _notify_esc_flash_error(show_toasts, reason)
            await _abort_update(state, serial_manager)
            return None
        finally:
            _release_maintenance(state, pico_maintenance_started=bundle is not None)

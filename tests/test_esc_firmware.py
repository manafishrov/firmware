import asyncio
import dataclasses
import hashlib
from pathlib import Path
import struct
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from rov_firmware import esc_firmware
from rov_firmware.constants import (
    ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE,
    ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
    ESC_FIRMWARE_USB_STATUS_PACKET_SIZE,
)
from rov_firmware.esc_bundle import EscBundle, EscImage
from rov_firmware.esc_plan import EscJob, EscReport
from rov_firmware.esc_recovery import chosen_esc_images, recovery_journal_exists
from rov_firmware.models.esc import EscEngine, EscSelection, EscState
from rov_firmware.serial import SerialManager


ESC_FIRMWARE_IMAGE_SIZE = 27648
AM60 = "am32/SKYSTARS_AM60_V2_F421"
F60 = "am32/SKYSTARS_F60_F421"
BLUEJAY = "bluejay/A_H_05"


def _bundle(folder: Path) -> EscBundle:
    images = {}
    for name, tested, size in (
        (AM60, True, 27648),
        (F60, False, 27648),
        (BLUEJAY, False, 7168),
    ):
        engine, board = name.split("/")
        data = board.encode().ljust(size, b"\xff")
        path = folder / f"{engine}-{board}.bin"
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        images[name] = EscImage(
            EscEngine(engine), board, None, tested, size, digest, path
        )
    return EscBundle("2.20.0", images)


def _am60_bank(absent: tuple[int, ...] = ()) -> list[EscReport]:
    return [
        EscReport(slot, EscState.ABSENT)
        if slot in absent
        else EscReport(slot, EscState.DETECTED, EscEngine.AM32, 0x1F, board=AM60[5:])
        for slot in range(8)
    ]


def _upload(image: bytes = b"x", slots: tuple[int, ...] = tuple(range(8))):
    return esc_firmware._Upload(image, EscEngine.AM32, slots)


@pytest.fixture
def esc_bank(tmp_path, monkeypatch):
    """Provide a bundle and eight AM60 ESCs, without a Pico to talk to."""
    bank = Mock(bundle=_bundle(tmp_path), reports=_am60_bank())
    monkeypatch.setattr(esc_firmware, "load_esc_bundle", lambda: bank.bundle)

    async def scan(_reader, _writer, reports, **_kwargs):
        reports.update((report.slot, report) for report in bank.reports)

    monkeypatch.setattr(esc_firmware, "_scan_escs", scan)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
    return bank


def _status_packet(  # noqa: PLR0913 - mirrors the status packet fields
    status: esc_firmware._Status,
    value: int = 0,
    *,
    transaction_id: int = 1,
    sequence: int = 0,
    motor: int = 0,
    error: int = 0,
) -> bytes:
    packet = bytearray(ESC_FIRMWARE_USB_STATUS_PACKET_SIZE)
    packet[0] = esc_firmware.ESC_FIRMWARE_USB_STATUS_START_BYTE
    packet[1] = status
    packet[2] = motor
    packet[3] = error
    struct.pack_into("<I", packet, 4, value)
    packet[8] = transaction_id
    struct.pack_into("<H", packet, 9, sequence)
    packet[-1] = esc_firmware._checksum(packet[:-1])
    return bytes(packet)


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        ("2.20.0", True),
        ("2.20.0-rc.2+build.7", True),
        ("2.20.0-rc2", False),
        ("2.20.0-rc-2", False),
        ("2.20.0-RC.2", False),
        ("2.20.0-a..b", False),
        ("2.20.0-01", False),
        ("2.20.0+build..7", False),
    ],
)
def test_esc_firmware_version_requires_strict_semver(version, valid):
    assert esc_firmware.is_valid_esc_firmware_version(version) is valid


def test_usb_packets_have_fixed_sizes_and_checksums():
    image = bytes(ESC_FIRMWARE_IMAGE_SIZE)
    upload = esc_firmware._Upload(image, EscEngine.BLUEJAY, (4, 7), chosen_by_hand=True)
    begin = esc_firmware._control_packet(esc_firmware._Command.BEGIN, 1, upload)
    data, received = esc_firmware._data_packet(image, 1, 1, 0)

    assert len(begin) == ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE
    assert esc_firmware._checksum(begin[:-1]) == begin[-1]
    assert tuple(begin[9:11]) == (0x83, 0b1001_0000)
    assert len(data) == 64
    assert esc_firmware._checksum(data[:-1]) == data[-1]
    assert received == ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE


def test_begin_packet_rejects_mismatched_configured_size(monkeypatch):
    monkeypatch.setattr(
        esc_firmware,
        "ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE",
        ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE + 1,
    )

    with pytest.raises(esc_firmware.EscFirmwareUpdateError, match="configured size"):
        esc_firmware._control_packet(esc_firmware._Command.BEGIN, 1, _upload())


def test_update_preserves_status_bytes_between_upload_and_flash():
    image = b"x"

    class RecordingWriter:
        def __init__(self):
            self.packets = []

        def write(self, packet):
            self.packets.append(packet)

        async def drain(self):
            return None

    async def run_update() -> list[bytes]:
        reader = asyncio.StreamReader()
        reader.feed_data(
            _status_packet(esc_firmware._Status.READY, len(image))
            + _status_packet(esc_firmware._Status.RECEIVED, len(image), sequence=1)
            + b"".join(
                _status_packet(esc_firmware._Status.MOTOR_DONE, len(image), motor=i)
                for i in range(8)
            )
            + _status_packet(esc_firmware._Status.COMPLETE, len(image), sequence=1)
        )
        reader.feed_eof()
        recording_writer = RecordingWriter()
        writer = cast(asyncio.StreamWriter, recording_writer)
        await esc_firmware._run_update(reader, writer, _upload(image), transaction_id=1)
        return recording_writer.packets

    packets = asyncio.run(run_update())

    assert len(packets) == 3


def test_precommit_updater_failure_confirms_no_esc_was_modified():
    class RecordingWriter:
        def write(self, _packet):
            return None

        async def drain(self):
            return None

    async def run_update() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(_status_packet(esc_firmware._Status.FAILED))
        reader.feed_eof()
        await esc_firmware._run_update(
            reader,
            cast(asyncio.StreamWriter, RecordingWriter()),
            _upload(),
            transaction_id=1,
        )

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError,
        match=r"No ESC was modified\.$",
    ):
        asyncio.run(run_update())


def test_recovery_journal_failure_prevents_commit(rov_state, monkeypatch):
    image = b"x"

    class RecordingWriter:
        def __init__(self):
            self.packets = []

        def write(self, packet):
            self.packets.append(packet)

        async def drain(self):
            return None

    def fail_journal(_target_version, **_kwargs):
        msg = "journal unavailable"
        raise OSError(msg)

    async def run_update():
        reader = asyncio.StreamReader()
        reader.feed_data(
            _status_packet(esc_firmware._Status.READY, len(image))
            + _status_packet(esc_firmware._Status.RECEIVED, len(image), sequence=1)
        )
        reader.feed_eof()
        writer = RecordingWriter()
        await esc_firmware._run_update(
            reader,
            cast(asyncio.StreamWriter, writer),
            _upload(image),
            transaction_id=1,
            on_commit_started=lambda: esc_firmware.set_esc_firmware_recovery_required(
                rov_state, "2.20.0"
            ),
        )

    monkeypatch.setattr(esc_firmware, "mark_recovery_required", fail_journal)

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError,
        match=r"journal unavailable\. No ESC was modified\.$",
    ):
        asyncio.run(run_update())

    assert not rov_state.esc_firmware_recovery_required


def test_upload_retries_a_missing_chunk_acknowledgement(monkeypatch):
    attempts = 0

    class RecordingWriter:
        def __init__(self):
            self.packets = []

        def write(self, packet):
            self.packets.append(packet)

        async def drain(self):
            return None

    async def fake_expect_status(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "missing acknowledgement"
            raise esc_firmware._PicoStatusTimeoutError(msg)
        return 0xFF, ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE

    async def run_test() -> list[bytes]:
        writer = RecordingWriter()
        packet = bytes((esc_firmware.ESC_FIRMWARE_USB_DATA_START_BYTE,))
        monkeypatch.setattr(esc_firmware, "_expect_status", fake_expect_status)
        await esc_firmware._write_with_ack_retry(
            (
                asyncio.StreamReader(),
                cast(asyncio.StreamWriter, writer),
                bytearray(),
            ),
            packet,
            (
                esc_firmware._Status.RECEIVED,
                ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
                1,
                1,
            ),
            uploaded_bytes=0,
        )
        return writer.packets

    packets = asyncio.run(run_test())

    assert attempts == 2
    assert packets == [
        bytes((esc_firmware.ESC_FIRMWARE_USB_DATA_START_BYTE,)),
        esc_firmware._control_packet(esc_firmware._Command.QUERY_OFFSET, 1),
    ]


def test_expected_status_ignores_stale_upload_acknowledgement():
    async def run_test() -> tuple[int, int]:
        reader = asyncio.StreamReader()
        reader.feed_data(
            _status_packet(
                esc_firmware._Status.RECEIVED,
                ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
            )
            + _status_packet(
                esc_firmware._Status.RECEIVED,
                ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE * 2,
            )
        )
        reader.feed_eof()
        return await esc_firmware._expect_status(
            reader,
            bytearray(),
            esc_firmware._Status.RECEIVED,
            ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE * 2,
        )

    assert asyncio.run(run_test()) == (
        0,
        ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE * 2,
    )


def test_expected_status_ignores_stale_abort_from_previous_attempt():
    async def run_test() -> tuple[int, int]:
        reader = asyncio.StreamReader()
        reader.feed_data(
            _status_packet(esc_firmware._Status.ABORTED)
            + _status_packet(esc_firmware._Status.READY, ESC_FIRMWARE_IMAGE_SIZE)
        )
        reader.feed_eof()
        return await esc_firmware._expect_status(
            reader,
            bytearray(),
            esc_firmware._Status.READY,
            ESC_FIRMWARE_IMAGE_SIZE,
        )

    assert asyncio.run(run_test()) == (0, ESC_FIRMWARE_IMAGE_SIZE)


def test_status_reader_resynchronizes_after_false_start_byte():
    status = bytearray(ESC_FIRMWARE_USB_STATUS_PACKET_SIZE)
    status[0] = esc_firmware.ESC_FIRMWARE_USB_STATUS_START_BYTE
    status[1] = esc_firmware._Status.READY
    struct.pack_into("<I", status, 4, ESC_FIRMWARE_IMAGE_SIZE)
    status[-1] = esc_firmware._checksum(status[:-1])
    read_buffer = bytearray((esc_firmware.ESC_FIRMWARE_USB_STATUS_START_BYTE,))
    read_buffer.extend(b"not-a-frame")
    read_buffer.extend(status)

    async def read_status():
        return await esc_firmware._read_status(asyncio.StreamReader(), read_buffer)

    result = asyncio.run(read_status())

    assert result == (esc_firmware._Status.READY, 0, 0, ESC_FIRMWARE_IMAGE_SIZE, 0, 0)


def test_flash_status_reports_monotonic_per_esc_progress():
    progress: list[tuple[int, int | None]] = []

    def callback(percent: int, motor: int | None) -> None:
        progress.append((percent, motor))

    assert not esc_firmware._handle_flash_status(
        (esc_firmware._Status.ENTERING_BOOTLOADER, 0xFF, 0, 0, 1, 0),
        _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
        callback,
        set(),
    )
    assert not esc_firmware._handle_flash_status(
        (esc_firmware._Status.MOTOR_BEGIN, 3, 0, ESC_FIRMWARE_IMAGE_SIZE // 2, 1, 0),
        _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
        callback,
        set(),
    )
    assert esc_firmware._handle_flash_status(
        (esc_firmware._Status.COMPLETE, 0xFF, 0, 0, 1, 0),
        _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
        callback,
        set(),
    )

    assert progress[0] == (10, None)
    assert progress[1][0] > progress[0][0]
    assert progress[1][1] == 3
    assert progress[2] == (100, 7)


def test_wrong_board_failure_names_the_esc_and_needs_no_recovery():
    with pytest.raises(esc_firmware._PostCommitFailureError) as failure:
        esc_firmware._handle_flash_status(
            (esc_firmware._Status.FAILED, 4, 11, 0, 1, 0),
            _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
            None,
            set(),
        )

    assert str(failure.value).startswith("ESC 5 failed because it is not the board")
    assert not failure.value.recovery_required


def test_flash_status_reports_friendly_one_based_failure():
    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError,
        match=r"ESC 4 failed because flash verification failed",
    ):
        esc_firmware._handle_flash_status(
            (esc_firmware._Status.FAILED, 3, esc_firmware._Error.VERIFY, 0, 1, 0),
            _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
            None,
            set(),
        )


def _run_committed_update(statuses: bytes, progress=None) -> frozenset[int]:
    image = b"x"

    class NullWriter:
        def write(self, _packet):
            return None

        async def drain(self):
            return None

    async def run_update() -> frozenset[int]:
        reader = asyncio.StreamReader()
        reader.feed_data(
            _status_packet(esc_firmware._Status.READY, len(image))
            + _status_packet(esc_firmware._Status.RECEIVED, len(image), sequence=1)
            + statuses
        )
        reader.feed_eof()
        return await esc_firmware._run_update(
            reader,
            cast(asyncio.StreamWriter, NullWriter()),
            _upload(image),
            progress,
            transaction_id=1,
        )

    return asyncio.run(run_update())


def test_flash_skips_absent_escs_and_scales_progress_to_present_escs():
    progress: list[tuple[int, int | None]] = []
    statuses = _status_packet(esc_firmware._Status.ENTERING_BOOTLOADER)
    for motor in range(7):
        statuses += _status_packet(
            esc_firmware._Status.MOTOR_SKIPPED,
            motor=motor,
            error=esc_firmware._Error.BOOTLOADER_CONNECT,
        )
    statuses += (
        _status_packet(esc_firmware._Status.MOTOR_BEGIN, 0, motor=7)
        + _status_packet(esc_firmware._Status.MOTOR_DONE, 1, motor=7)
        + _status_packet(esc_firmware._Status.COMPLETE, 1)
    )

    skipped = _run_committed_update(
        statuses, lambda percent, motor: progress.append((percent, motor))
    )

    assert skipped == frozenset(range(7))
    programming = [entry for entry in progress if entry[1] is not None]
    assert programming == [(10, 7), (100, 7), (100, 7)]


def test_no_responding_esc_bootloader_fails_without_recovery():
    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError,
        match=r"^No ESC bootloader responded, so there was no ESC to flash$",
    ) as raised:
        _run_committed_update(
            _status_packet(
                esc_firmware._Status.FAILED,
                0,
                motor=0xFF,
                error=esc_firmware._Error.BOOTLOADER_CONNECT,
            )
        )

    assert isinstance(raised.value, esc_firmware._PostCommitFailureError)
    assert not raised.value.recovery_required


def test_preflight_requires_live_dshot_acknowledgement(rov_state):
    class UnacknowledgedSerialManager:
        mcu_protocol_config = None

        async def ensure_connection(self):
            return True

    rov_state.system_status.thruster_control_ready = True
    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError,
        match="has not acknowledged the selected DShot configuration",
    ):
        asyncio.run(
            esc_firmware._preflight_update(
                rov_state,
                cast(SerialManager, UnacknowledgedSerialManager()),
            )
        )


def test_preflight_allows_recovery_retry_without_runtime_config_ack(
    rov_state, esc_bank
):
    class RecoverySerialManager:
        mcu_protocol_config = None

        async def ensure_connection(self):
            return True

    rov_state.esc_firmware_recovery_required = True

    release = asyncio.run(
        esc_firmware._preflight_update(
            rov_state,
            cast(SerialManager, RecoverySerialManager()),
        )
    )

    assert release is esc_bank.bundle


def test_concurrent_flash_request_is_rejected_and_success_updates_live_state(
    rov_state, monkeypatch, esc_bank
):
    connection_started = asyncio.Event()
    allow_connection = asyncio.Event()

    class FakeSerialManager:
        def __init__(self):
            self.io_lock = asyncio.Lock()
            self.write_lock = asyncio.Lock()
            self.mcu_protocol_config = ("dshot", rov_state.rov_config.dshot_speed)
            self.protocol_config_invalidated = False

        async def ensure_connection(self):
            connection_started.set()
            await allow_connection.wait()
            return True

        def get_reader(self):
            return object()

        def get_writer(self):
            return object()

        def invalidate_mcu_protocol_config(self):
            self.mcu_protocol_config = None
            self.protocol_config_invalidated = True

    async def fake_run_update(
        _reader, _writer, upload, _progress, *, on_commit_started, **_kwargs
    ):
        assert upload.image == esc_bank.bundle.images[AM60].read()
        assert upload.slots == tuple(range(8)) and not upload.chosen_by_hand
        on_commit_started()
        return frozenset()

    async def run_test():
        fake_manager = FakeSerialManager()
        manager = cast(SerialManager, fake_manager)
        rov_state.system_status.thruster_control_ready = True
        monkeypatch.setattr(esc_firmware, "_run_update", fake_run_update)

        first = asyncio.create_task(
            esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
        )
        await connection_started.wait()
        assert not await esc_firmware.flash_esc_firmware(
            rov_state, manager, show_toasts=False
        )
        allow_connection.set()
        assert await first
        assert fake_manager.protocol_config_invalidated

    asyncio.run(run_test())
    assert rov_state.device_info.esc_firmware_versions == [None] * 8
    assert rov_state.esc_firmware_update.stage == "awaitingTelemetry"
    assert rov_state.esc_firmware_update.target_version == "2.20.0"
    assert not rov_state.esc_firmware_recovery_required


@pytest.mark.usefixtures("esc_bank")
def test_cancelled_flash_aborts_updater_and_clears_state(rov_state, monkeypatch):

    class RecordingWriter:
        def __init__(self):
            self.packets = []

        def write(self, packet):
            self.packets.append(packet)

        async def drain(self):
            return None

    class FakeSerialManager:
        def __init__(self):
            self.io_lock = asyncio.Lock()
            self.write_lock = asyncio.Lock()
            self.mcu_protocol_config = ("dshot", rov_state.rov_config.dshot_speed)
            self.writer = RecordingWriter()

        async def ensure_connection(self):
            return True

        def get_reader(self):
            return object()

        def get_writer(self):
            return self.writer

    async def cancelled_update(_reader, _writer, _firmware, _progress, **_kwargs):
        raise asyncio.CancelledError

    manager = FakeSerialManager()
    rov_state.system_status.thruster_control_ready = True
    monkeypatch.setattr(esc_firmware, "_run_update", cancelled_update)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            esc_firmware.flash_esc_firmware(
                rov_state,
                cast(SerialManager, manager),
                show_toasts=False,
            )
        )

    assert manager.writer.packets[-1][1] == esc_firmware._Command.ABORT
    assert not rov_state.mcu_flashing


@pytest.mark.usefixtures("esc_bank")
def test_failure_after_commit_keeps_thrusters_blocked_for_recovery_retry(
    rov_state, monkeypatch
):

    class RecordingWriter:
        def write(self, _packet):
            return None

        async def drain(self):
            return None

    class FakeSerialManager:
        def __init__(self):
            self.io_lock = asyncio.Lock()
            self.write_lock = asyncio.Lock()
            self.mcu_protocol_config = ("dshot", rov_state.rov_config.dshot_speed)
            self.writer = RecordingWriter()

        async def ensure_connection(self):
            return True

        def get_reader(self):
            return object()

        def get_writer(self):
            return self.writer

    async def failed_update(
        _reader, _writer, _upload, _progress, *, on_commit_started, **_kwargs
    ):
        on_commit_started()
        msg = "ESC 1 failed"
        raise esc_firmware.EscFirmwareUpdateError(msg)

    manager = FakeSerialManager()
    rov_state.system_status.thruster_control_ready = True
    monkeypatch.setattr(esc_firmware, "_run_update", failed_update)

    succeeded = asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state,
            cast(SerialManager, manager),
            show_toasts=False,
        )
    )

    assert not succeeded
    assert rov_state.esc_firmware_recovery_required
    assert not rov_state.system_status.thruster_control_ready


@pytest.mark.usefixtures("esc_bank")
def test_connection_loss_before_programming_sets_terminal_failure(rov_state):

    class DisconnectedSerialManager:
        def __init__(self):
            self.io_lock = asyncio.Lock()
            self.write_lock = asyncio.Lock()
            self.mcu_protocol_config = ("dshot", rov_state.rov_config.dshot_speed)

        async def ensure_connection(self):
            return True

        def get_reader(self):
            msg = "Serial not initialized"
            raise RuntimeError(msg)

        def get_writer(self):
            msg = "Serial not initialized"
            raise RuntimeError(msg)

    rov_state.system_status.thruster_control_ready = True

    succeeded = asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state,
            cast(SerialManager, DisconnectedSerialManager()),
            show_toasts=False,
        )
    )

    assert not succeeded
    assert rov_state.esc_firmware_update.stage == "failed"
    assert rov_state.esc_firmware_update.error == "Serial not initialized"


def test_live_version_confirmation_succeeds_only_when_all_escs_match(rov_state):
    rov_state.esc_firmware_update.stage = (
        esc_firmware.EscFirmwareUpdateStage.AWAITING_TELEMETRY
    )
    rov_state.esc_firmware_update.target_version = "2.20.0"
    rov_state.esc_firmware_confirmation_deadline = 100.0
    rov_state.device_info.esc_firmware_versions = ["2.20.0"] * 8

    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)

    assert rov_state.esc_firmware_update.stage == "succeeded"
    assert rov_state.esc_firmware_confirmation_deadline is None


def test_live_version_confirmation_reports_mismatched_escs(rov_state):
    rov_state.esc_firmware_update.stage = (
        esc_firmware.EscFirmwareUpdateStage.AWAITING_TELEMETRY
    )
    rov_state.esc_firmware_update.target_version = "2.20.0"
    rov_state.esc_firmware_confirmation_deadline = 100.0
    rov_state.device_info.esc_firmware_versions = ["2.20.0"] * 7 + ["2.19.0"]

    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)

    assert rov_state.esc_firmware_update.stage == "versionMismatch"
    assert rov_state.esc_firmware_update.error == (
        "Live firmware version did not match on ESCs 8."
    )


def test_live_version_confirmation_has_a_bounded_timeout(rov_state):
    rov_state.esc_firmware_update.stage = (
        esc_firmware.EscFirmwareUpdateStage.AWAITING_TELEMETRY
    )
    rov_state.esc_firmware_update.target_version = "2.20.0"
    rov_state.esc_firmware_confirmation_deadline = 10.0
    rov_state.device_info.esc_firmware_versions = ["2.20.0"] * 7 + [None]

    esc_firmware.check_esc_firmware_confirmation(rov_state, now=10.0)

    assert rov_state.esc_firmware_update.stage == "unconfirmed"
    assert rov_state.esc_firmware_update.error == (
        "Live firmware version was not reported by ESCs 8."
    )


def _job(bundle: EscBundle, image: str, *slots: int) -> EscJob:
    return EscJob(bundle.images[image], slots, chosen_by_hand=False)


def test_only_am32_escs_have_to_confirm_their_version(rov_state, monkeypatch, tmp_path):
    keys: list[str] = []

    def record_toast(*, identifier, content, action):
        assert identifier == esc_firmware.ESC_FIRMWARE_FLASH_TOAST_ID
        assert action is None
        keys.append(content.message_key)

    monkeypatch.setattr(esc_firmware, "toast_loading", record_toast)
    monkeypatch.setattr(esc_firmware, "toast_success", record_toast)
    rov_state.esc_firmware_update.target_version = "2.20.0"
    bundle = _bundle(tmp_path)

    esc_firmware._finish_successful_update(
        rov_state,
        "2.20.0",
        [_job(bundle, BLUEJAY, 4, 5), _job(bundle, AM60, 7)],
        show_toasts=True,
    )
    assert rov_state.esc_firmware_confirmation_escs == (7,)
    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)
    assert rov_state.esc_firmware_update.stage == "awaitingTelemetry"
    rov_state.device_info.esc_firmware_versions = [None] * 7 + ["2.20.0"]
    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)
    assert rov_state.esc_firmware_update.stage == "succeeded"

    esc_firmware._finish_successful_update(
        rov_state, "2.20.0", [_job(bundle, BLUEJAY, 4)], show_toasts=True
    )
    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)
    assert rov_state.esc_firmware_update.stage == "succeeded"
    assert keys == ["toasts_esc_flash_confirming", "toasts_esc_flash_success"] * 2


def test_live_version_confirmation_timeout_reports_only_flashed_escs(rov_state):
    rov_state.esc_firmware_update.stage = (
        esc_firmware.EscFirmwareUpdateStage.AWAITING_TELEMETRY
    )
    rov_state.esc_firmware_update.target_version = "2.20.0"
    rov_state.esc_firmware_confirmation_deadline = 10.0
    rov_state.esc_firmware_confirmation_escs = (6, 7)
    rov_state.device_info.esc_firmware_versions = [None] * 7 + ["2.20.0"]

    esc_firmware.check_esc_firmware_confirmation(rov_state, now=10.0)

    assert rov_state.esc_firmware_update.stage == "unconfirmed"
    assert rov_state.esc_firmware_update.error == (
        "Live firmware version was not reported by ESCs 7."
    )


def test_rejected_flash_does_not_interrupt_normal_pico_control(rov_state, monkeypatch):
    manager = SerialManager(rov_state)
    writer = Mock(drain=AsyncMock())
    monkeypatch.setattr(manager, "ensure_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_writer", lambda: writer)
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    writer.write.assert_not_called()
    assert "acknowledged" in rov_state.esc_firmware_update.error


def test_repeat_flash_during_confirmation_preserves_pending_result(rov_state, tmp_path):
    jobs = [_job(_bundle(tmp_path), AM60, 0, 1, 2)]
    esc_firmware._finish_successful_update(rov_state, "2.20.0", jobs, show_toasts=False)
    update = rov_state.esc_firmware_update
    update.target_version = "2.20.0"
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state, SerialManager(rov_state), show_toasts=False
        )
    )
    assert update.stage == "awaitingTelemetry"
    rov_state.device_info.esc_firmware_versions[:3] = ["2.20.0"] * 3
    esc_firmware.check_esc_firmware_confirmation(rov_state)
    assert update.stage == "succeeded"


@pytest.mark.usefixtures("esc_bank")
def test_stalled_esc_write_and_abort_release_maintenance(rov_state, monkeypatch):
    manager = SerialManager(rov_state)
    manager.record_committed_protocol_config("dshot", rov_state.rov_config.dshot_speed)
    rov_state.system_status.thruster_control_ready = True

    async def stalled_drain():
        await asyncio.sleep(0)

    writer = Mock(drain=stalled_drain)
    monkeypatch.setattr(manager, "ensure_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_writer", lambda: writer)
    monkeypatch.setattr(manager, "get_reader", asyncio.StreamReader)
    monkeypatch.setattr(esc_firmware, "_UPLOAD_ACK_TIMEOUT_S", 0)

    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert "Timed out writing" in rov_state.esc_firmware_update.error
    assert not rov_state.esc_firmware_update.active
    assert not rov_state.mcu_flashing
    assert not rov_state.mcu_flash_lock.locked()
    assert not rov_state.esc_firmware_recovery_required


def test_ten_percent_failure_allows_retry_but_keeps_partial_write_locked(
    rov_state, monkeypatch, esc_bank
):
    manager = SerialManager(rov_state)
    manager.record_committed_protocol_config("dshot", rov_state.rov_config.dshot_speed)
    rov_state.system_status.thruster_control_ready = True
    writer = Mock(drain=AsyncMock())
    monkeypatch.setattr(manager, "ensure_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_writer", lambda: writer)
    monkeypatch.setattr(manager, "get_reader", asyncio.StreamReader)
    esc_bank.reports = _am60_bank(absent=(3, 4, 5, 6, 7))
    outcomes = iter(
        [
            (esc_firmware._Error.BOOTLOADER_CONNECT, 0),
            (esc_firmware._Error.PROGRAM, 1),
            (esc_firmware._Error.BAD_SEQUENCE, 0),
            frozenset(),
        ]
    )

    async def program(
        _reader, _writer, _image, progress, *, on_commit_started, recovery, **_kwargs
    ):
        assert recovery == recovery_journal_exists()
        progress(10, None)
        on_commit_started()
        outcome = next(outcomes)
        if isinstance(outcome, frozenset):
            return outcome
        error, required = outcome
        esc_firmware._handle_flash_status(
            (esc_firmware._Status.FAILED, 1, error, required, 1, 0),
            _upload(bytes(ESC_FIRMWARE_IMAGE_SIZE)),
            progress,
            set(),
        )
        raise AssertionError

    monkeypatch.setattr(esc_firmware, "_run_update", program)
    update = rov_state.esc_firmware_update
    for locked in (False, True, True):
        assert not asyncio.run(
            esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
        )
        assert (update.progress, update.stage, update.active) == (10, "failed", False)
        assert "ESC 2" in update.error
        assert recovery_journal_exists() == update.recovery_required == locked
        assert not rov_state.mcu_flashing
        assert not rov_state.system_status.thruster_control_ready
        if not locked:
            rov_state.system_status.thruster_control_ready = True

    # A disconnected failed ESC must not be mistaken for an empty slot on
    # the next recovery, even after losing the in-memory failure details.
    update.current_esc = None
    update.error = None
    esc_bank.reports = _am60_bank(absent=(1, 3, 4, 5, 6, 7))
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert str(update.error).startswith("ESCs 2 still need firmware")
    assert recovery_journal_exists() and update.recovery_required
    esc_bank.reports = _am60_bank(absent=(3, 4, 5, 6, 7))
    assert asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert not recovery_journal_exists()
    assert not update.recovery_required
    assert update.stage == "awaitingTelemetry"
    rov_state.device_info.esc_firmware_versions[:3] = ["2.20.0"] * 3
    esc_firmware.check_esc_firmware_confirmation(rov_state)
    assert update.stage == "succeeded"


def test_flash_preserves_split_pico_diagnostics_before_failure(monkeypatch):
    warning = b"ESC 6 offset 3072 attempt 3/3: set_buffer replied 0x80, not ACK 0x30"
    packet = bytearray([esc_firmware.LOG_PACKET_START_BYTE, 1, len(warning)])
    packet.extend(warning)
    packet.append(esc_firmware._checksum(packet))
    failed = _status_packet(esc_firmware._Status.FAILED, 1, motor=5, error=9)
    log = Mock()
    monkeypatch.setattr("rov_firmware.mcu_log.log_warn", log)

    async def read():
        reader = asyncio.StreamReader()
        reader.feed_data(packet[64:] + failed)
        return await esc_firmware._read_status(reader, packet[:64])

    assert asyncio.run(read())[:4] == (esc_firmware._Status.FAILED, 5, 9, 1)
    log.assert_called_once_with(warning.decode(), origin="mcu")


@pytest.mark.parametrize("length", [5, 255])
def test_truncated_log_cannot_hide_an_esc_status(length):
    buffer = bytearray([esc_firmware.LOG_PACKET_START_BYTE, 1, length])
    buffer.extend(_status_packet(esc_firmware._Status.FAILED, 1, motor=5, error=9))
    assert esc_firmware._find_status(buffer) == 3


def test_failed_slots_survive_another_failure_and_a_pico_recovery_notice(rov_state):
    esc_firmware.set_esc_firmware_recovery_required(rov_state, "2.22.0", slots=(5,))
    esc_firmware.set_esc_firmware_recovery_required(rov_state, "2.22.0", slots=(6,))
    esc_firmware.set_esc_firmware_recovery_required(rov_state, None)
    assert esc_firmware.failed_esc_slots() == {5, 6}


def test_unreadable_recovery_record_is_not_overwritten(rov_state, tmp_path):
    journal = tmp_path / "esc-firmware-update.json"
    journal.write_text('{"failedSlots":[8]}')
    with pytest.raises(OSError, match="Invalid ESC slots"):
        esc_firmware.set_esc_firmware_recovery_required(rov_state, "2.22.0")
    assert journal.read_text() == '{"failedSlots":[8]}'


@pytest.mark.parametrize("done_bytes", [None, 0, 2])
def test_complete_requires_verified_bytes_for_every_present_esc(done_bytes):
    statuses = b"".join(
        _status_packet(esc_firmware._Status.MOTOR_SKIPPED, motor=i) for i in range(7)
    )
    if done_bytes is not None:
        statuses += _status_packet(esc_firmware._Status.MOTOR_DONE, done_bytes, motor=7)
    statuses += _status_packet(esc_firmware._Status.COMPLETE, 1)
    with pytest.raises(esc_firmware.EscFirmwareUpdateError, match="verification"):
        _run_committed_update(statuses)


def _connected_manager(rov_state, monkeypatch) -> SerialManager:
    manager = SerialManager(rov_state)
    manager.record_committed_protocol_config("dshot", rov_state.rov_config.dshot_speed)
    rov_state.system_status.thruster_control_ready = True
    monkeypatch.setattr(manager, "ensure_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_writer", lambda: Mock(drain=AsyncMock()))
    monkeypatch.setattr(manager, "get_reader", asyncio.StreamReader)
    return manager


def test_disconnect_keeps_every_esc_of_the_job_locked(rov_state, monkeypatch, esc_bank):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports = _am60_bank(absent=(0, 1, 2, 3, 4, 7))

    async def disconnect(*_args, on_commit_started, **_kwargs):
        on_commit_started()
        raise ConnectionError

    monkeypatch.setattr(esc_firmware, "_run_update", disconnect)
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert esc_firmware.failed_esc_slots() == {5, 6}
    assert rov_state.esc_firmware_recovery_required


def test_each_board_gets_its_own_image(rov_state, monkeypatch, esc_bank):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports[4:] = [
        EscReport(slot, EscState.NOT_DETECTED, EscEngine.BLUEJAY, 0xB2)
        for slot in range(4, 8)
    ]
    selection = EscSelection(
        images=[AM60] * 4 + [BLUEJAY] * 4,
        reported=[AM60[5:]] * 4 + [None] * 4,
        chosen_by_hand=[5, 6, 7, 8],
    )
    uploads = []

    async def program(
        _reader, _writer, upload, progress, *, on_commit_started, **_kwargs
    ):
        on_commit_started()
        assert esc_firmware.failed_esc_slots() == set(upload.slots)
        progress(100, upload.slots[-1])
        uploads.append((upload.engine, upload.slots, upload.chosen_by_hand))
        return frozenset()

    monkeypatch.setattr(esc_firmware, "_run_update", program)
    assert asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state, manager, selection, show_toasts=False
        )
    )
    assert uploads == [
        (EscEngine.AM32, (0, 1, 2, 3), False),
        (EscEngine.BLUEJAY, (4, 5, 6, 7), True),
    ]
    assert not recovery_journal_exists()
    assert chosen_esc_images() == {slot: [BLUEJAY] for slot in range(4, 8)}


def test_esc_that_reports_an_interrupted_flash_must_be_selected(
    rov_state, monkeypatch, esc_bank
):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports = [
        dataclasses.replace(report, interrupted=report.slot == 0)
        for report in _am60_bank()
    ]
    update = AsyncMock(return_value=frozenset())
    monkeypatch.setattr(esc_firmware, "_run_update", update)
    # The Pi knows that recovery is needed, but not for which ESC.
    esc_firmware.set_esc_firmware_recovery_required(rov_state, None)

    reported: list[str | None] = [AM60[5:]] * 8
    others = EscSelection(images=[None] + [AM60] * 7, reported=reported)
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, others, show_toasts=False)
    )
    assert "ESCs 1 still need firmware" in str(rov_state.esc_firmware_update.error)
    update.assert_not_awaited()
    assert recovery_journal_exists()

    first = EscSelection(images=[AM60] + [None] * 7, reported=reported)
    assert asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, first, show_toasts=False)
    )
    assert not recovery_journal_exists()


@pytest.mark.parametrize("flash", [False, True])
def test_interrupted_flash_locks_the_thrusters_even_without_a_record(
    rov_state, monkeypatch, esc_bank, flash
):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports[2] = dataclasses.replace(esc_bank.reports[2], interrupted=True)
    if flash:
        # Refused, because it leaves out the ESC that needs it.
        selection = EscSelection(images=[AM60] + [None] * 7, reported=[AM60[5:]] * 8)
        assert not asyncio.run(
            esc_firmware.flash_esc_firmware(
                rov_state, manager, selection, show_toasts=False
            )
        )
    else:
        scan = asyncio.run(
            esc_firmware.scan_escs(rov_state, manager, show_toasts=False)
        )
        assert scan is not None and scan.escs[2].interrupted
    assert rov_state.esc_firmware_recovery_required
    assert esc_firmware.failed_esc_slots() == {2}


@pytest.mark.usefixtures("esc_bank")
@pytest.mark.parametrize("journal_works", [True, False])
def test_failed_scan_still_locks_for_an_interrupted_esc(
    rov_state, monkeypatch, journal_works
):
    manager = _connected_manager(rov_state, monkeypatch)

    async def scan(_reader, _writer, reports, **_kwargs):
        reports[3] = dataclasses.replace(_am60_bank()[3], interrupted=True)
        msg = "Timed out"
        raise esc_firmware._PicoStatusTimeoutError(msg)

    monkeypatch.setattr(esc_firmware, "_scan_escs", scan)
    if not journal_works:
        fail = Mock(side_effect=OSError("read-only file system"))
        monkeypatch.setattr(esc_firmware, "mark_recovery_required", fail)
    assert (
        asyncio.run(esc_firmware.scan_escs(rov_state, manager, show_toasts=False))
        is None
    )
    assert rov_state.esc_firmware_update.error == "Timed out"
    assert rov_state.esc_firmware_recovery_required
    assert rov_state.esc_firmware_update.recovery_required
    assert esc_firmware.failed_esc_slots() == ({3} if journal_works else set())


def test_refused_job_does_not_lock_escs_after_an_earlier_one_was_repaired(
    rov_state, monkeypatch, esc_bank
):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports[1] = EscReport(
        1, EscState.DETECTED, EscEngine.AM32, 0x1F, board=F60[5:]
    )
    esc_firmware.set_esc_firmware_recovery_required(rov_state, None, slots=(0,))

    async def program(_reader, _writer, upload, _progress, *, on_commit_started, **_k):
        on_commit_started()
        if upload.slots == (1,):
            msg = "ESC 2 was refused"
            raise esc_firmware._PostCommitFailureError(msg, recovery_required=False)
        return frozenset()

    monkeypatch.setattr(esc_firmware, "_run_update", program)
    selection = EscSelection(
        images=[AM60, F60] + [None] * 6,
        reported=[AM60[5:], F60[5:]] + [AM60[5:]] * 6,
    )
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state, manager, selection, show_toasts=False
        )
    )
    assert not recovery_journal_exists()
    assert not rov_state.esc_firmware_recovery_required


@pytest.mark.usefixtures("esc_bank")
def test_failure_does_not_lock_an_esc_that_was_skipped(rov_state, monkeypatch):
    manager = _connected_manager(rov_state, monkeypatch)

    async def fail_first(*_args, on_commit_started, **_kwargs):
        on_commit_started()
        msg = "ESC 1 failed"
        failure = esc_firmware._PostCommitFailureError(
            msg, recovery_required=True, failed_slot=0
        )
        failure.skipped = frozenset({1})
        raise failure

    monkeypatch.setattr(esc_firmware, "_run_update", fail_first)
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert esc_firmware.failed_esc_slots() == {0, 2, 3, 4, 5, 6, 7}


def test_failure_reports_which_escs_were_skipped():
    statuses = _status_packet(
        esc_firmware._Status.MOTOR_SKIPPED, motor=1, error=7
    ) + _status_packet(esc_firmware._Status.FAILED, 1, motor=0, error=9)
    with pytest.raises(esc_firmware._PostCommitFailureError) as failure:
        _run_committed_update(statuses)
    assert failure.value.skipped == {1}


@pytest.mark.usefixtures("esc_bank")
@pytest.mark.parametrize("was_unresolved", [False, True])
def test_removed_esc_keeps_the_lock_only_if_it_was_unresolved(
    rov_state, monkeypatch, was_unresolved
):
    manager = _connected_manager(rov_state, monkeypatch)
    if was_unresolved:
        esc_firmware.set_esc_firmware_recovery_required(rov_state, None, slots=(1,))

    async def skip_second(*_args, on_commit_started, **_kwargs):
        on_commit_started()
        return frozenset({1})

    monkeypatch.setattr(esc_firmware, "_run_update", skip_second)
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert "ESCs 2 stopped responding" in str(rov_state.esc_firmware_update.error)
    assert esc_firmware.failed_esc_slots() == ({1} if was_unresolved else set())
    assert rov_state.esc_firmware_recovery_required == was_unresolved


def test_failure_of_the_second_board_leaves_the_first_one_done(
    rov_state, monkeypatch, esc_bank
):
    manager = _connected_manager(rov_state, monkeypatch)
    esc_bank.reports[7] = EscReport(
        7, EscState.DETECTED, EscEngine.AM32, 0x1F, board=F60[5:]
    )

    async def program(
        _reader, _writer, upload, _progress, *, on_commit_started, **_kwargs
    ):
        on_commit_started()
        if upload.slots == (7,):
            msg = "ESC 8 failed"
            raise esc_firmware._PostCommitFailureError(
                msg, recovery_required=True, failed_slot=7
            )
        return frozenset()

    monkeypatch.setattr(esc_firmware, "_run_update", program)
    selection = EscSelection(
        images=[AM60] * 7 + [F60], reported=[AM60[5:]] * 7 + [F60[5:]]
    )
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(
            rov_state, manager, selection, show_toasts=False
        )
    )
    assert esc_firmware.failed_esc_slots() == {7}


def _esc_packet(slot: int, state: int, engine: int, chip: int, name: bytes) -> bytes:
    packet = bytes((0xEA, 1, slot, state, engine, chip, 0)) + name.ljust(32, b"\0")
    return packet + bytes((esc_firmware._checksum(packet),))


def _scan(*packets: bytes) -> list[EscReport]:
    async def run():
        reader = asyncio.StreamReader()
        # Packets can be split anywhere, and mixed with logs and noise.
        for index in range(0, len(data := b"".join(packets)), 7):
            reader.feed_data(data[index : index + 7])
        reader.feed_eof()
        writer = cast(asyncio.StreamWriter, Mock(drain=AsyncMock()))
        reports: dict[int, EscReport] = {}
        await esc_firmware._scan_escs(
            reader, writer, reports, transaction_id=1, recovery=False
        )
        return [reports[slot] for slot in range(8)]

    return asyncio.run(run())


def test_scan_reads_what_the_pico_reports_for_every_esc():
    log = bytearray([esc_firmware.LOG_PACKET_START_BYTE, 1, 2]) + b"hi"
    log.append(esc_firmware._checksum(log))
    reports = _scan(
        _status_packet(esc_firmware._Status.ENTERING_BOOTLOADER),
        _esc_packet(0, 1, 2, 0x1F, b"SKYSTARS_AM60_V2_F421"),
        bytes(log),
        b"\xea\xe9\xb5"[:2],
        _esc_packet(1, 2, 3, 0xB2, b""),
        *(_esc_packet(slot, 0, 0, 0, b"") for slot in range(2, 7)),
        _esc_packet(7, 3, 0, 0, b""),
        _status_packet(esc_firmware._Status.SCAN_COMPLETE),
    )
    assert reports[0] == EscReport(
        0, EscState.DETECTED, EscEngine.AM32, 0x1F, board="SKYSTARS_AM60_V2_F421"
    )
    assert reports[1] == EscReport(1, EscState.NOT_DETECTED, EscEngine.BLUEJAY, 0xB2)
    assert [report.state for report in reports[2:]] == [EscState.ABSENT] * 5 + [
        EscState.UNSUPPORTED
    ]


def test_scan_never_guesses_about_a_missing_report():
    with pytest.raises(esc_firmware.EscFirmwareUpdateError, match="every ESC"):
        _scan(_status_packet(esc_firmware._Status.SCAN_COMPLETE))


def test_scan_explains_an_old_pico():
    failed = _status_packet(
        esc_firmware._Status.FAILED, motor=0xFF, error=esc_firmware._Error.BAD_PACKET
    )
    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError, match="Flash the Pico first"
    ):
        _scan(failed)


@pytest.mark.usefixtures("esc_bank")
def test_scan_for_the_app_restores_normal_control(rov_state, monkeypatch):
    manager = _connected_manager(rov_state, monkeypatch)
    scan = asyncio.run(esc_firmware.scan_escs(rov_state, manager, show_toasts=False))
    assert scan is not None and [esc.image for esc in scan.escs] == [AM60] * 8
    update = rov_state.esc_firmware_update
    assert (update.active, update.stage, update.error) == (False, "idle", None)
    assert not rov_state.mcu_flashing and not recovery_journal_exists()
    assert manager.mcu_protocol_config is None

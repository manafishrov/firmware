import asyncio
from pathlib import Path
import struct
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from rov_firmware import esc_firmware
from rov_firmware.constants import (
    ESC_FIRMWARE_APPLICATION_ADDRESS,
    ESC_FIRMWARE_EEPROM_ADDRESS,
    ESC_FIRMWARE_IMAGE_SIZE,
    ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE,
    ESC_FIRMWARE_USB_DATA_PAYLOAD_SIZE,
    ESC_FIRMWARE_USB_STATUS_PACKET_SIZE,
)
from rov_firmware.esc_recovery import recovery_journal_exists
from rov_firmware.serial import SerialManager


def _valid_image() -> bytes:
    image = bytearray([0xFF]) * ESC_FIRMWARE_IMAGE_SIZE
    struct.pack_into(
        "<II", image, 0, 0x20001000, ESC_FIRMWARE_APPLICATION_ADDRESS + 0x101
    )
    image[-32 : -32 + len(esc_firmware._TARGET_NAME)] = esc_firmware._TARGET_NAME
    metadata = esc_firmware._RELEASE_MAGIC + b"2.20.0\0"
    image[64 : 64 + len(metadata)] = metadata
    return bytes(image)


def _hex_record(record_type: int, address: int, data: bytes) -> str:
    record = bytearray((len(data), address >> 8, address & 0xFF, record_type))
    record.extend(data)
    record.append((-sum(record)) & 0xFF)
    return f":{record.hex().upper()}"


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


def test_load_esc_firmware_image_accepts_exact_target_binary(tmp_path):
    path = tmp_path / "esc-v2.20.0.bin"
    expected = _valid_image()
    path.write_bytes(expected)

    assert esc_firmware.load_esc_firmware_image(path) == expected


def test_load_esc_firmware_image_rejects_renamed_release(tmp_path):
    path = tmp_path / "esc-v2.20.1.bin"
    path.write_bytes(_valid_image())

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError, match=r"does not match embedded 2\.20\.0"
    ):
        esc_firmware.load_esc_firmware_image(path)


def test_load_esc_firmware_image_normalizes_sparse_intel_hex(tmp_path):
    expected = _valid_image()
    path = tmp_path / "esc-v2.20.0.hex"
    path.write_text(
        "\n".join(
            (
                _hex_record(4, 0, b"\x08\x00"),
                _hex_record(0, 0x1000, expected[:8]),
                _hex_record(0, 0x1040, expected[64:96]),
                _hex_record(0, 0x7BE0, expected[-32:]),
                _hex_record(1, 0, b""),
            )
        ),
        encoding="ascii",
    )

    assert esc_firmware.load_esc_firmware_image(path) == expected


def test_load_esc_firmware_image_rejects_bootloader_write(tmp_path):
    path = tmp_path / "esc-v2.20.0.hex"
    path.write_text(
        "\n".join(
            (
                _hex_record(4, 0, b"\x08\x00"),
                _hex_record(0, 0, b"unsafe"),
                _hex_record(1, 0, b""),
            )
        ),
        encoding="ascii",
    )

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError, match="outside the application"
    ):
        esc_firmware.load_esc_firmware_image(path)


def test_load_esc_firmware_image_rejects_reset_handler_in_eeprom(tmp_path):
    path = tmp_path / "esc-v2.20.0.bin"
    image = bytearray(_valid_image())
    struct.pack_into("<I", image, 4, ESC_FIRMWARE_EEPROM_ADDRESS + 1)
    path.write_bytes(image)

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError, match="invalid reset handler"
    ):
        esc_firmware.load_esc_firmware_image(path)


def test_load_esc_firmware_image_rejects_non_thumb_reset_handler(tmp_path):
    path = tmp_path / "esc-v2.20.0.bin"
    image = bytearray(_valid_image())
    struct.pack_into("<I", image, 4, ESC_FIRMWARE_APPLICATION_ADDRESS + 0x100)
    path.write_bytes(image)

    with pytest.raises(
        esc_firmware.EscFirmwareUpdateError, match="invalid reset handler"
    ):
        esc_firmware.load_esc_firmware_image(path)


def test_resolve_esc_firmware_prefers_latest_version_and_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    firmware_dir = tmp_path / "esc-firmware"
    firmware_dir.mkdir()
    (firmware_dir / "esc-v2.19.0.bin").touch()
    (firmware_dir / "esc-v2.20.0-rc.2.hex").touch()
    preferred = firmware_dir / "esc-v2.20.0-rc.2.bin"
    preferred.touch()

    assert esc_firmware.resolve_esc_firmware() == (preferred, "2.20.0-rc.2")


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
    image = _valid_image()
    begin = esc_firmware._control_packet(esc_firmware._Command.BEGIN, 1, image)
    data, received = esc_firmware._data_packet(image, 1, 1, 0)

    assert len(begin) == ESC_FIRMWARE_USB_CONTROL_PACKET_SIZE
    assert esc_firmware._checksum(begin[:-1]) == begin[-1]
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
        esc_firmware._control_packet(esc_firmware._Command.BEGIN, 1, _valid_image())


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
        await esc_firmware._run_update(reader, writer, image, transaction_id=1)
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
            b"x",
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
            image,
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
        ESC_FIRMWARE_IMAGE_SIZE,
        callback,
        set(),
    )
    assert not esc_firmware._handle_flash_status(
        (esc_firmware._Status.MOTOR_BEGIN, 3, 0, ESC_FIRMWARE_IMAGE_SIZE // 2, 1, 0),
        ESC_FIRMWARE_IMAGE_SIZE,
        callback,
        set(),
    )
    assert esc_firmware._handle_flash_status(
        (esc_firmware._Status.COMPLETE, 0xFF, 0, 0, 1, 0),
        ESC_FIRMWARE_IMAGE_SIZE,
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
            ESC_FIRMWARE_IMAGE_SIZE,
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
            ESC_FIRMWARE_IMAGE_SIZE,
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
            image,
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
    rov_state, monkeypatch
):
    class RecoverySerialManager:
        mcu_protocol_config = None

        async def ensure_connection(self):
            return True

    image = _valid_image()
    rov_state.esc_firmware_recovery_required = True
    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", image),
    )

    release = asyncio.run(
        esc_firmware._preflight_update(
            rov_state,
            cast(SerialManager, RecoverySerialManager()),
        )
    )

    assert release == (Path("esc-v2.20.0.bin"), "2.20.0", image)


def test_concurrent_flash_request_is_rejected_and_success_updates_live_state(
    rov_state, monkeypatch
):
    image = _valid_image()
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
        _reader, _writer, firmware, _progress, *, on_commit_started
    ):
        assert firmware == image
        on_commit_started()
        return frozenset()

    async def run_test():
        fake_manager = FakeSerialManager()
        manager = cast(SerialManager, fake_manager)
        rov_state.system_status.thruster_control_ready = True
        monkeypatch.setattr(
            esc_firmware,
            "_resolve_validated_image",
            lambda: (Path("esc-v2.20.0.bin"), "2.20.0", image),
        )
        monkeypatch.setattr(esc_firmware, "_run_update", fake_run_update)
        monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)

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


def test_cancelled_flash_aborts_updater_and_clears_state(rov_state, monkeypatch):
    image = _valid_image()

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
    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", image),
    )
    monkeypatch.setattr(esc_firmware, "_run_update", cancelled_update)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)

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


def test_failure_after_commit_keeps_thrusters_blocked_for_recovery_retry(
    rov_state, monkeypatch
):
    image = _valid_image()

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
        _reader, _writer, _firmware, _progress, *, on_commit_started
    ):
        on_commit_started()
        msg = "ESC 1 failed"
        raise esc_firmware.EscFirmwareUpdateError(msg)

    manager = FakeSerialManager()
    rov_state.system_status.thruster_control_ready = True
    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", image),
    )
    monkeypatch.setattr(esc_firmware, "_run_update", failed_update)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)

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


def test_connection_loss_before_programming_sets_terminal_failure(
    rov_state, monkeypatch
):
    image = _valid_image()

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

    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", image),
    )
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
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


def test_successful_update_with_skipped_escs_confirms_only_flashed_escs(
    rov_state, monkeypatch
):
    toasts: list[esc_firmware.ToastContent] = []

    def record_toast(*, identifier, content, action):
        assert identifier == esc_firmware.ESC_FIRMWARE_FLASH_TOAST_ID
        assert action is None
        toasts.append(content)

    monkeypatch.setattr(esc_firmware, "toast_loading", record_toast)
    monkeypatch.setattr(esc_firmware, "toast_success", record_toast)
    rov_state.esc_firmware_update.target_version = "2.20.0"

    esc_firmware._finish_successful_update(
        rov_state, "2.20.0", frozenset(range(7)), show_toasts=True
    )
    assert rov_state.esc_firmware_confirmation_escs == (7,)
    rov_state.device_info.esc_firmware_versions = [None] * 7 + ["2.20.0"]
    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)

    assert rov_state.esc_firmware_update.stage == "succeeded"
    assert not rov_state.esc_firmware_recovery_required
    assert [toast.message_key for toast in toasts] == [
        "toasts_esc_flash_confirming",
        "toasts_esc_flash_success",
    ]
    for toast in toasts:
        assert toast.description_key == "toasts_esc_flash_skipped_description"
        assert toast.description_args == {"escs": "1, 2, 3, 4, 5, 6, 7"}


def test_full_bank_success_toast_has_no_skipped_description(rov_state, monkeypatch):
    toasts: list[esc_firmware.ToastContent] = []
    monkeypatch.setattr(
        esc_firmware,
        "toast_success",
        lambda **kwargs: toasts.append(kwargs["content"]),
    )
    rov_state.esc_firmware_update.stage = (
        esc_firmware.EscFirmwareUpdateStage.AWAITING_TELEMETRY
    )
    rov_state.esc_firmware_update.target_version = "2.20.0"
    rov_state.esc_firmware_confirmation_toasts = True
    rov_state.device_info.esc_firmware_versions = ["2.20.0"] * 8

    esc_firmware.check_esc_firmware_confirmation(rov_state, now=1.0)

    assert [toast.description_key for toast in toasts] == [None]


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


def test_repeat_flash_during_confirmation_preserves_pending_result(rov_state):
    esc_firmware._finish_successful_update(
        rov_state, "2.20.0", frozenset(range(3, 8)), show_toasts=False
    )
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
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
    monkeypatch.setattr(esc_firmware, "_UPLOAD_ACK_TIMEOUT_S", 0)
    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", _valid_image()),
    )

    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert "Timed out writing" in rov_state.esc_firmware_update.error
    assert not rov_state.esc_firmware_update.active
    assert not rov_state.mcu_flashing
    assert not rov_state.mcu_flash_lock.locked()
    assert not rov_state.esc_firmware_recovery_required


def test_ten_percent_failure_allows_retry_but_keeps_partial_write_locked(
    rov_state, monkeypatch
):
    manager = SerialManager(rov_state)
    manager.record_committed_protocol_config("dshot", rov_state.rov_config.dshot_speed)
    rov_state.system_status.thruster_control_ready = True
    writer = Mock(drain=AsyncMock())
    monkeypatch.setattr(manager, "ensure_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_writer", lambda: writer)
    monkeypatch.setattr(manager, "get_reader", asyncio.StreamReader)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
    monkeypatch.setattr(
        esc_firmware,
        "_resolve_validated_image",
        lambda: (Path("esc-v2.20.0.bin"), "2.20.0", _valid_image()),
    )
    outcomes = iter(
        [
            (esc_firmware._Error.BOOTLOADER_CONNECT, 0),
            (esc_firmware._Error.PROGRAM, 1),
            (esc_firmware._Error.BAD_SEQUENCE, 0),
            frozenset({1, 3, 4, 5, 6, 7}),
            frozenset(range(3, 8)),
        ]
    )

    async def program(
        _reader, _writer, _image, progress, *, on_commit_started, recovery=False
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
            ESC_FIRMWARE_IMAGE_SIZE,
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
    assert not asyncio.run(
        esc_firmware.flash_esc_firmware(rov_state, manager, show_toasts=False)
    )
    assert "skipped expected ESCs 2" in str(update.error)
    assert recovery_journal_exists() and update.recovery_required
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
    esc_firmware.set_esc_firmware_recovery_required(rov_state, "2.22.0", failed_slot=5)
    esc_firmware.set_esc_firmware_recovery_required(rov_state, "2.22.0", failed_slot=6)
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


def test_disconnect_preserves_live_and_newly_programmed_slots(rov_state, monkeypatch):
    manager = SerialManager(rov_state)
    monkeypatch.setattr(manager, "get_reader", asyncio.StreamReader)
    monkeypatch.setattr(manager, "get_writer", Mock)
    monkeypatch.setattr(esc_firmware, "_DISARM_SETTLE_S", 0)
    rov_state.device_info.esc_firmware_versions[6] = "2.22.0"

    async def disconnect(_reader, _writer, _image, progress, *, on_commit_started):
        on_commit_started()
        assert esc_firmware.failed_esc_slots() == {6}
        progress(10, 5)
        raise ConnectionError

    monkeypatch.setattr(esc_firmware, "_run_update", disconnect)
    with pytest.raises(ConnectionError):
        asyncio.run(
            esc_firmware._perform_update(
                rov_state, manager, (Path("esc.bin"), "2.22.0", b"x"), show_toasts=False
            )
        )
    assert esc_firmware.failed_esc_slots() == {5, 6}
    assert rov_state.esc_firmware_recovery_required

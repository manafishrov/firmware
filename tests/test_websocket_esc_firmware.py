import asyncio
from unittest.mock import AsyncMock

from rov_firmware.models.esc import EscScan, EscSelection
from rov_firmware.serial import SerialManager
from rov_firmware.websocket import handler
from rov_firmware.websocket.message import FlashEscFirmware
from rov_firmware.websocket.server import websocket_message_adapter


def test_flash_esc_firmware_message_round_trips():
    message = websocket_message_adapter.validate_python({"type": "flashEscFirmware"})

    assert isinstance(message, FlashEscFirmware)
    assert message.model_dump(by_alias=True) == {"type": "flashEscFirmware"}


def test_flash_esc_firmware_message_runs_verified_updater(rov_state, monkeypatch):
    serial_manager = SerialManager(rov_state)
    calls = []

    async def fake_flash(state, manager, selection=None, *, show_toasts):
        calls.append((state, manager, selection, show_toasts))
        return True

    monkeypatch.setattr(handler, "flash_esc_firmware", fake_flash)
    images = ["am32/BOARD"] + [None] * 7
    reported = [None] * 8
    payload = {"images": images, "reported": reported, "chosenByHand": [1]}
    message = websocket_message_adapter.validate_python(
        {"type": "flashEscs", "payload": payload}
    )
    legacy = websocket_message_adapter.validate_python({"type": "flashEscFirmware"})

    asyncio.run(handler.handle_message(rov_state, serial_manager, message))
    asyncio.run(handler.handle_message(rov_state, serial_manager, legacy))

    selection = EscSelection(images=images, reported=reported, chosen_by_hand=[1])
    assert calls == [
        (rov_state, serial_manager, selection, True),
        (rov_state, serial_manager, None, True),
    ]


def test_scan_escs_message_is_answered_only_when_it_succeeds(rov_state, monkeypatch):
    queue = asyncio.Queue()
    monkeypatch.setattr(handler, "get_message_queue", lambda: queue)
    message = websocket_message_adapter.validate_python({"type": "scanEscs"})
    scan = EscScan(version="3.0.0", escs=[], images=[])
    for result in (None, scan):
        monkeypatch.setattr(handler, "scan_escs", AsyncMock(return_value=result))
        asyncio.run(
            handler.handle_message(rov_state, SerialManager(rov_state), message)
        )
    assert queue.get_nowait().model_dump(by_alias=True) == {
        "type": "escScan",
        "payload": {"version": "3.0.0", "escs": [], "images": []},
    }
    assert queue.empty()

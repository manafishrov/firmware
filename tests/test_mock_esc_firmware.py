import asyncio
from unittest.mock import AsyncMock

from rov_firmware.models.esc import EscSelection
from tools.mock_esc_firmware import TARGET_VERSION, MockEscFirmware


def test_mock_esc_flash_is_shared_and_telemetry_authoritative():
    messages: list[dict] = []

    async def run_test():
        mock = MockEscFirmware(flash_duration_seconds=0.01)

        async def send(message):
            messages.append(message)

        assert await mock.start(send)
        assert not await mock.start(send)
        while mock.active:
            await asyncio.sleep(0.01)

        assert mock.update.stage == "awaitingTelemetry"
        assert mock.versions == [TARGET_VERSION] * 8
        versions, payload = mock.status_payload()
        assert versions == [TARGET_VERSION] * 8
        assert payload["stage"] == "succeeded"

    asyncio.run(run_test())
    assert any(message["payload"]["variant"] == "success" for message in messages)


def test_mock_esc_flash_survives_initiating_client_disconnect():
    async def run_test():
        mock = MockEscFirmware(flash_duration_seconds=0.01)

        async def disconnected_sender(_message):
            msg = "client disconnected"
            raise ConnectionError(msg)

        assert await mock.start(disconnected_sender)
        while mock.active:
            await asyncio.sleep(0.01)

        assert mock.update.stage == "awaitingTelemetry"
        versions, payload = mock.status_payload()
        assert versions == [TARGET_VERSION] * 8
        assert payload["stage"] == "succeeded"

    asyncio.run(run_test())


async def scanned(mock):
    _ = mock.status_payload()
    message = await mock.scan()
    assert message is not None
    return message["payload"]


def test_mock_board_that_is_not_detected_can_be_chosen():
    async def run_test():
        mock = MockEscFirmware(flash_duration_seconds=0.01)
        scan = await scanned(mock)
        assert [esc["image"] is None for esc in scan["escs"]] == [False] * 4 + [
            True
        ] * 4
        chosen = scan["images"][1]["id"]
        selection = EscSelection(
            images=[None] * 4 + [chosen] * 4,
            reported=[esc["board"] for esc in scan["escs"]],
            chosen_by_hand=[5, 6, 7, 8],
        )
        assert await mock.start(AsyncMock(), selection)
        while mock.active:
            await asyncio.sleep(0.01)
        scan = await scanned(mock)
        assert [esc["chosenByHand"] for esc in scan["escs"]] == [False] * 4 + [True] * 4

    asyncio.run(run_test())


def test_mock_refuses_what_the_rov_refuses():
    async def run_test():
        mock = MockEscFirmware(flash_duration_seconds=0.01)
        nothing = EscSelection(images=[None] * 8, reported=[None] * 8)
        assert not await mock.start(AsyncMock(), nothing)
        assert await mock.start(AsyncMock())
        assert await mock.scan() is None
        while mock.active:
            await asyncio.sleep(0.01)
        assert mock.update.stage == "awaitingTelemetry"
        assert await mock.scan() is None
        _ = mock.status_payload()
        assert await mock.scan() is not None

    asyncio.run(run_test())

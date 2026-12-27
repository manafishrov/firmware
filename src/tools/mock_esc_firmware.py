"""Typed, process-wide ESC firmware state for the mock WebSocket server."""

import asyncio
from collections.abc import Awaitable, Callable
import logging
from pathlib import Path
import time
from typing import Any

from rov_firmware.esc_bundle import EscBundle, EscImage
from rov_firmware.esc_plan import EscReport, describe_scan
from rov_firmware.models.esc import EscEngine, EscSelection, EscState
from rov_firmware.models.system import (
    EscFirmwareUpdate,
    EscFirmwareUpdateStage,
)


ESC_FLASH_TOAST_ID = "flash-esc-firmware"
PERCENT_COMPLETE = 100
ESC_COUNT = 8
ESC_UPLOAD_PERCENT = 10
ESC_PROGRAM_PERCENT = PERCENT_COMPLETE - ESC_UPLOAD_PERCENT
TARGET_VERSION = "2.21.0-rc.1"
INITIAL_VERSION = "2.20.0-rc.1"

_BOARDS = [
    (EscEngine.AM32, "SKYSTARS_AM60_V2_F421", "Skystars AM60 V2", 27648),
    (EscEngine.AM32, "SKYSTARS_F60_F421", None, 27648),
    (EscEngine.AM32, "SKYSTARS_KM65_F421", None, 27648),
    (EscEngine.AM32, "SPEEDYBEE_F421", None, 27648),
    (EscEngine.BLUEJAY, "A_H_05", None, 7168),
]
_BUNDLE = EscBundle(
    TARGET_VERSION,
    {
        image.id: image
        for image in (
            EscImage(engine, board, name, name is not None, size, "", Path())
            for engine, board, name, size in _BOARDS
        )
    },
)

MockMessageSender = Callable[[dict[str, Any]], Awaitable[None]]


class MockEscFirmware:
    """Simulate one process-wide ESC update with telemetry-owned versions."""

    def __init__(self, *, flash_duration_seconds: float = 3.0) -> None:
        """Initialize isolated update state with a configurable test duration."""
        self.flash_duration_seconds = flash_duration_seconds
        self.update = EscFirmwareUpdate()
        self.versions: list[str | None] = [INITIAL_VERSION] * ESC_COUNT
        self._task: asyncio.Task[None] | None = None
        # Two 4-in-1 boards, of which the second does not say what it is.
        self._boards: list[str | None] = ["SKYSTARS_AM60_V2_F421"] * 4 + [None] * 4
        self._chosen: dict[int, list[str]] = {}
        self._selection: EscSelection | None = None
        self._logger = logging.getLogger(__name__)

    @property
    def active(self) -> bool:
        """Return whether the shared simulation task is running."""
        return self._task is not None and not self._task.done()

    def status_payload(self) -> tuple[list[str | None], dict[str, Any]]:
        """Observe telemetry and return the serialized status contract."""
        if (
            self.update.stage == EscFirmwareUpdateStage.AWAITING_TELEMETRY
            and self.update.target_version is not None
            and self.update.target_version in self.versions
        ):
            self.update.stage = EscFirmwareUpdateStage.SUCCEEDED
        return (
            list(self.versions),
            self.update.model_dump(by_alias=True, mode="json"),
        )

    async def scan(self) -> dict[str, Any] | None:
        """Pretend to look at the ESCs and return the escScan message."""
        if (
            self.active
            or self.update.stage == EscFirmwareUpdateStage.AWAITING_TELEMETRY
        ):
            return None
        self.update = EscFirmwareUpdate(
            active=True, stage=EscFirmwareUpdateStage.PREFLIGHT
        )
        await asyncio.sleep(self.flash_duration_seconds)
        self.update = EscFirmwareUpdate()
        reports = [
            EscReport(
                slot,
                EscState.NOT_DETECTED if board is None else EscState.DETECTED,
                EscEngine.AM32,
                0x1F,
                board=board,
            )
            for slot, board in enumerate(self._boards)
        ]
        scan = describe_scan(reports, _BUNDLE, self._chosen)
        return {
            "type": "escScan",
            "payload": scan.model_dump(by_alias=True, mode="json"),
        }

    async def start(
        self, send_message: MockMessageSender, selection: EscSelection | None = None
    ) -> bool:
        """Start one shared update, rejecting any overlapping request."""
        if self.active or (selection is not None and not any(selection.images)):
            return False
        self._selection = selection
        self._task = asyncio.create_task(self._run(send_message))
        return True

    async def shutdown(self) -> None:
        """Cancel and await the shared simulation task."""
        if not self.active or self._task is None:
            return
        _ = self._task.cancel()
        _ = await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self, send_message: MockMessageSender) -> None:
        try:
            self.update = EscFirmwareUpdate(
                active=True,
                stage=EscFirmwareUpdateStage.PREFLIGHT,
                target_version=TARGET_VERSION,
            )
            start_time = time.monotonic()
            last_percent = -1

            while True:
                elapsed = time.monotonic() - start_time
                percent = min(
                    PERCENT_COMPLETE,
                    int((elapsed / self.flash_duration_seconds) * PERCENT_COMPLETE),
                )
                if percent != last_percent:
                    last_percent = percent
                    motor = None
                    if percent >= ESC_UPLOAD_PERCENT:
                        motor = min(
                            ESC_COUNT - 1,
                            ((percent - ESC_UPLOAD_PERCENT) * ESC_COUNT)
                            // ESC_PROGRAM_PERCENT,
                        )
                    self.update.stage = (
                        EscFirmwareUpdateStage.UPLOADING
                        if motor is None
                        else EscFirmwareUpdateStage.PROGRAMMING
                    )
                    self.update.progress = percent
                    self.update.current_esc = None if motor is None else motor + 1
                    await self._send_message(
                        send_message, self._progress_toast(percent, motor)
                    )

                if percent >= PERCENT_COMPLETE:
                    break
                await asyncio.sleep(0.05)

            self.update.active = False
            self.update.stage = EscFirmwareUpdateStage.AWAITING_TELEMETRY
            self.update.progress = PERCENT_COMPLETE
            self.update.current_esc = None
            self._store_selection()
            await self._send_message(send_message, self._success_toast())
            self._logger.info("Mock ESC firmware flash complete")
        except asyncio.CancelledError:
            self.update.active = False
            self.update.stage = EscFirmwareUpdateStage.FAILED
            self.update.error = "Mock update cancelled"
            raise
        except Exception:
            self.update.active = False
            self.update.stage = EscFirmwareUpdateStage.FAILED
            self.update.error = "Mock update failed"
            self._logger.exception("Error in mock ESC firmware flash")

    def _store_selection(self) -> None:
        if self._selection is None:
            self.versions = [TARGET_VERSION] * ESC_COUNT
            return
        for slot, image in enumerate(self._selection.images):
            if image is not None:
                self.versions[slot] = TARGET_VERSION
                self._boards[slot] = _BUNDLE.images[image].board
                if slot + 1 in self._selection.chosen_by_hand:
                    self._chosen[slot] = [image]

    async def _send_message(
        self, send_message: MockMessageSender, message: dict[str, Any]
    ) -> None:
        """Send a best-effort toast without coupling state to one client socket."""
        try:
            await send_message(message)
        except Exception:
            self._logger.debug(
                "Could not send mock ESC update toast to the initiating client",
                exc_info=True,
            )

    @staticmethod
    def _progress_toast(percent: int, motor: int | None) -> dict[str, Any]:
        return {
            "type": "showToast",
            "payload": {
                "identifier": ESC_FLASH_TOAST_ID,
                "variant": "loading",
                "content": {
                    "messageKey": "toasts_esc_flash_in_progress",
                    "messageArgs": {"percent": percent},
                    "descriptionKey": (
                        "toasts_esc_flash_uploading"
                        if motor is None
                        else "toasts_esc_flash_motor_progress"
                    ),
                    "descriptionArgs": (
                        None
                        if motor is None
                        else {"esc": motor + 1, "total": ESC_COUNT}
                    ),
                },
                "action": None,
            },
        }

    @staticmethod
    def _success_toast() -> dict[str, Any]:
        return {
            "type": "showToast",
            "payload": {
                "identifier": ESC_FLASH_TOAST_ID,
                "variant": "success",
                "content": {"messageKey": "toasts_esc_flash_success"},
                "action": None,
            },
        }

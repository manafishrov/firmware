"""WebSocket MCU handlers for the ROV firmware."""

import asyncio
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Timer
from typing import cast

from ... import pico_bootsel, pico_recovery
from ...constants import FLASH_TOAST_ID
from ...log import log_error, log_info, log_warn
from ...models.config import McuBoard
from ...models.toast import ToastContent
from ...motor_safety import disruptive_motor_operation_blocker
from ...rov_state import RovState
from ...toast import toast_error, toast_loading, toast_success
from ...version import is_valid_semver, semver_sort_key


_BOARD_PREFIXES: dict[McuBoard, str] = {
    McuBoard.PICO: "pico",
    McuBoard.PICO2: "pico2",
}
_COMPLETE_PERCENT = 100
_USB_DEVICES_PATH = Path("/sys/bus/usb/devices")
_RASPBERRY_PI_USB_VENDOR_ID = "2e8a"
# picotool writes any image to any chip, so a Pico 2 image loaded onto a Pico
# (or vice versa) verifies fine but never boots. These product IDs identify the
# attached chip both in BOOTSEL and while running Pico SDK USB stdio.
_USB_PRODUCT_BOARDS: dict[str, McuBoard] = {
    "0003": McuBoard.PICO,  # RP2040 BOOTSEL
    "000a": McuBoard.PICO,  # Pico SDK CDC on RP2040
    "000f": McuBoard.PICO2,  # RP2350 BOOTSEL
    "0009": McuBoard.PICO2,  # Pico SDK CDC on RP2350
}


_BOOTSEL_PRODUCT_IDS = frozenset({"0003", "000f"})


def _raspberry_pi_product_ids(devices_path: Path) -> list[str]:
    product_ids: list[str] = []
    for device in devices_path.glob("*"):
        try:
            vendor_id = (device / "idVendor").read_text().strip().lower()
            product_id = (device / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if vendor_id == _RASPBERRY_PI_USB_VENDOR_ID:
            product_ids.append(product_id)
    return product_ids


def detect_connected_mcu_boards(
    devices_path: Path = _USB_DEVICES_PATH,
) -> list[McuBoard]:
    """Identify attached Pico boards from their USB vendor/product IDs."""
    return [
        _USB_PRODUCT_BOARDS[product_id]
        for product_id in _raspberry_pi_product_ids(devices_path)
        if product_id in _USB_PRODUCT_BOARDS
    ]


def bootsel_mcu_attached(devices_path: Path = _USB_DEVICES_PATH) -> bool:
    """Return whether a Pico is waiting in BOOTSEL mode for firmware."""
    return any(
        product_id in _BOOTSEL_PRODUCT_IDS
        for product_id in _raspberry_pi_product_ids(devices_path)
    )


def _target_error(board: McuBoard) -> str | None:
    detected = detect_connected_mcu_boards()
    if len(detected) != 1:
        return "Connect exactly one Pico to the Pi and retry the Pico update."
    if detected[0] != board:
        return f"Select {detected[0].value} as the MCU board and flash again."
    return None


def mcu_versions_match(reported: str, bundled: str) -> bool:
    """Compare the MCU's live release identity with a bundled version."""
    return reported == bundled and is_valid_semver(reported)


def mcu_update_required(reported: str, bundled: str) -> bool:
    """Return whether the bundled image still needs to be loaded on the board."""
    return not mcu_versions_match(reported, bundled)


def resolve_mcu_firmware(board: McuBoard) -> tuple[Path, str] | None:
    """Resolve the versioned .uf2 firmware path and version for a board.

    Returns:
        ``(path, version)`` or ``None`` if no firmware file found.
    """
    prefix = _BOARD_PREFIXES[board]
    mcu_dir = Path.home() / "mcu-firmware"
    candidates: list[tuple[Path, str]] = []
    for firmware_path in mcu_dir.glob(f"{prefix}-v*.uf2"):
        match = re.match(rf"^{re.escape(prefix)}-v(.+)\.uf2$", firmware_path.name)
        if match is not None and is_valid_semver(match.group(1)):
            candidates.append((firmware_path, match.group(1)))
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: semver_sort_key(candidate[1]))


def _report_flash_error(
    message: str,
    *,
    show_toasts: bool,
    unexpected: bool = False,
    toast_identifier: str = FLASH_TOAST_ID,
) -> None:
    log_error(message)
    if show_toasts:
        toast_error(
            identifier=toast_identifier,
            content=ToastContent(
                message_key=(
                    "toasts_flash_unexpected_error"
                    if unexpected
                    else "toasts_flash_failed"
                ),
                description=(
                    "The Pico did not enter BOOTSEL mode. Hold BOOTSEL while "
                    "reconnecting its USB cable, then release the button and retry the Pico update."
                    if "no accessible RP-series devices in BOOTSEL mode" in message
                    else message
                    if "\n" not in message
                    else pico_recovery.RECOVERY_REASON
                ),
            ),
            action=None,
        )


def _resolve_picotool_path() -> str | None:
    configured_path = os.environ.get("PICOTOOL_PATH")
    if configured_path:
        picotool_path = Path(configured_path)
        if picotool_path.is_file():
            return str(picotool_path)
        log_warn(f"Configured PICOTOOL_PATH does not exist: {configured_path}")

    return shutil.which("picotool")


def _process_flash_output(
    process: subprocess.Popen[str], toast_identifier: str, show_toasts: bool
) -> tuple[int, str, bool]:
    if process.stdout is None:
        return -1, "", False

    all_output: list[str] = []
    percent = 0
    verification_reached_100 = False
    verification_succeeded = False
    while True:
        output = process.stdout.readline()
        if output == "" and process.poll() is not None:
            break
        if output:
            line = output.rstrip()
            all_output.append(line)
            percent = _update_load_progress(
                line,
                percent,
                toast_identifier,
                show_toasts=show_toasts,
            )
            verification_reached_100, verification_succeeded = (
                _update_verification_status(
                    line,
                    verification_reached_100,
                    verification_succeeded,
                )
            )

    return (
        cast(int, process.poll()),
        "\n".join(all_output),
        verification_succeeded,
    )


def _picotool_progress(line: str, prefix: str) -> int | None:
    if prefix not in line:
        return None
    match = re.search(r"(\d+)%", line)
    return int(match.group(1)) if match else None


def _update_load_progress(
    line: str,
    percent: int,
    toast_identifier: str,
    *,
    show_toasts: bool,
) -> int:
    new_percent = _picotool_progress(line, "Loading into Flash:")
    if new_percent is None or new_percent == percent:
        return percent
    if show_toasts:
        toast_loading(
            identifier=toast_identifier,
            content=ToastContent(
                message_key="toasts_flash_in_progress",
                message_args={"percent": new_percent},
            ),
            action=None,
        )
    return new_percent


def _update_verification_status(
    line: str,
    reached_100: bool,
    succeeded: bool,
) -> tuple[bool, bool]:
    verification_percent = _picotool_progress(line, "Verifying Flash:")
    if verification_percent is not None and verification_percent >= _COMPLETE_PERCENT:
        reached_100 = True
    if reached_100 and line.strip() == "OK":
        succeeded = True
    return reached_100, succeeded


def _load_firmware(
    picotool: str,
    firmware: Path,
    toast_identifier: str,
    show_toasts: bool,
    *,
    target: list[str] | None = None,
) -> tuple[int, str, bool]:
    process = subprocess.Popen(  # noqa: S603
        [picotool, "load", *(target or ["-f"]), "-v", "-x", str(firmware)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    # Never leave a wedged USB command holding the maintenance lock forever.
    timeout = Timer(90, process.kill)
    timeout.start()
    try:
        with process:
            return _process_flash_output(process, toast_identifier, show_toasts)
    finally:
        timeout.cancel()


def _flash_with_recovery(
    board: McuBoard,
    picotool: str,
    firmware: Path,
    toast_identifier: str,
    show_toasts: bool,
) -> tuple[int, str, bool]:
    pico = pico_bootsel.isolated_pico() if board == McuBoard.PICO else None
    result = _load_firmware(picotool, firmware, toast_identifier, show_toasts)
    rc, output, verified = result
    if (
        rc == 0
        or verified
        or pico is None
        or not pico_bootsel.failed_handoff(output, pico)
    ):
        return result

    log_warn(
        "Pico did not enter BOOTSEL. Checking USB isolation for one recovery attempt."
    )
    try:
        target = pico_bootsel.recover_bootsel(pico, picotool)
    except (OSError, subprocess.SubprocessError) as error:
        log_warn(f"Pico BOOTSEL recovery unavailable: {error}")
        return result
    if target is None:
        return result
    log_info("Verified Pico flash identity in BOOTSEL. Retrying the bundled image.")
    return _load_firmware(
        picotool, firmware, toast_identifier, show_toasts, target=target
    )


async def _run_flash(
    board: McuBoard,
    picotool: str,
    firmware: Path,
    toast_identifier: str,
    show_toasts: bool,
) -> tuple[int, str, bool]:
    # A cancelled WebSocket handler cannot stop a hardware write in the worker.
    # Keep motor output inhibited and the flash lock held until it returns.
    worker = asyncio.create_task(
        asyncio.to_thread(
            _flash_with_recovery,
            board,
            picotool,
            firmware,
            toast_identifier,
            show_toasts,
        )
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


async def _guarded_flash(  # noqa: PLR0913 - keep the worker arguments explicit
    state: RovState,
    board: McuBoard,
    picotool_path: str,
    firmware: Path,
    toast_identifier: str,
    show_toasts: bool,
) -> tuple[int, str, bool]:
    was_pending = state.pico_recovery_required
    pico_recovery.set_pending(True)
    state.pico_recovery_required = True
    rc, output, verified = await _run_flash(
        board, picotool_path, firmware, toast_identifier, show_toasts
    )

    # Only a confirmed pre-write handoff failure can restore a
    # previously working board without fresh read-back evidence.
    if verified or (
        not was_pending and rc != 0 and pico_bootsel.before_write_failure(output)
    ):
        pico_recovery.set_pending(False)
        state.pico_recovery_required = False
    return rc, output, verified


async def flash_mcu_firmware(  # noqa: PLR0911 - each flash phase has a fail-closed exit
    state: RovState,
    board: McuBoard,
    *,
    show_toasts: bool = True,
    toast_identifier: str = FLASH_TOAST_ID,
) -> bool:
    """Flash MCU firmware for the given board.

    Args:
        state: The ROV state.
        board: The board-specific firmware target to flash.
        show_toasts: Whether to show UI toasts for progress/result.
        toast_identifier: Toast identifier to update while flashing.

    Returns:
        True if flash succeeded, False otherwise.
    """
    if state.mcu_flash_lock.locked():
        log_warn("Ignoring MCU flash request because another flash is already running.")
        return False

    # ESC recovery runs through the Pico, so a Pico that needs firmware must
    # stay flashable. The host recovery journal keeps output locked meanwhile.
    blocker = disruptive_motor_operation_blocker(
        state, allow_esc_recovery=True, allow_pico_recovery=True
    )
    if blocker is not None:
        _report_flash_error(
            f"Firmware flash is blocked because {blocker}.",
            show_toasts=show_toasts,
            toast_identifier=toast_identifier,
        )
        return False

    async with state.mcu_flash_lock:
        resolved = resolve_mcu_firmware(board)
        if resolved is None:
            _report_flash_error(
                f"Firmware flash failed: no firmware file found for {board.value}",
                show_toasts=show_toasts,
                toast_identifier=toast_identifier,
            )
            return False
        firmware_path, _firmware_version = resolved
        if reason := _target_error(board):
            _report_flash_error(
                reason,
                show_toasts=show_toasts,
                toast_identifier=toast_identifier,
            )
            return False
        picotool_path = _resolve_picotool_path()

        log_info(f"Flashing firmware '{board.value}' from {firmware_path}")
        try:
            if picotool_path is None:
                _report_flash_error(
                    "Firmware flash failed: picotool not found",
                    show_toasts=show_toasts,
                    toast_identifier=toast_identifier,
                )
                return False

            state.mcu_flashing = True
            state.system_status.thruster_control_ready = False
            state.thrusters.direction_vector = None
            rc, output, verification_succeeded = await _guarded_flash(
                state,
                board,
                picotool_path,
                firmware_path,
                toast_identifier,
                show_toasts,
            )
            if verification_succeeded:
                if rc != 0:
                    log_warn(
                        f"picotool returned {rc} after verifying the flashed image; "
                        "the execute/reconnect step failed."
                    )
                    _report_flash_error(
                        "Pico firmware verified but could not start. Reconnect the Pico and retry.",
                        show_toasts=show_toasts,
                        toast_identifier=toast_identifier,
                    )
                    return False
                log_info("Firmware flash succeeded.")
                if show_toasts:
                    toast_success(
                        identifier=toast_identifier,
                        content=ToastContent(message_key="toasts_flash_success"),
                        action=None,
                    )
                return True

            _report_flash_error(
                f"Firmware flash failed (rc={rc}):\n{output}",
                show_toasts=show_toasts,
                toast_identifier=toast_identifier,
            )
            return False
        except Exception as ex:
            _report_flash_error(
                f"Unexpected firmware flash error: {ex}",
                show_toasts=show_toasts,
                unexpected=True,
                toast_identifier=toast_identifier,
            )
            return False
        finally:
            state.mcu_flashing = False


async def handle_flash_mcu_firmware(
    state: RovState,
    payload: McuBoard,
) -> None:
    """Handle flashing MCU firmware from websocket command."""
    _ = await flash_mcu_firmware(state, payload, show_toasts=True)

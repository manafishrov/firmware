"""Durable recovery journal for interrupted ESC firmware transactions."""

import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .constants import NUM_MOTORS


_RECOVERY_JOURNAL_PATH = (
    Path.home() / ".local" / "state" / "manafish" / "esc-firmware-update.json"
)
_CHOSEN_BOARDS_PATH = _RECOVERY_JOURNAL_PATH.with_name("esc-chosen-boards.json")


def recovery_journal_exists() -> bool:
    """Return whether an earlier ESC transaction may have reached COMMIT."""
    return _RECOVERY_JOURNAL_PATH.exists()


def _fsync_directory(path: Path) -> None:
    directory_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _write_durably(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as file:
            json.dump(payload, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        temporary_path.replace(path)
        _fsync_directory(path.parent)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def failed_esc_slots() -> set[int]:
    """Read known partial writes, using zero-based slots like the Pico."""
    try:
        journal = json.loads(_RECOVERY_JOURNAL_PATH.read_bytes())
    except FileNotFoundError:
        return set()
    except ValueError as error:
        msg = "Cannot read ESC recovery journal"
        raise OSError(msg) from error
    slots = journal.get("failedSlots", []) if isinstance(journal, dict) else None
    msg = "Invalid ESC slots in recovery journal"
    if not isinstance(slots, list):
        raise OSError(msg)
    result: set[int] = set()
    for slot in slots:
        if type(slot) is not int or not 0 <= slot < NUM_MOTORS:
            raise OSError(msg)
        result.add(slot)
    return result


def mark_recovery_required(
    target_version: str | None,
    *,
    slots: tuple[int, ...] = (),
) -> None:
    """Durably record that normal motor output must stay blocked."""
    failed = failed_esc_slots().union(slots)
    path = _RECOVERY_JOURNAL_PATH
    payload: dict[str, Any] = {
        "schemaVersion": 1,
        "phase": "commit",
        "targetVersion": target_version,
        "failedSlots": sorted(failed),
    }
    _write_durably(path, payload)


def clear_recovery_required() -> None:
    """Durably clear the recovery journal after a verified safe outcome."""
    path = _RECOVERY_JOURNAL_PATH
    if not path.exists():
        return
    path.unlink()
    _fsync_directory(path.parent)


def chosen_esc_images() -> dict[int, str]:
    """Return the images the user chose, by zero-based slot.

    After such a flash the ESC reports the chosen board, right or wrong. Without this
    record the ROV would trust that name, and a wrong choice could not be corrected.
    """
    try:
        images = json.loads(_CHOSEN_BOARDS_PATH.read_bytes())["images"]
        return {int(slot): str(image) for slot, image in images.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def record_flashed_image(
    slots: tuple[int, ...], image: str, *, chosen_by_hand: bool
) -> None:
    """Remember whether the user or the ESC named the board in these slots."""
    images = chosen_esc_images()
    before = dict(images)
    for slot in slots:
        if chosen_by_hand:
            images[slot] = image
        elif images.get(slot) != image:
            _ = images.pop(slot, None)
    if images != before:
        payload = {"images": {str(slot): name for slot, name in images.items()}}
        _write_durably(_CHOSEN_BOARDS_PATH, payload)

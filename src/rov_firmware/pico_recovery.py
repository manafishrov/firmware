"""Persist Pico output inhibition independently of any ESC recovery."""

import os
from pathlib import Path


_MARKER = Path.home() / ".local" / "state" / "manafish" / "pico-update-pending"
RECOVERY_REASON = (
    "Pico firmware verification is incomplete. Retry the Pico update in Firmware settings. "
    "If it cannot connect, hold BOOTSEL while reconnecting the Pico USB cable, "
    "then release it and retry."
)


def pending() -> bool:
    """A crash at any point after creating this marker requires verification."""
    return _MARKER.exists()


def set_pending(required: bool) -> None:
    """Sync the directory entry before starting a write or releasing control."""
    _MARKER.parent.mkdir(parents=True, exist_ok=True)
    if required:
        _MARKER.touch()
    else:
        _MARKER.unlink(missing_ok=True)
    directory = os.open(_MARKER.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)

"""ESC boards and firmware images, as exchanged with the desktop app."""

from enum import StrEnum
from typing import Annotated

from pydantic import Field

from ..constants import NUM_MOTORS
from .base import CamelCaseModel


class EscEngine(StrEnum):
    """The firmware projects our images are built from."""

    AM32 = "am32"
    BLUEJAY = "bluejay"


class EscState(StrEnum):
    """What the ROV could find out about one ESC."""

    ABSENT = "absent"
    DETECTED = "detected"
    NOT_DETECTED = "notDetected"
    UNSUPPORTED = "unsupported"


class EscBoard(CamelCaseModel):
    """One ESC and the image that belongs on it."""

    esc: int
    state: EscState
    engine: EscEngine | None = None
    board: str | None = None
    # Images fit an ESC only if their layout is the same.
    layout: str | None = None
    image: str | None = None
    # The last flash used an image the user chose, so the board may be another one.
    chosen_by_hand: bool = False
    interrupted: bool = False


class EscImageOption(CamelCaseModel):
    """An image the app can offer for an ESC."""

    id: str
    board: str
    name: str | None
    tested: bool
    layout: str


class EscScan(CamelCaseModel):
    """Every ESC, and the images that fit at least one of them."""

    version: str
    escs: list[EscBoard]
    images: list[EscImageOption]


class EscSelection(CamelCaseModel):
    """The image to flash to each ESC, or None to leave it alone."""

    images: Annotated[
        list[str | None], Field(min_length=NUM_MOTORS, max_length=NUM_MOTORS)
    ]
    # What each ESC called itself when the user decided.
    reported: Annotated[
        list[str | None], Field(min_length=NUM_MOTORS, max_length=NUM_MOTORS)
    ]
    # ESCs, counted from 1, whose board the user named and not the ESC.
    chosen_by_hand: list[int] = Field(default_factory=list)

"""Decides which image goes to which ESC."""

from collections.abc import Mapping
from dataclasses import dataclass

from .esc_bundle import EscBundle, EscImage
from .models.esc import (
    EscBoard,
    EscEngine,
    EscImageOption,
    EscScan,
    EscSelection,
    EscState,
)


# Application size by what the bootloader says about the chip. An image fits if it
# has exactly this size.
_CHIP_SIZES = {
    (EscEngine.AM32, 0x1F): 27648,
    (EscEngine.AM32, 0x35): 59392,
    (EscEngine.AM32, 0x15): 40960,
    (EscEngine.BLUEJAY, 0xB2): 7168,
    (EscEngine.BLUEJAY, 0xB5): 12800,
}


class EscPlanError(RuntimeError):
    """Raised when a selection cannot be flashed safely."""


@dataclass(frozen=True)
class EscReport:
    """What the Pico read from one ESC."""

    slot: int
    state: EscState
    engine: EscEngine | None = None
    chip: int = 0
    interrupted: bool = False
    board: str | None = None


@dataclass(frozen=True)
class EscJob:
    """One image and the zero-based ESC slots it goes to."""

    image: EscImage
    slots: tuple[int, ...]
    chosen_by_hand: bool


def _layout(engine: EscEngine, size: int) -> str:
    return f"{engine}:{size}"


def describe_scan(
    reports: list[EscReport], bundle: EscBundle, chosen: Mapping[int, list[str]]
) -> EscScan:
    """Match every ESC to its image, and list the images it could take instead."""
    escs = []
    for report in reports:
        size = (
            None
            if report.engine is None
            else _CHIP_SIZES.get((report.engine, report.chip))
        )
        image = bundle.find(report.engine, report.board)
        if image is not None and image.size != size:
            image = None
        state = report.state
        if state == EscState.DETECTED and image is None:
            state = EscState.NOT_DETECTED
        escs.append(
            EscBoard(
                esc=report.slot + 1,
                state=state,
                engine=report.engine,
                board=report.board,
                layout=(
                    None
                    if report.engine is None or size is None
                    else _layout(report.engine, size)
                ),
                image=None if image is None else image.id,
                chosen_by_hand=image is not None
                and image.id in chosen.get(report.slot, []),
                interrupted=report.interrupted,
            )
        )
    layouts = {esc.layout for esc in escs}
    images = [
        EscImageOption(
            id=image.id,
            board=image.board,
            name=image.name,
            tested=image.tested,
            layout=_layout(image.engine, image.size),
        )
        for image in bundle.images.values()
        if _layout(image.engine, image.size) in layouts
    ]
    return EscScan(version=bundle.version, escs=escs, images=images)


def select_tested_boards(scan: EscScan) -> EscSelection:
    """Choose for apps that cannot: every ESC, if all are boards we have tested."""
    tested = {image.id for image in scan.images if image.tested}
    unknown = [
        str(esc.esc)
        for esc in scan.escs
        if esc.state != EscState.ABSENT and esc.image not in tested
    ]
    if unknown:
        msg = (
            f"ESC {', '.join(unknown)} is not a board we have tested. "
            "Update the Manafish app to choose its firmware"
        )
        raise EscPlanError(msg)
    return EscSelection(
        images=[esc.image for esc in scan.escs],
        reported=[esc.board for esc in scan.escs],
    )


def plan_jobs(
    selection: EscSelection, scan: EscScan, bundle: EscBundle
) -> list[EscJob]:
    """Group the chosen images into jobs, refusing any that does not belong.

    The user can only name a board that did not name itself. An ESC that reports
    another board than the chosen one was replaced, or the choice is wrong.
    """
    jobs: dict[tuple[str, bool], list[int]] = {}
    for esc, image_id, reported in zip(
        scan.escs, selection.images, selection.reported, strict=True
    ):
        if image_id is None:
            continue
        image = bundle.images.get(image_id)
        if image is None:
            msg = f"There is no ESC firmware called {image_id}"
            raise EscPlanError(msg)
        if esc.layout is None:
            msg = f"ESC {esc.esc} did not respond, or is not a kind we support"
            raise EscPlanError(msg)
        if esc.board != reported:
            msg = f"ESC {esc.esc} is not the one that was found before. Check the ESCs again"
            raise EscPlanError(msg)
        if _layout(image.engine, image.size) != esc.layout:
            msg = (
                f"The firmware for {image.board} does not fit the chip of ESC {esc.esc}"
            )
            raise EscPlanError(msg)
        by_hand = esc.image != image_id
        if by_hand and esc.image is not None and not esc.chosen_by_hand:
            msg = f"ESC {esc.esc} is a {esc.board}, not a {image.board}. Check the ESCs again"
            raise EscPlanError(msg)
        if by_hand and esc.esc not in selection.chosen_by_hand:
            msg = f"ESC {esc.esc} does not say that it is a {image.board}"
            raise EscPlanError(msg)
        jobs.setdefault((image_id, by_hand), []).append(esc.esc - 1)
    if not jobs:
        msg = "No ESC was selected"
        raise EscPlanError(msg)
    return [
        EscJob(bundle.images[image_id], tuple(slots), by_hand)
        for (image_id, by_hand), slots in jobs.items()
    ]

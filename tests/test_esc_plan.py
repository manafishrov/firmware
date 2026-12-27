from dataclasses import replace
import hashlib
import json

import pytest

from rov_firmware import esc_bundle, esc_recovery
from rov_firmware.esc_bundle import EscBundleError, load_esc_bundle
from rov_firmware.esc_plan import (
    EscPlanError,
    EscReport,
    describe_scan,
    plan_jobs,
    select_tested_boards,
)
from rov_firmware.models.esc import EscEngine, EscSelection, EscState


AM60 = "am32/SKYSTARS_AM60_V2_F421"
F60 = "am32/SKYSTARS_F60_F421"
G071 = "am32/BOARD_G071"
BLUEJAY = "bluejay/A_H_05"
SIZES = {AM60: 27648, F60: 27648, G071: 59392, BLUEJAY: 7168}


@pytest.fixture
def folder(tmp_path):
    images = []
    for name, size in SIZES.items():
        engine, board = name.split("/")
        data = board.encode().ljust(size, b"\xff")
        (tmp_path / board).write_bytes(data)
        images.append(
            {
                "engine": engine,
                "board": board,
                "name": "AM60" if name == AM60 else None,
                "mcu": "",
                "tested": name == AM60,
                "file": board,
                "size": size,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    manifest = {"schemaVersion": 1, "version": "3.0.0", "images": images}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


@pytest.fixture
def bundle(folder):
    return load_esc_bundle(folder)


AM60_ESC = EscReport(0, EscState.DETECTED, EscEngine.AM32, 0x1F, board=AM60[5:])


def _scan(bundle, *reports, chosen=None):
    bank = [
        replace(reports[slot], slot=slot)
        if slot < len(reports)
        else EscReport(slot, EscState.ABSENT)
        for slot in range(8)
    ]
    return describe_scan(bank, bundle, chosen or {})


def _pad(values):
    return [*values, *[None] * (8 - len(values))]


def _select(*images, by_hand=(), reported=(AM60[5:],)):
    return EscSelection(
        images=_pad(images), chosen_by_hand=list(by_hand), reported=_pad(reported)
    )


def test_bundle_refuses_damaged_images_and_newer_formats(folder, bundle):
    assert bundle.images[AM60].read().startswith(b"SKYSTARS_AM60")
    (folder / AM60[5:]).write_bytes(b"x" * 27648)
    with pytest.raises(EscBundleError, match="damaged"):
        bundle.images[AM60].read()
    (folder / "manifest.json").write_text('{"schemaVersion": 2}')
    with pytest.raises(EscBundleError, match="newer ROV firmware"):
        load_esc_bundle(folder)
    (folder / "manifest.json").write_text("[]")
    with pytest.raises(EscBundleError, match="No valid"):
        load_esc_bundle(folder)


def test_missing_bundle_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(esc_bundle, "BUNDLE_DIR", tmp_path / "missing")
    with pytest.raises(EscBundleError, match="No valid"):
        load_esc_bundle()


def test_scan_offers_only_images_that_fit(bundle):
    scan = _scan(
        bundle, AM60_ESC, replace(AM60_ESC, board=None, state=EscState.NOT_DETECTED)
    )
    assert [image.id for image in scan.images] == [AM60, F60]
    assert (scan.escs[0].image, scan.escs[1].image) == (AM60, None)
    assert scan.escs[1].layout == scan.images[0].layout
    assert scan.escs[2].state == EscState.ABSENT and scan.escs[2].layout is None


def test_board_without_an_image_counts_as_not_detected(bundle):
    scan = _scan(bundle, replace(AM60_ESC, board="NEW_BOARD_F421"))
    assert scan.escs[0].state == EscState.NOT_DETECTED
    assert scan.escs[0].board == "NEW_BOARD_F421"
    # The name matches an image, but the chip does not.
    scan = _scan(bundle, replace(AM60_ESC, chip=0x35))
    assert scan.escs[0].state == EscState.NOT_DETECTED


def test_boards_are_grouped_by_image(bundle):
    bluejay = EscReport(0, EscState.DETECTED, EscEngine.BLUEJAY, 0xB2, board="A_H_05")
    scan = _scan(bundle, AM60_ESC, bluejay, AM60_ESC)
    reported = (AM60[5:], "A_H_05", AM60[5:])
    jobs = plan_jobs(_select(AM60, BLUEJAY, AM60, reported=reported), scan, bundle)
    assert [(job.image.id, job.slots, job.chosen_by_hand) for job in jobs] == [
        (AM60, (0, 2), False),
        (BLUEJAY, (1,), False),
    ]


@pytest.mark.parametrize(
    ("selection", "error"),
    [
        (_select(), "No ESC was selected"),
        (_select("am32/NOTHING"), "no ESC firmware called"),
        (_select(F60), "is a SKYSTARS_AM60_V2_F421, not a SKYSTARS_F60_F421"),
        (_select(F60, by_hand=[1]), "is a SKYSTARS_AM60_V2_F421, not a"),
        (_select(None, AM60), "does not say that it is a SKYSTARS_AM60"),
        (_select(None, G071, by_hand=[2]), "does not fit the chip of ESC 2"),
        (_select(None, BLUEJAY, by_hand=[2]), "does not fit the chip of ESC 2"),
        (_select(None, None, AM60, by_hand=[3]), "did not respond"),
        (_select(AM60, reported=(None,)), "not the one that was found before"),
        (
            _select(None, AM60, by_hand=[2], reported=(None, F60[5:])),
            "not the one that was found before",
        ),
        (_select(None, None, None, AM60, by_hand=[4]), "did not respond"),
    ],
)
def test_images_that_do_not_belong_are_refused(bundle, selection, error):
    unnamed = replace(AM60_ESC, board=None, state=EscState.NOT_DETECTED)
    unsupported = EscReport(0, EscState.UNSUPPORTED)
    scan = _scan(bundle, AM60_ESC, unnamed, unsupported)
    with pytest.raises(EscPlanError, match=error):
        plan_jobs(selection, scan, bundle)


@pytest.mark.usefixtures("rov_state")
def test_wrong_choice_can_be_corrected(bundle):
    unnamed = replace(AM60_ESC, board=None, state=EscState.NOT_DETECTED)
    jobs = plan_jobs(
        _select(F60, by_hand=[1], reported=()), _scan(bundle, unnamed), bundle
    )
    assert jobs[0].chosen_by_hand
    esc_recovery.record_flashed_image((0,), F60, chosen_by_hand=True)

    # Now the ESC says it is an F60, but only because the user said so.
    chosen = esc_recovery.chosen_esc_images()
    scan = _scan(bundle, replace(AM60_ESC, board=F60[5:]), chosen=chosen)
    assert scan.escs[0].chosen_by_hand
    correction = _select(AM60, by_hand=[1], reported=(F60[5:],))
    assert plan_jobs(correction, scan, bundle)[0].chosen_by_hand
    # The same decision does not count for an ESC that took its place.
    with pytest.raises(EscPlanError, match="not the one that was found"):
        plan_jobs(correction, _scan(bundle, unnamed, chosen=chosen), bundle)

    # If correcting it fails before anything is written, it can still be corrected.
    esc_recovery.record_flashed_image((0,), AM60, chosen_by_hand=True)
    for board in (F60, AM60):
        report = replace(AM60_ESC, board=board[5:])
        chosen = esc_recovery.chosen_esc_images()
        assert _scan(bundle, report, chosen=chosen).escs[0].chosen_by_hand
    esc_recovery.record_flashed_image((0,), BLUEJAY, chosen_by_hand=False)
    esc_recovery.record_flashed_image((0,), F60, chosen_by_hand=True)

    # Updating it again changes nothing about that. Another board does.
    esc_recovery.record_flashed_image((0,), F60, chosen_by_hand=False)
    assert esc_recovery.chosen_esc_images() == {0: [F60]}
    esc_recovery.record_flashed_image((0,), BLUEJAY, chosen_by_hand=False)
    assert esc_recovery.chosen_esc_images() == {}


def test_older_apps_flash_only_tested_boards(bundle):
    assert select_tested_boards(_scan(bundle, AM60_ESC)).images == [AM60] + [None] * 7
    for other in (F60[5:], None):
        with pytest.raises(EscPlanError, match=r"ESC 2 is not a board we have tested"):
            select_tested_boards(
                _scan(bundle, AM60_ESC, replace(AM60_ESC, board=other))
            )

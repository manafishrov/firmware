import asyncio
from pathlib import Path

import pytest

from rov_firmware import pico_recovery
from rov_firmware.models.config import McuBoard
from rov_firmware.rov_state import RovState
from rov_firmware.websocket.receive import mcu


def test_resolve_mcu_firmware_selects_latest_semver(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    firmware_dir = tmp_path / "mcu-firmware"
    firmware_dir.mkdir()
    old = firmware_dir / "pico-v1.0.2.uf2"
    prerelease = firmware_dir / "pico-v1.0.3-rc.1.uf2"
    old.touch()
    prerelease.touch()

    assert mcu.resolve_mcu_firmware(McuBoard.PICO) == (prerelease, "1.0.3-rc.1")


def test_resolve_mcu_firmware_prefers_stable_for_same_core(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    firmware_dir = tmp_path / "mcu-firmware"
    firmware_dir.mkdir()
    (firmware_dir / "pico2-v1.0.3-rc.2.uf2").touch()
    stable = firmware_dir / "pico2-v1.0.3.uf2"
    stable.touch()

    assert mcu.resolve_mcu_firmware(McuBoard.PICO2) == (stable, "1.0.3")


def test_prerelease_bundle_requires_exact_live_version():
    assert mcu.mcu_versions_match("1.0.3-rc.1", "1.0.3-rc.1")
    assert not mcu.mcu_versions_match("1.0.3", "1.0.3-rc.1")
    assert not mcu.mcu_versions_match("1.0.2", "1.0.3-rc.1")


def test_prerelease_update_uses_live_version_without_marker():
    assert mcu.mcu_update_required("1.0.3", "1.0.3-rc.1")
    assert not mcu.mcu_update_required("1.0.3-rc.1", "1.0.3-rc.1")
    assert mcu.mcu_update_required("1.0.3", "1.0.3-rc.2")


def test_stable_same_core_replaces_reported_prerelease():
    assert mcu.mcu_update_required("1.0.3-rc.2", "1.0.3")
    assert not mcu.mcu_update_required("1.0.3", "1.0.3")


def test_legacy_rc_spelling_never_matches():
    assert not mcu.mcu_versions_match("1.0.3-rc1", "1.0.3-rc1")


def test_verification_requires_complete_progress_followed_by_ok():
    reached_100, succeeded = mcu._update_verification_status(
        "Verifying Flash: [==============================] 100%",
        reached_100=False,
        succeeded=False,
    )
    assert reached_100
    assert not succeeded

    reached_100, succeeded = mcu._update_verification_status(
        "  OK",
        reached_100=reached_100,
        succeeded=succeeded,
    )
    assert reached_100
    assert succeeded


def test_load_progress_is_tracked_without_a_toast_when_hidden(monkeypatch):
    toast_calls: list[None] = []
    monkeypatch.setattr(
        mcu, "toast_loading", lambda **_kwargs: toast_calls.append(None)
    )

    percent = mcu._update_load_progress(
        "Loading into Flash: [===============] 50%",
        0,
        "firmware-flash",
        show_toasts=False,
    )

    assert percent == 50
    assert toast_calls == []


def test_load_progress_emits_a_toast_when_visible(monkeypatch):
    toast_calls: list[dict] = []
    monkeypatch.setattr(
        mcu, "toast_loading", lambda **kwargs: toast_calls.append(kwargs)
    )

    percent = mcu._update_load_progress(
        "Loading into Flash: [===============] 50%",
        0,
        "firmware-flash",
        show_toasts=True,
    )

    assert percent == 50
    assert len(toast_calls) == 1
    assert toast_calls[0]["identifier"] == "firmware-flash"


def _add_usb_device(root: Path, name: str, vendor_id: str, product_id: str) -> None:
    device = root / name
    device.mkdir()
    (device / "idVendor").write_text(f"{vendor_id}\n")
    (device / "idProduct").write_text(f"{product_id}\n")


def test_detects_boards_from_bootsel_and_running_usb_ids(tmp_path):
    _add_usb_device(tmp_path, "usb1", "1d6b", "0002")
    _add_usb_device(tmp_path, "1-1.3", "2e8a", "0003")
    (tmp_path / "1-1.3-interface").mkdir()

    assert mcu.detect_connected_mcu_boards(tmp_path) == [McuBoard.PICO]

    _add_usb_device(tmp_path, "1-1.4", "2E8A", "0009")

    assert set(mcu.detect_connected_mcu_boards(tmp_path)) == {
        McuBoard.PICO,
        McuBoard.PICO2,
    }


def test_unknown_raspberry_pi_product_is_not_classified(tmp_path):
    _add_usb_device(tmp_path, "1-1.3", "2e8a", "1234")

    assert mcu.detect_connected_mcu_boards(tmp_path) == []


@pytest.mark.parametrize(
    "boards",
    [[], [McuBoard.PICO2], [McuBoard.PICO] * 2, [McuBoard.PICO, McuBoard.PICO2]],
)
def test_missing_ambiguous_or_wrong_target_is_refused(monkeypatch, boards):
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: boards)
    assert mcu._target_error(McuBoard.PICO)


def test_mcu_flash_refuses_firmware_for_a_different_board(
    rov_state, monkeypatch, tmp_path
):
    firmware_path = tmp_path / "pico2-v1.0.4.uf2"
    monkeypatch.setattr(
        mcu, "resolve_mcu_firmware", lambda _board: (firmware_path, "1.0.4")
    )
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: "picotool")
    popen_calls: list[tuple[object, ...]] = []

    # flash_mcu_firmware catches Exception, so record calls rather than relying
    # on a raised assertion to fail the test.
    def unexpected_popen(*args, **_kwargs):
        popen_calls.append(args)
        msg = "picotool must not run for a mismatched board"
        raise AssertionError(msg)

    monkeypatch.setattr(mcu.subprocess, "Popen", unexpected_popen)

    assert not asyncio.run(
        mcu.flash_mcu_firmware(rov_state, McuBoard.PICO2, show_toasts=False)
    )
    assert not rov_state.mcu_flashing
    assert not popen_calls


def test_mcu_flash_reports_picotool_failure_with_non_utf8_output(
    rov_state, monkeypatch, tmp_path
):
    firmware_path = tmp_path / "pico-v1.0.4.uf2"
    picotool = tmp_path / "picotool"
    picotool.write_text(
        "#!/bin/sh\nprintf 'Tracking device serial number \\327 for reboot\\n'\nexit 249\n"
    )
    picotool.chmod(0o755)
    monkeypatch.setattr(
        mcu, "resolve_mcu_firmware", lambda _board: (firmware_path, "1.0.4")
    )
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: str(picotool))
    errors: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        mcu,
        "_report_flash_error",
        lambda message, *, unexpected=False, **_kwargs: errors.append(
            (message, unexpected)
        ),
    )

    assert not asyncio.run(
        mcu.flash_mcu_firmware(rov_state, McuBoard.PICO, show_toasts=False)
    )
    assert errors == [
        (
            "Firmware flash failed (rc=249):\n"
            "Tracking device serial number � for reboot",
            False,
        )
    ]
    assert not rov_state.mcu_flashing


def test_bootsel_detection_ignores_a_running_pico(tmp_path):
    _add_usb_device(tmp_path, "usb1", "1d6b", "0002")
    _add_usb_device(tmp_path, "1-1.3", "2e8a", "000a")
    assert not mcu.bootsel_mcu_attached(tmp_path)

    _add_usb_device(tmp_path, "1-1.4", "2E8A", "0003")
    assert mcu.bootsel_mcu_attached(tmp_path)


def test_mcu_flash_is_allowed_during_esc_recovery(rov_state, monkeypatch):
    # ESC recovery runs through the Pico, so it must not block repairing it.
    rov_state.esc_firmware_recovery_required = True
    monkeypatch.setattr(mcu, "resolve_mcu_firmware", lambda _board: None)
    errors: list[str] = []
    monkeypatch.setattr(
        mcu, "_report_flash_error", lambda message, **_kwargs: errors.append(message)
    )

    assert not asyncio.run(
        mcu.flash_mcu_firmware(rov_state, McuBoard.PICO, show_toasts=False)
    )
    assert errors == ["Firmware flash failed: no firmware file found for pico"]
    assert rov_state.esc_firmware_recovery_required


def test_bootsel_handoff_failure_gives_recovery_steps_without_raw_output(monkeypatch):
    notices = []
    monkeypatch.setattr(mcu, "toast_error", lambda **kwargs: notices.append(kwargs))
    mcu._report_flash_error(
        "Firmware flash failed (rc=249):\nTracking device serial number � for reboot\n"
        "Despite the reboot attempt, no accessible RP-series devices in BOOTSEL mode were\n"
        "found found with serial number �.",
        show_toasts=True,
    )
    content = notices[0]["content"]
    assert "BOOTSEL" in content.description
    assert "serial number" not in content.description


@pytest.mark.parametrize("rc, verified", [(0, False), (1, False), (1, True)])
def test_incomplete_flash_never_reports_success(rov_state, monkeypatch, rc, verified):
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: "picotool")
    monkeypatch.setattr(
        mcu, "resolve_mcu_firmware", lambda _: (Path("pico.uf2"), "1.0.6")
    )
    outcomes = iter(
        [
            (rc, "Loading into Flash: 100%", verified),
            (
                249,
                "Despite the reboot attempt, no accessible RP-series devices in BOOTSEL mode",
                False,
            ),
            (0, "OK", True),
        ]
    )

    def flash(*_args):
        assert pico_recovery.pending()
        return next(outcomes)

    monkeypatch.setattr(mcu, "_flash_with_recovery", flash)

    def attempt(state):
        return asyncio.run(
            mcu.flash_mcu_firmware(state, McuBoard.PICO, show_toasts=False)
        )

    assert not attempt(rov_state)
    restarted = RovState()
    assert restarted.pico_recovery_required == (not verified)
    assert not attempt(restarted)
    assert pico_recovery.pending() == (not verified)
    assert attempt(restarted)
    assert not restarted.pico_recovery_required
    assert not pico_recovery.pending()


def test_failed_prewrite_handoff_preserves_working_pico(rov_state, monkeypatch):
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: "picotool")
    monkeypatch.setattr(
        mcu, "resolve_mcu_firmware", lambda _: (Path("pico.uf2"), "1.0.6")
    )
    monkeypatch.setattr(
        mcu,
        "_flash_with_recovery",
        lambda *_: (
            249,
            "Despite the reboot attempt, no accessible RP-series devices in BOOTSEL mode",
            False,
        ),
    )
    assert not asyncio.run(
        mcu.flash_mcu_firmware(rov_state, McuBoard.PICO, show_toasts=False)
    )
    assert not pico_recovery.pending()
    assert rov_state.recovery_reason is None

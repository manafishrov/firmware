import asyncio
from pathlib import Path
import subprocess
from threading import Event
from unittest.mock import Mock

import pytest

from rov_firmware import pico_bootsel as boot
from rov_firmware.models.config import McuBoard
from rov_firmware.websocket.receive import mcu


_SERIAL = "E66430A64B818B35"
_FAILED = (
    f"Tracking device serial number {_SERIAL} for reboot\n"
    "Despite the reboot attempt, no accessible RP-series devices in BOOTSEL mode were\n"
    f"found found with serial number {_SERIAL}."
)


def _device(root, name, vid, pid):
    device = root / name
    device.mkdir()
    (device / "idVendor").write_text(vid)
    (device / "idProduct").write_text(pid)
    return device


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "_USB", tmp_path)
    compatible = tmp_path / "compatible"
    compatible.write_bytes(b"raspberrypi,3-model-b\0brcm,bcm2837\0")
    monkeypatch.setattr(boot, "_COMPATIBLE", compatible)
    _device(tmp_path, "1-1", "0424", "9514")
    _device(tmp_path, "1-1.1", "0424", "ec00")
    for port in range(2, 6):
        path = tmp_path / f"1-1:1.0/1-1-port{port}"
        path.mkdir(parents=True)
        (path / "disable").write_text("0")
        (path / "state").write_text("configured" if port == 3 else "not attached")
    monkeypatch.setattr(boot, "_SWITCH", tmp_path / "1-1:1.0/1-1-port2/disable")
    device = _device(tmp_path, "1-1.3", "2e8a", "000a")
    (device / "serial").write_text(_SERIAL)
    (device / "busnum").write_text("1")
    (device / "devnum").write_text("24")
    assert boot.isolated_pico() == boot.Pico(device, _SERIAL)
    return tmp_path


@pytest.mark.parametrize(
    ("file", "value"),
    [
        ("compatible", "raspberrypi,4-model-b"),
        ("1-1/idProduct", "0000"),
        ("1-1.1/idVendor", "ffff"),
        ("1-1.3/idProduct", "0009"),
        ("1-1.3/serial", "0000000000000011"),
        ("1-1:1.0/1-1-port5/state", "configured"),
        ("1-1:1.0/1-1-port4/state", "powered"),
        ("1-1:1.0/1-1-port2/disable", "1"),
    ],
)
def test_recheck_refuses_changed_or_shared_topology(hub, monkeypatch, file, value):
    pico = boot.isolated_pico()
    assert pico is not None
    (hub / file).write_text(value)
    cycle = Mock()
    monkeypatch.setattr(boot, "_cycle_power", cycle)
    monkeypatch.setattr(boot.shutil, "which", lambda _: "/bin/stty")
    assert boot.recover_bootsel(pico, "picotool") is None
    cycle.assert_not_called()


@pytest.mark.usefixtures("hub")
def test_power_restored_on_interruption(monkeypatch):
    def interrupt(_):
        assert boot._SWITCH.read_text() == "1"
        raise InterruptedError

    monkeypatch.setattr(boot.time, "sleep", interrupt)
    with pytest.raises(InterruptedError):
        boot._cycle_power()
    assert boot._SWITCH.read_text() == "0"


@pytest.mark.parametrize("extra", ["Loading into Flash: 0%", "Verifying Flash: 100%"])
@pytest.mark.usefixtures("hub")
def test_no_power_cycle_after_writing_started(extra):
    pico = boot.isolated_pico()
    assert pico is not None
    assert not boot.failed_handoff(_FAILED + "\n" + extra, pico)
    assert not boot.failed_handoff(_FAILED.replace(_SERIAL, "bad"), pico)


@pytest.mark.usefixtures("hub")
def test_reboot_waits_for_udev_and_checks_flash_identity(monkeypatch):
    pico = boot.isolated_pico()
    assert pico is not None
    tty = pico.device / "1-1.3:1.0/tty/ttyACM1"
    tty.mkdir(parents=True)
    monkeypatch.setattr(Path, "is_char_device", lambda self: self.name == "ttyACM1")
    access = Mock(side_effect=[False, True])
    monkeypatch.setattr(boot.os, "access", access)
    monkeypatch.setattr(boot.time, "sleep", lambda _: None)
    run = Mock(
        return_value=subprocess.CompletedProcess([], 0, "flash id: 0x0123456789ABCDEF")
    )
    monkeypatch.setattr(boot.subprocess, "run", run)
    assert boot._touch_cdc(pico, "stty")
    assert access.call_count == 2
    assert run.call_args.args[0] == ["stty", "-F", "/dev/ttyACM1", "1200"]
    (pico.device / "idProduct").write_text("0003")
    assert boot._verified_target(pico, "picotool") is None
    run.return_value.stdout = f" flash id: 0x{_SERIAL}"
    assert boot._verified_target(pico, "picotool") == ["--bus", "1", "--address", "24"]


@pytest.mark.parametrize("recovered", [True, False])
def test_update_makes_at_most_one_targeted_retry_and_preserves_lockout(
    hub, monkeypatch, rov_state, recovered
):
    image = hub / "pico-v1.0.6.uf2"
    target = ["--bus", "1", "--address", "24"]
    calls = []

    def load(_tool, path, _toast, _show, **kwargs):
        calls.append(
            (path, kwargs, rov_state.mcu_flashing, rov_state.mcu_flash_lock.locked())
        )
        if kwargs and recovered:
            return 0, "OK", True
        return 249, _FAILED, False

    recovery = Mock(return_value=target)
    monkeypatch.setattr(mcu, "_load_firmware", load)
    monkeypatch.setattr(boot, "recover_bootsel", recovery)
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: "picotool")
    monkeypatch.setattr(mcu, "resolve_mcu_firmware", lambda _: (image, "1.0.6"))
    rov_state.esc_firmware_recovery_required = True
    assert (
        asyncio.run(mcu.flash_mcu_firmware(rov_state, McuBoard.PICO, show_toasts=False))
        == recovered
    )
    assert calls == [(image, {}, True, True), (image, {"target": target}, True, True)]
    recovery.assert_called_once()
    assert rov_state.esc_firmware_recovery_required
    assert not rov_state.system_status.thruster_control_ready
    assert not rov_state.mcu_flashing


def test_cancelled_handler_keeps_flash_lock_until_worker_exits(
    rov_state, monkeypatch, tmp_path
):

    started, release = Event(), Event()

    def blocked(*_args):
        started.set()
        release.wait(3)
        return 0, "OK", True

    monkeypatch.setattr(mcu, "_flash_with_recovery", blocked)
    monkeypatch.setattr(mcu, "detect_connected_mcu_boards", lambda: [McuBoard.PICO])
    monkeypatch.setattr(mcu, "_resolve_picotool_path", lambda: "picotool")
    monkeypatch.setattr(
        mcu, "resolve_mcu_firmware", lambda _: (tmp_path / "pico.uf2", "1.0.6")
    )

    async def run():
        task = asyncio.create_task(
            mcu.flash_mcu_firmware(rov_state, McuBoard.PICO, show_toasts=False)
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            assert rov_state.mcu_flashing and rov_state.mcu_flash_lock.locked()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not rov_state.mcu_flashing and not rov_state.mcu_flash_lock.locked()

    asyncio.run(run())

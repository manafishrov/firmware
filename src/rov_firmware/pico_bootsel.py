"""One recovery attempt for a stalled RP2040 on the Pi 3B's onboard hub."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


_USB = Path("/sys/bus/usb/devices")
_COMPATIBLE = Path("/proc/device-tree/compatible")
_EXTERNAL_PORTS = range(2, 6)
_SWITCH = _USB / "1-1:1.0/1-1-port2/disable"
_ENUMERATION_TIMEOUT = 5.0


@dataclass(frozen=True)
class Pico:
    """A running Pico bound to a physical port and flash serial."""

    device: Path
    serial: str


def _usb_id(device: Path) -> tuple[str, str]:
    return (
        (device / "idVendor").read_text().strip(),
        (device / "idProduct").read_text().strip(),
    )


def _only_external_device() -> Path | None:
    connected = []
    for port in _EXTERNAL_PORTS:
        hub_port = _USB / f"1-1:1.0/1-1-port{port}"
        if (hub_port / "disable").read_text().strip() != "0":
            return None
        status = (hub_port / "state").read_text().strip()
        if status == "configured":
            connected.append(_USB / f"1-1.{port}")
        elif status != "not attached" or (_USB / f"1-1.{port}").exists():
            return None
    if len(connected) != 1 or _usb_id(connected[0]) != ("2e8a", "000a"):
        return None
    return connected[0]


def isolated_pico() -> Pico | None:
    """Require a Pi 3B with only the Pico on its shared external power rail."""
    try:
        if _COMPATIBLE.read_bytes().split(b"\0")[0] != b"raspberrypi,3-model-b":
            return None
        if _usb_id(_USB / "1-1") != ("0424", "9514") or _usb_id(_USB / "1-1.1") != (
            "0424",
            "ec00",
        ):
            return None
        device = _only_external_device()
        if device is None:
            return None
        serial = (device / "serial").read_text().strip()
        if re.fullmatch(r"[0-9A-Fa-f]{16}", serial):
            return Pico(device, serial)
    except (OSError, UnicodeError):
        return None
    return None


def failed_handoff(output: str, pico: Pico) -> bool:
    """Match picotool's failed reset for this serial, before any load or verify."""
    return (
        f"Tracking device serial number {pico.serial} for reboot" in output.splitlines()
        and before_write_failure(output)
    )


def before_write_failure(output: str) -> bool:
    """Identify an explicit failure to enter BOOTSEL before loading."""
    return (
        "Despite the reboot attempt, no accessible RP-series devices in BOOTSEL mode"
        in output
        and "Loading into Flash:" not in output
        and "Verifying Flash:" not in output
    )


def _cycle_power() -> None:
    try:
        _SWITCH.write_text("1")
        time.sleep(2)
    finally:
        _SWITCH.write_text("0")


def _touch_cdc(pico: Pico, stty: str) -> bool:
    deadline = time.monotonic() + _ENUMERATION_TIMEOUT
    while time.monotonic() < deadline:
        ports = list((pico.device / f"{pico.device.name}:1.0/tty").glob("ttyACM*"))
        if len(ports) == 1 and (tty := Path("/dev") / ports[0].name).is_char_device():
            if not os.access(tty, os.R_OK | os.W_OK) or isolated_pico() != pico:
                time.sleep(0.01)
                continue
            # Wait for udev to grant the firmware service access first.
            # The affected application can hang once it enters maintenance.
            # Request the SDK's 1200 baud reboot immediately on enumeration.
            subprocess.run(  # noqa: S603
                [stty, "-F", str(tty), "1200"],
                timeout=4,
                capture_output=True,
                check=False,
            )
            return True  # A disconnect during stty is expected. Check BOOTSEL next.
        time.sleep(0.01)
    return False


def _verified_target(pico: Pico, picotool: str) -> list[str] | None:
    deadline = time.monotonic() + _ENUMERATION_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.1)
        device = pico.device
        if not (device / "idProduct").exists() or _usb_id(device) != ("2e8a", "0003"):
            continue
        # BOOTSEL uses a different USB serial. Compare the flash ID instead,
        # then pin the second load to this exact USB enumeration.
        bus = (device / "busnum").read_text().strip()
        address = (device / "devnum").read_text().strip()
        target = ["--bus", bus, "--address", address]
        result = subprocess.run(  # noqa: S603
            [picotool, "info", "-a", *target],
            timeout=3,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        if result.returncode:
            continue  # udev may not have granted access yet.
        if re.search(rf"(?im)^\s*flash id:\s*0x{pico.serial}\s*$", result.stdout):
            return target
        return None
    return None


def recover_bootsel(pico: Pico, picotool: str) -> list[str] | None:
    """Cycle an isolated Pico once, returning only a verified BOOTSEL target."""
    stty = shutil.which("stty")
    if not stty or isolated_pico() != pico:
        return None
    _cycle_power()
    if not _touch_cdc(pico, stty):
        return None
    return _verified_target(pico, picotool)

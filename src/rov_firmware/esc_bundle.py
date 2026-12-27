"""The ESC firmware bundle: every image we ship and the board each one is for."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .models.esc import EscEngine


BUNDLE_DIR = Path.home() / "esc-firmware" / "bundle"
_SCHEMA_VERSION = 1


class EscBundleError(RuntimeError):
    """Raised when the bundle or one of its images is missing or damaged."""


@dataclass(frozen=True)
class EscImage:
    """One flashable image, for one board."""

    engine: EscEngine
    board: str
    name: str | None
    tested: bool
    size: int
    sha256: str
    path: Path

    @property
    def id(self) -> str:
        """Return the name the app uses to choose this image."""
        return f"{self.engine}/{self.board}"

    def read(self) -> bytes:
        """Return the image after checking it against the manifest."""
        try:
            data = self.path.read_bytes()
        except OSError as error:
            msg = f"Could not read ESC firmware for {self.board}: {error}"
            raise EscBundleError(msg) from error
        if len(data) != self.size or hashlib.sha256(data).hexdigest() != self.sha256:
            msg = f"ESC firmware for {self.board} is damaged"
            raise EscBundleError(msg)
        return data


@dataclass(frozen=True)
class EscBundle:
    """Every image of one release, by id."""

    version: str
    images: dict[str, EscImage]

    def find(self, engine: EscEngine | None, board: str | None) -> EscImage | None:
        """Return the image for the board an ESC reported."""
        return self.images.get(f"{engine}/{board}")


def load_esc_bundle(folder: Path | None = None) -> EscBundle:
    """Read the manifest of the bundle this firmware was released with."""
    folder = folder or BUNDLE_DIR
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if manifest["schemaVersion"] != _SCHEMA_VERSION:
            msg = "The ESC firmware bundle needs newer ROV firmware"
            raise EscBundleError(msg)
        images = [
            EscImage(
                engine=EscEngine(entry["engine"]),
                board=entry["board"],
                name=entry["name"],
                tested=entry["tested"],
                size=entry["size"],
                sha256=entry["sha256"],
                path=folder / entry["file"],
            )
            for entry in manifest["images"]
        ]
        return EscBundle(manifest["version"], {image.id: image for image in images})
    except (OSError, ValueError, KeyError, TypeError) as error:
        msg = f"No valid ESC firmware bundle was found: {error!r}"
        raise EscBundleError(msg) from error

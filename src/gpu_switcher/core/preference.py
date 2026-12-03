"""The persistent GPU preference: file format and atomic file operations.

The preference stores the selected GPU's validated PCI address in a small TOML
file in the configured state directory (default /var/lib/gpu-switcher). The
active udev rule is generated from it, so the choice survives a volatile rule
directory (e.g. /run on NixOS) and a reboot: the boot-time restore recreates
the rule from the preference.

Only the privileged helper and the root restore/reset commands write the file;
the front-ends read it. Pure stdlib, no `gi`.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import tomllib

from .config import DEFAULT_STATE_DIR
from .gpu import is_valid_pci_format
from .udev import fsync_dir

PREFERENCE_FILENAME = "preference.toml"

# The file the preference lives in: world-readable like the rule it mirrors
# (the unprivileged front-ends display it), root-owned, in a root-owned 0755
# directory so nobody else can plant or swap it.
PREFERENCE_FILE_MODE = 0o644
PREFERENCE_DIR_MODE = 0o755

PREFERENCE_HEADER = (
    "# Managed by gpu-switcher; stores the selected GPU's PCI address.\n"
)


class PreferenceError(Exception):
    """Raised when a preference file is unreadable, malformed or invalid."""


def preference_path(state_dir: str = DEFAULT_STATE_DIR) -> str:
    """The preference file inside a configured state directory."""
    return os.path.join(state_dir, PREFERENCE_FILENAME)


def format_preference(pci: str) -> str:
    """The full preference file content for a PCI address."""
    if not is_valid_pci_format(pci):
        raise PreferenceError(f"invalid PCI address: {pci!r}")
    return PREFERENCE_HEADER + f'pci = "{pci}"\n'


def parse_preference(data: object) -> str:
    """The PCI stored in a parsed preference table.

    Strict: the top level must be a table with exactly one key, `pci`, holding
    a well-formed PCI address. Unknown keys and wrong types are errors, not
    ignored: a typo'd key must not silently look like "no preference".
    """
    if not isinstance(data, dict):
        raise PreferenceError("preference must be a table")
    unknown = set(data) - {"pci"}
    if unknown:
        raise PreferenceError("unknown preference keys: " + ", ".join(sorted(unknown)))
    pci = data.get("pci")
    if not isinstance(pci, str) or not is_valid_pci_format(pci):
        raise PreferenceError(f"invalid PCI address: {pci!r}")
    return pci


def read_preference(path: str) -> str | None:
    """The stored PCI, None when the file is absent.

    A file that exists but is broken (unreadable, not TOML, unknown keys,
    invalid PCI) raises PreferenceError: a broken preference must never be
    treated as "no preference", or a failed write would look like a reset.
    """
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PreferenceError(f"{path}: {exc}") from exc
    return parse_preference(data)


def write_preference(path: str, pci: str) -> None:
    """Atomically store the preference: temp file in the state directory,
    fsync, rename, fsync the directory. Root-owned 0644, like the rule.

    Creates the state directory when missing. Raises PreferenceError when
    anything from the directory on cannot be made durable.
    """
    content = format_preference(pci)
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, mode=PREFERENCE_DIR_MODE, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".gpu-switcher-", dir=directory)
    except OSError as exc:
        raise PreferenceError(f"{path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())  # durable before the rename
        os.chown(tmp, 0, 0)
        os.chmod(tmp, PREFERENCE_FILE_MODE)
        os.rename(tmp, path)
        fsync_dir(directory)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise PreferenceError(f"{path}: {exc}") from exc


def remove_preference(path: str) -> bool:
    """Remove the preference file; True when it existed (idempotent)."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    fsync_dir(os.path.dirname(path) or ".")
    return True

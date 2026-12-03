"""GPU resolution and the managed rule text.

Used by the root helper (SetPrimary). Pure stdlib, no `gi`: the helper can
import this without pulling in the GUI module (which imports Gtk).
"""

from __future__ import annotations

import re

from gpu_switcher.core.udev import (
    MUTTER_ENV,
    MUTTER_TAG,
    is_display_gpu,
    read_text,
    sets_preferred_gpu,
)

# Full `DDDD:BB:DD.D` PCI address (domain included, lowercase hex) - the
# exact form the managed rule and udev KERNELS== matching use.
_PCI_ADDRESS_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9]")

# The one active rule line of the managed file, matched strictly: the header
# names the PCI and the line must both assign the preferred-GPU tag and match
# that same PCI in KERNELS==.
_KERNELS_RE = re.compile(r'(?<!\w)KERNELS\s*==\s*"([^"]+)"')


# sysfs `vendor` / `device` value: 0x followed by four lowercase hex digits.
_PCI_ID_RE = re.compile(r"0x[0-9a-f]{4}")


def is_valid_pci_format(pci: str) -> bool:
    """Full `DDDD:BB:DD.D` PCI address (domain included, lowercase hex).

    The exact form the managed rule and udev KERNELS== matching use;
    domain-omitted or non-hex addresses are rejected before any /sys read.
    """
    return _PCI_ADDRESS_RE.fullmatch(pci) is not None


def read_pci_ids(pci: str) -> tuple[str, str] | None:
    """(vendor, device) sysfs ids for a valid PCI address, else None.

    The ids come from the PCI configuration space, so they are readable as soon
    as the device is enumerated - no bound driver or DRM card required. That is
    what the boot-time restore needs: the rule content is known from the stored
    PCI before any driver has loaded. An unreadable attribute reads as "", which
    would yield a rule that never matches, so both ids must be well-formed.
    """
    if not is_valid_pci_format(pci):
        return None
    pdir = f"/sys/bus/pci/devices/{pci}"
    vendor = read_text(f"{pdir}/vendor")
    device = read_text(f"{pdir}/device")
    if not (_PCI_ID_RE.fullmatch(vendor) and _PCI_ID_RE.fullmatch(device)):
        return None
    return vendor, device


def resolve_gpu(pci: str) -> tuple[str, str, str] | None:
    """(card, vendor, device) for a valid display controller, else None
    (also None when the vendor or device id cannot be read).

    Thin wrapper over the shared is_display_gpu contract (display class,
    bound driver, exactly one /dev/dri card for this PCI); the PCI address
    itself is validated first so no /sys read happens on bad input.
    """
    if not is_valid_pci_format(pci):
        return None
    card = is_display_gpu(pci)
    if card is None:
        return None
    ids = read_pci_ids(pci)
    if ids is None:
        return None
    return card, ids[0], ids[1]


# The managed rule file is recognized by its header line and the rule line that
# follows it; both must name the same PCI.
MANAGED_RULE_HEADER = "# Managed by gpu-switcher; selected PCI "
MANAGED_RULE_COMMENT = (
    "# Mutter uses TAG; ENV is kept for compatibility with rules that still use it."
)


def parse_managed_rule(text: str) -> str | None:
    """PCI pinned by a rule file in this application's own format, else None.

    The file must start with the managed header naming a well-formed PCI, and a
    non-comment line of the file must assign the preferred-GPU tag with a
    KERNELS== that matches the header's PCI. Anything else - a hand edit, a rule
    from an unknown source, a file that merely mentions the header - is None,
    and the caller must not treat the file as managed.
    """
    lines = text.splitlines()
    if not lines or not lines[0].startswith(MANAGED_RULE_HEADER):
        return None
    pci = lines[0][len(MANAGED_RULE_HEADER) :]
    if not is_valid_pci_format(pci):
        return None
    for line in lines[1:]:
        if line.lstrip().startswith("#") or not sets_preferred_gpu(line):
            continue
        match = _KERNELS_RE.search(line)
        if match is not None and match.group(1) == pci:
            return pci
    return None


def rule_text(pci: str, vendor: str, device: str) -> str:
    """The managed rule file content for the chosen GPU: a comment header plus
    one rule line matching this PCI address, vendor and device.
    """
    return (
        f"{MANAGED_RULE_HEADER}{pci}\n"
        f"{MANAGED_RULE_COMMENT}\n"
        'SUBSYSTEM=="drm", ENV{DEVTYPE}=="drm_minor", KERNEL=="card[0-9]*", '
        'KERNEL!="card*-*", SUBSYSTEMS=="pci", KERNELS=="' + pci + '",'
        ' ATTRS{vendor}=="' + vendor + '",'
        ' ATTRS{device}=="' + device + '",'
        f' ENV{{{MUTTER_ENV}}}="1",'
        f' TAG+="{MUTTER_TAG}"\n'
    )

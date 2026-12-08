"""Boot and configuration transitions of the NixOS module (not a public CLI)."""

import subprocess
import sys
from pathlib import Path

from gpu_switcher.core.gpu import resolve_gpu, rule_text
from gpu_switcher.core.publication import PUBLICATION, RulePublication
from gpu_switcher.core.udev import scan_rules
from gpu_switcher.detect import managed_rule_pci_from_text
from gpu_switcher.helper.udev import DRM_TRIGGER, UDEVADM


def restore(publication: RulePublication) -> bool:
    """Expose only the canonical saved choice for currently matching hardware."""
    try:
        if publication.saved.is_symlink():
            raise ValueError("unexpected symbolic link for saved GPU choice")
        text = publication.saved.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return publication.withdraw()
    pci = managed_rule_pci_from_text(text)
    gpu = resolve_gpu(pci) if pci else None
    scan = scan_rules()
    if (
        not pci
        or not gpu
        or text != rule_text(pci, gpu[1], gpu[2])
        or scan.conflicts
        or scan.unreadable
    ):
        print(
            "Saved GPU preference is inactive: hardware, rule contents or rule precedence changed.",
            file=sys.stderr,
        )
        return publication.withdraw()
    publication.publish()
    return True


def main() -> None:
    """Refresh udev after publishing or withdrawing an owned runtime rule."""
    if PUBLICATION is None or sys.argv[1:] not in (["restore"], ["withdraw"]):
        raise SystemExit("requires the NixOS module and either restore or withdraw")
    withdrawing = sys.argv[1] == "withdraw"
    changed = PUBLICATION.withdraw() if withdrawing else restore(PUBLICATION)
    if not changed:
        return
    if withdrawing:
        systemctl = str(Path(UDEVADM).with_name("systemctl"))
        state = subprocess.run(
            [systemctl, "show", "--property=SystemState", "--value"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if state.stdout.strip() == "stopping":
            return  # Starting a new trigger unit would conflict with shutdown.
    subprocess.run([UDEVADM, "control", "--reload-rules"], check=True, timeout=30)
    subprocess.run(DRM_TRIGGER, check=True, timeout=30)


if __name__ == "__main__":
    main()

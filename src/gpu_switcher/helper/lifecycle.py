"""Boot and configuration transitions of the NixOS module (not a public CLI)."""

import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

from gpu_switcher.core.gpu import is_valid_pci_format, resolve_gpu, rule_text
from gpu_switcher.core.publication import PUBLICATION, RulePublication
from gpu_switcher.core.udev import scan_rules
from gpu_switcher.detect import managed_rule_pci_from_text
from gpu_switcher.helper.udev import DRM_TRIGGER, UDEVADM

_GPU_READY_TIMEOUT_SECONDS = 5
_GPU_READY_POLL_SECONDS = 0.1


def _wait_for_gpu(pci: str) -> tuple[str, str, str] | None:
    gpu = resolve_gpu(pci)
    if gpu is not None:
        return gpu

    print(f"Waiting for saved GPU {pci} to become ready.", file=sys.stderr)
    deadline = monotonic() + _GPU_READY_TIMEOUT_SECONDS
    while (remaining := deadline - monotonic()) > 0:
        sleep(min(remaining, _GPU_READY_POLL_SECONDS))
        gpu = resolve_gpu(pci)
        if gpu is not None:
            return gpu
    return None


def restore(publication: RulePublication) -> bool:
    """Expose only the canonical saved choice for currently matching hardware."""
    try:
        if publication.saved.is_symlink():
            raise ValueError("unexpected symbolic link for saved GPU choice")
        text = publication.saved.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return publication.withdraw()
    pci = managed_rule_pci_from_text(text)
    if pci and is_valid_pci_format(pci):
        gpu = _wait_for_gpu(pci)
        if gpu is None:
            print(
                f"Saved GPU preference is inactive: PCI {pci} did not become ready "
                f"within {_GPU_READY_TIMEOUT_SECONDS} seconds.",
                file=sys.stderr,
            )
            return publication.withdraw()
        scan = scan_rules()
        canonical = rule_text(pci, gpu[1], gpu[2])
        if text == canonical and not (scan.conflicts or scan.unreadable):
            publication.publish()
            return True

    print(
        "Saved GPU preference is inactive: hardware, rule contents or rule precedence changed.",
        file=sys.stderr,
    )
    return publication.withdraw()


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

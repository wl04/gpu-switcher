"""Expose a durable rule to udev without adopting another writer's file."""

import os
from dataclasses import dataclass
from pathlib import Path

from gpu_switcher._install_config import NIXOS_MODULE


@dataclass(frozen=True)
class RulePublication:
    saved: Path
    live: Path
    owner: Path

    def owns_live(self) -> bool:
        """Compare the links themselves, even when the saved rule is absent."""
        try:
            return self.owner.readlink() == self.saved and os.path.samestat(
                self.owner.lstat(), self.live.lstat()
            )
        except OSError:
            # A missing, replaced or unreadable marker is not proof of ownership.
            return False

    def obstruction(self, directories: tuple[str, ...]) -> Path | None:
        """A higher-priority name (even a mask) or a foreign runtime file."""
        for directory in directories:
            candidate = Path(directory) / self.live.name
            if candidate == self.live:
                if os.path.lexists(candidate) and not self.owns_live():
                    return candidate
                break
            if os.path.lexists(candidate):
                return candidate
        return None

    def publish(self) -> None:
        """Link without replacement. Only root writes either runtime directory."""
        if self.owns_live():
            return
        try:
            self.owner.symlink_to(self.saved)
        except FileExistsError:
            if self.owner.readlink() != self.saved:
                raise
        os.link(self.owner, self.live, follow_symlinks=False)

    def withdraw(self) -> bool:
        """Unpublish only the inode we installed; keep the durable choice."""
        if not self.owns_live():
            return False
        self.live.unlink()
        return True


# Only the module-integrated package publishes a runtime rule.
PUBLICATION = (
    RulePublication(
        Path("/var/lib/gpu-switcher/61-mutter-primary-gpu.rules"),
        Path("/run/udev/rules.d/61-mutter-primary-gpu.rules"),
        Path("/run/udev/rules.d/.gpu-switcher/owned-link"),
    )
    if NIXOS_MODULE
    else None
)

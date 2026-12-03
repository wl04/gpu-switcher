"""Managed-rule file operations and reply composition for the helper.

All changes to the managed rule go through here: the atomic write (temp file,
udevadm verify, backup, rename, directory fsync, udev refresh), backup
retention, removal, restoring a previous on-disk state, and the symlink
refusal. The persistent GPU preference is separate from the rule: the rule is
generated from it, so this module can also put the rule back to its previous
state when a write's udev refresh fails. A failure is either a HelperFailure
(before anything changed) or a callback with ok=False (mid-transaction).
"""

import contextlib
import os
import sys
import tempfile
from collections.abc import Callable

from gpu_switcher import i18n
from gpu_switcher.core.config import DEFAULT_STATE_DIR
from gpu_switcher.core.preference import preference_path
from gpu_switcher.core.udev import (
    BACKUP_KEEP,
    MANAGED_RULE,
    backup_rule_file,
    fsync_dir,
    retain_backups_for,
)
from gpu_switcher.helper import udev as hud
from gpu_switcher.helper.errors import HelperFailure

# The managed rule this helper process writes. Imported from core.udev and
# rebound by main() to the configured rule directory; kept as a module global
# so tests can redirect it to a temporary directory.
# Where the persistent GPU preference lives; main() rebinds it to the
# configured state directory, for the same reason.
PREFERENCE_PATH = preference_path(DEFAULT_STATE_DIR)

# on_done(ok, message, backup_path, state): the fields a SetPrimary reply
# carries, as far as this transaction reached. `state` is the hud.RefreshState
# of the udev refresh on success and None on failure.
type RuleWriteDone = Callable[[bool, str, str, hud.RefreshState | None], None]


def _discard(path: str) -> None:
    """Remove a file, ignoring failure (best-effort cleanup)."""
    with contextlib.suppress(OSError):
        os.unlink(path)


def check_not_symlink(refusal_message: str) -> None:
    """Raise HelperFailure(refusal_message) when the managed rule is a
    symlink; a symlink would let a write or a removal act on a different
    file than MANAGED_RULE."""
    if os.path.islink(MANAGED_RULE):
        print("managed rule is a symlink; refusing", file=sys.stderr)
        raise HelperFailure(refusal_message)


def backup_rule() -> str:
    """Copy the existing managed rule to a root-owned .bak next to it
    (0644); '' when there is no rule or it cannot be copied."""
    return backup_rule_file(MANAGED_RULE)


def retain_backups(keep: int = BACKUP_KEEP) -> None:
    """Keep only the newest `keep` .bak backups of the managed rule; unlink
    the rest. Best effort: a failure to remove an old backup must never fail
    the switch."""
    retain_backups_for(MANAGED_RULE, keep)


def unlink_managed_rule() -> None:
    """Remove the managed rule and fsync its directory so the removal is
    durable; raises OSError when the removal fails."""
    os.unlink(MANAGED_RULE)
    fsync_dir(os.path.dirname(MANAGED_RULE))


def remove_rule() -> bool:
    """Remove the managed rule idempotently and fsync its directory. True
    when the rule existed and was removed, False when it was already absent;
    raises OSError when a present rule cannot be removed."""
    try:
        os.unlink(MANAGED_RULE)
    except FileNotFoundError:
        return False
    fsync_dir(os.path.dirname(MANAGED_RULE))
    return True


def restore_rule_content(prev: bytes | None) -> None:
    """Put the managed rule back to a previous on-disk state: the `prev`
    bytes, or absence when `prev` is None.

    No udevadm verify: the content is a state that was already accepted, so it
    is written the same way a fresh rule is (fsynced temp file, root-owned
    0644, rename, directory fsync). Raises OSError when the state cannot be
    put back; the caller turns that into an internal error."""
    directory = os.path.dirname(MANAGED_RULE)
    if prev is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(MANAGED_RULE)
        fsync_dir(directory)
        return
    tmp_path = ""
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(prefix=".gpu-switcher-", dir=directory)
        with os.fdopen(tmp_fd, "wb") as f:
            f.write(prev)
            f.flush()
            os.fsync(f.fileno())  # durable before the rename
        os.chown(tmp_path, 0, 0)
        os.chmod(tmp_path, 0o644)
        os.rename(tmp_path, MANAGED_RULE)
    except OSError:
        _discard(tmp_path)
        raise
    fsync_dir(directory)


def refresh_message(
    tr: i18n.Translator,
    state: hud.RefreshState,
    *,
    leading: str,
    verified_sentence: str,
) -> str:
    """Full localized reply after a udev refresh.

    Joins, with single spaces, the caller's leading sentence and the
    sentence for the refresh outcome. The po/ entries are whole sentences,
    so the result reads naturally in every shipped language. When the
    change takes effect is the app's state row to say, not the reply; the
    backup path travels in the reply's backup_path field.
    """
    prefix = leading
    if state == hud.RefreshState.UNSUPPORTED:
        return (
            prefix
            + " "
            + tr(
                "The udev refresh could not be verified "
                "(udevadm unavailable); a reboot is required."
            )
        )
    if state == hud.RefreshState.FAILED:
        return prefix + " " + tr("The udev refresh failed; a reboot is required.")
    return prefix + " " + verified_sentence


def write_rule_atomically(
    pci: str,
    content: str,
    card: str,
    tr: i18n.Translator,
    on_done: RuleWriteDone,
    cancellable: hud.Cancellable | None = None,
) -> None:
    """Write the managed rule transactionally, then refresh udev.

    Steps: temp file in the same directory (fsynced), udevadm verify, back up
    the existing rule and keep the newest BACKUP_KEEP, rename into place,
    fsync the directory, refresh udev. on_done(ok, message, backup_path,
    state): `state` is the hud.RefreshState of the refresh on success and
    None on failure. The caller restores the previous state when the refresh
    reports FAILED.

    Only a rejection stops the transaction. When udevadm cannot verify at all
    (missing, or without the `verify` verb) the rule is still written and the
    message says it was written without verification.
    """

    def move_into_place(tmp_path, backup, verified):
        try:
            os.rename(tmp_path, MANAGED_RULE)
        except OSError:
            _discard(tmp_path)
            print("SetPrimary: failed to move the rule into place", file=sys.stderr)
            on_done(
                False,
                tr("Failed to write the managed rule; nothing changed."),
                "",
                None,
            )
            return
        fsync_dir(os.path.dirname(MANAGED_RULE))
        print(
            f"SetPrimary: rule written for {pci} (backup: {backup or 'none'})",
            file=sys.stderr,
        )

        def on_refresh(state):
            # A udevadm that cannot run `verify` still wrote the rule: say so
            # instead of letting "Udev rules reloaded." imply it was checked.
            if verified:
                leading = tr("Rule written for %s.") % pci
            else:
                leading = tr("Rule written for %s without udevadm verification.") % pci
            message = refresh_message(
                tr,
                state,
                leading=leading,
                verified_sentence=tr("Udev rules reloaded."),
            )
            on_done(True, message, backup, state)

        hud.refresh_udev_async(card, on_refresh, cancellable)

    def after_verify(state, tmp_path):
        if state == hud.RefreshState.FAILED:
            _discard(tmp_path)
            print("SetPrimary: udevadm verify rejected the rule", file=sys.stderr)
            on_done(
                False,
                tr("udevadm verify rejected the rule; nothing changed."),
                "",
                None,
            )
            return
        if os.path.exists(MANAGED_RULE):
            backup = backup_rule()
            if backup == "":
                _discard(tmp_path)
                print("SetPrimary: backup of the existing rule failed", file=sys.stderr)
                on_done(
                    False,
                    tr("Backup of the existing rule failed; nothing changed."),
                    "",
                    None,
                )
                return
            retain_backups()
        else:
            backup = ""
        move_into_place(tmp_path, backup, state == hud.RefreshState.VERIFIED)

    tmp_path = ""
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(
            prefix=".gpu-switcher-", dir=os.path.dirname(MANAGED_RULE)
        )
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())  # durable before the rename
        os.chown(tmp_path, 0, 0)
        os.chmod(tmp_path, 0o644)
    except OSError:
        _discard(tmp_path)
        print("SetPrimary: failed to write the temporary rule", file=sys.stderr)
        on_done(
            False, tr("Failed to write the managed rule; nothing changed."), "", None
        )
        return
    hud.verify_rule_async(
        tmp_path, lambda state: after_verify(state, tmp_path), cancellable
    )

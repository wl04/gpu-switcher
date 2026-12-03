"""Command-line front-end that reads the GPU situation.

`gpu-switcher` with no command opens the window. Given a command it answers in a
terminal, and it needs no display:

    list     which display GPUs this machine has, and what marks each of them
    status   what the rule on disk pins, which tag udev applies, what runs now,
             and what that adds up to
    restore  (root) recreate the udev rule from the saved preference
    reset    (root) remove the udev rule and the saved preference
    version  the version of this package

It reads the same detection snapshot and shares the same decisions as the window,
so the two front-ends cannot disagree about what the machine is doing.

Exit codes: 0 when the answer was given, 2 when the command line itself was wrong
(usage on stderr), 1 when nothing could be read.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO

from . import __version__, decisions, detect, gpu_state, i18n
from .core import preference
from .core.config import Settings, SettingsError, load_settings, try_load_settings
from .core.gpu import parse_managed_rule, read_pci_ids, rule_text
from .core.preference import preference_path
from .core.udev import (
    BACKUP_KEEP,
    MANAGED_RULE,
    UDEVADM_STEP_TIMEOUT_S,
    backup_rule_file,
    fsync_dir,
    managed_rule_path,
    retain_backups_for,
)
from .state import Outcome

COMMANDS = ("list", "status", "version", "restore", "reset")
HELP_COMMAND = "help"
USAGE = "usage: gpu-switcher [COMMAND]"
EXIT_OK = 0
EXIT_NOTHING_READ = 1
EXIT_USAGE = 2


@dataclass(frozen=True)
class Request:
    """What the command line asked for.

    `command` is one of COMMANDS, HELP_COMMAND, or None when no command was given
    (the window) or the arguments belong to the window. `error` is a sentence
    naming what was wrong, set only when the command line cannot be honoured.
    """

    command: str | None
    error: str | None


def help_text() -> str:
    """The help body: usage, the commands, and what no command does."""
    return "\n".join(
        (
            USAGE,
            "",
            "  list     the display GPUs this machine has, and what marks each",
            "  status   the rule on disk, the tag udev applies, the running",
            "           adapter and what that adds up to",
            "  restore  (root) recreate the udev rule from the saved preference",
            "  reset    (root) remove the udev rule and the saved preference",
            "  version  the version of this package",
            "",
            "With no COMMAND, opens the window.",
        )
    )


def parse_args(argv: Sequence[str]) -> Request:
    """Read the command out of a command line without running anything.

    Arguments that start with "-" are left to the window: Gtk.Application has its
    own options (--gapplication-app-id and friends) and this front-end must not
    swallow them.
    """
    words = list(argv)[1:]
    if not words:
        return Request(None, None)
    name = words[0]
    if name in ("-h", "--help"):
        name = HELP_COMMAND
    if name not in COMMANDS and name not in (HELP_COMMAND,):
        if name.startswith("-"):
            return Request(None, None)
        return Request(None, f"gpu-switcher: unknown command {name!r}")
    if len(words) > 1:
        return Request(
            None,
            f"gpu-switcher: {name!r} takes no arguments, got {words[1]!r}",
        )
    return Request(name, None)


def gpu_rows(detection: detect.Detection) -> list[str]:
    """One row per detected GPU: card, PCI, model, then what marks it.

    Unknown display status is omitted from the terminal listing.
    """
    if not detection.gpus:
        return [i18n._("No GPUs detected.")]
    card_width = max(len(g.card) for g in detection.gpus)
    pci_width = max(len(g.pci) for g in detection.gpus)
    rows: list[str] = []
    for gpu in detection.gpus:
        row = f"{gpu.card:<{card_width}}  {gpu.pci:<{pci_width}}  {gpu.name}"
        badges = decisions.gpu_badges(gpu)
        if badges:
            row = f"{row}  {'; '.join(badges)}"
        rows.append(row)
    return rows


def _rule_line(detection: detect.Detection) -> str:
    """What the managed rule on disk says, or what stopped it from being read."""
    _ = i18n._
    if detection.rule_state is detect.RuleState.ABSENT:
        return _("No managed rule (auto selection).")
    if detection.rule_state is detect.RuleState.UNREADABLE:
        return (
            _(
                "Could not read the udev rule %s. It might set the preferred GPU; "
                "make it readable or remove it."
            )
            % detection.managed_rule
        )
    if detection.rule_state is detect.RuleState.UNRECOGNIZED:
        return _(
            "The managed udev rule could not be interpreted, so the configured "
            "GPU is unknown (this is not automatic selection). Apply a preference "
            "to replace or remove it."
        )
    return _("Managed rule sets PCI %s") % str(detection.preferred_pci)


def _preference_line(detection: detect.Detection) -> str | None:
    """The saved preference, shown only when it is out of sync with the rule.

    Hidden when the rule already pins the same PCI (nothing to do) or when
    there is no saved choice to report.
    """
    _ = i18n._
    if detection.preference_pci is None:
        return None
    if detection.rule_state is detect.RuleState.VALID and (
        detection.preferred_pci == detection.preference_pci
    ):
        return None
    return (
        _("Saved preference: %s (apply it to update the udev rule).")
        % detection.preference_pci
    )


def _tag_line(detection: detect.Detection) -> str | None:
    """Whether udev carries the preferred-GPU tag on the configured card."""
    _ = i18n._
    if detection.tag_applied is None or detection.preferred_pci is None:
        return None
    card = next(
        (g.card for g in detection.gpus if g.pci == detection.preferred_pci),
        detection.preferred_pci,
    )
    if detection.tag_applied:
        return _("udev applies the preferred-GPU tag on %s.") % card
    return _("udev does not apply the preferred-GPU tag on %s.") % card


def _running_line(detection: detect.Detection) -> str:
    """The adapter the desktop runs on now, or why that is not known."""
    _ = i18n._
    if detection.running_card is not None:
        gpu = next(
            (g for g in detection.gpus if g.card == detection.running_card), None
        )
        if gpu is None:
            return _("Running primary: %s") % detection.running_card
        return _("Running primary: %s") % f"{gpu.pci} ({gpu.card})"
    if detection.running_card_error is not None:
        return (
            _("Running primary: could not read the session journal (%s).")
            % detection.running_card_error
        )
    return _("Running primary: unknown (verify in the journal after restart).")


def status_lines(detection: detect.Detection) -> list[str]:
    """The situation as sentences: disk, udev, what runs, what it means.

    The derived state is read with Outcome.idle - the startup value of a session
    that ran no operation - because a terminal read has no Apply/Reset behind it
    and must not claim one. Its sentence is left out when it would only repeat the
    running adapter line above, which is what `decisions.state_status` does in the
    window for the same reason.
    """
    _ = i18n._
    lines: list[str] = []
    if detection.conflicts:
        lines.append(
            _(
                "Another udev rule sets the preferred GPU: %s. "
                "Resolve it manually first."
            )
            % ", ".join(detection.conflicts)
        )
    lines.append(_rule_line(detection))
    preference_line = _preference_line(detection)
    if preference_line is not None:
        lines.append(preference_line)
    if not detection.gnome_wayland:
        # The rule is on disk whatever the desktop is, but which adapter runs and
        # what the rule adds up to are GNOME questions.
        lines.append(
            _(
                "Not running in a GNOME Wayland session - this build only "
                "supports GNOME."
            )
        )
        return lines
    tag = _tag_line(detection)
    if tag is not None:
        lines.append(tag)
    lines.append(_running_line(detection))
    state = gpu_state.derive_state(detection, Outcome.idle)
    meaning = gpu_state.describe(state, detection)
    if meaning and state is not gpu_state.GpuState.UNKNOWN:
        lines.append(meaning)
    return lines


def _run_udev(udevadm: str, *args: str) -> tuple[bool, str]:
    """Run one udevadm step synchronously.

    (True, "") on success; (False, reason) on a missing binary, a non-zero exit,
    or a step that ran past its bound.
    """
    try:
        proc = subprocess.run(
            [udevadm, *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=UDEVADM_STEP_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, detail or f"exit code {proc.returncode}"
    return True, ""


def _write_rule_file(path: str, content: str) -> None:
    """Atomically write `content` to `path`: fsynced temp file in the same
    directory, root-owned 0644, rename, directory fsync. Raises OSError."""
    directory = os.path.dirname(path) or "."
    tmp_path = ""
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(prefix=".gpu-switcher-", dir=directory)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())  # durable before the rename
        os.chown(tmp_path, 0, 0)
        os.chmod(tmp_path, 0o644)
        os.rename(tmp_path, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    fsync_dir(directory)


def _migrate_from_rule(
    configured_rule: str, pref_path: str, err: IO[str]
) -> str | None:
    """Adopt the PCI pinned by an existing managed rule as the preference.

    Older installs stored the choice only in the rule file. The configured rule
    path is tried first, then the compiled-in legacy path. Symlinks and
    unrecognized files are skipped, and the source rule and its backups are never
    removed. Returns the adopted PCI, or None when nothing could be adopted.
    """
    seen: set[str] = set()
    for path in (configured_rule, MANAGED_RULE):
        if path in seen:
            continue
        seen.add(path)
        try:
            if os.path.islink(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                pci = parse_managed_rule(f.read())
        except OSError:
            continue
        if pci is None:
            continue
        preference.write_preference(pref_path, pci)
        return pci
    err.write("restore: no managed rule in gpu-switcher's format to migrate from.\n")
    return None


def cmd_restore(settings: Settings, out: IO[str], err: IO[str]) -> int:
    """Recreate the managed rule from the saved preference and reload udev.

    The preference is the source of truth. When it is absent, the choice is
    adopted from an existing managed rule first (migration). The rule is
    rewritten only when it is recognized as gpu-switcher's; a hand-edited or
    foreign rule is refused, never overwritten.
    """
    udevadm = settings.udevadm or "udevadm"
    managed_rule = managed_rule_path(settings.rule_dir)
    pref_path = preference_path(settings.state_dir)
    try:
        pci = preference.read_preference(pref_path)
    except preference.PreferenceError as error:
        err.write(f"restore: {error}\n")
        return EXIT_NOTHING_READ
    if pci is None:
        pci = _migrate_from_rule(managed_rule, pref_path, err)
        if pci is None:
            out.write("No GPU preference saved; nothing to restore.\n")
            return EXIT_OK
        out.write(f"Preference {pci} adopted from the managed rule.\n")
    ids = read_pci_ids(pci)
    if ids is None:
        err.write(f"restore: cannot read the PCI ids for {pci}; is the GPU present?\n")
        return EXIT_NOTHING_READ
    expected = rule_text(pci, ids[0], ids[1])
    try:
        if os.path.islink(managed_rule):
            err.write("restore: the managed rule is a symlink; refusing.\n")
            return EXIT_NOTHING_READ
        if os.path.exists(managed_rule):
            with open(managed_rule, encoding="utf-8", errors="replace") as f:
                existing = f.read()
            if existing == expected:
                out.write(f"Managed rule already set for {pci}; nothing to write.\n")
            elif parse_managed_rule(existing) is None:
                err.write(
                    "restore: the managed rule is not in gpu-switcher's format; "
                    "remove it before restoring.\n"
                )
                return EXIT_NOTHING_READ
            else:
                backup = backup_rule_file(managed_rule)
                if backup == "":
                    err.write(
                        "restore: backup of the managed rule failed; nothing changed.\n"
                    )
                    return EXIT_NOTHING_READ
                retain_backups_for(managed_rule, BACKUP_KEEP)
                _write_rule_file(managed_rule, expected)
                out.write(f"Managed rule replaced for {pci} (backup: {backup}).\n")
        else:
            _write_rule_file(managed_rule, expected)
            out.write(f"Managed rule written for {pci}.\n")
    except OSError as error:
        err.write(f"restore: {error}\n")
        return EXIT_NOTHING_READ
    ok, detail = _run_udev(udevadm, "control", "--reload-rules")
    if not ok:
        err.write(f"restore: udevadm reload-rules failed: {detail}\n")
        return EXIT_NOTHING_READ
    out.write("Udev rules reloaded.\n")
    return EXIT_OK


def cmd_reset(settings: Settings, out: IO[str], err: IO[str]) -> int:
    """Remove the managed rule and the saved preference, then re-sync udev.

    Rule-first so the runtime is automatic the moment the rule is gone; the
    preference is dropped afterwards. A symlinked rule is refused.
    """
    udevadm = settings.udevadm or "udevadm"
    managed_rule = managed_rule_path(settings.rule_dir)
    pref_path = preference_path(settings.state_dir)
    try:
        if os.path.islink(managed_rule):
            err.write("reset: the managed rule is a symlink; refusing.\n")
            return EXIT_NOTHING_READ
        if os.path.exists(managed_rule):
            backup = backup_rule_file(managed_rule)
            if backup == "":
                err.write(
                    "reset: backup of the managed rule failed; nothing removed.\n"
                )
                return EXIT_NOTHING_READ
            retain_backups_for(managed_rule, BACKUP_KEEP)
            os.unlink(managed_rule)
            fsync_dir(os.path.dirname(managed_rule) or ".")
            out.write(f"Managed rule removed (backup: {backup}).\n")
        else:
            out.write("No managed rule; already automatic.\n")
        if preference.remove_preference(pref_path):
            out.write("Preference removed.\n")
    except OSError as error:
        err.write(f"reset: {error}\n")
        return EXIT_NOTHING_READ
    ok, detail = _run_udev(udevadm, "control", "--reload-rules")
    if ok:
        ok, detail = _run_udev(udevadm, "trigger", "--subsystem-match=drm", "--settle")
    if not ok:
        err.write(f"reset: udevadm re-sync failed: {detail}\n")
        return EXIT_NOTHING_READ
    out.write("Udev rules reloaded.\n")
    return EXIT_OK


def _launch_window(argv: Sequence[str]) -> int:
    """Open the window, importing GTK only when the window was asked for."""
    from . import main

    return main.run(list(argv))


def run(
    argv: Sequence[str],
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """Answer the command line and return the exit code.

    Writes the answer to `stdout`, usage and read failures to `stderr`. `detect.detect()` may fail on a machine without the tools
    installed; that is reported as a sentence rather than a traceback.
    """
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    _ = i18n._

    request = parse_args(argv)
    if request.error is not None:
        err.write(f"{request.error}\n{help_text()}\n")
        return EXIT_USAGE
    if request.command is None:
        return _launch_window(argv)
    if request.command == HELP_COMMAND:
        out.write(f"{help_text()}\n")
        return EXIT_OK
    if request.command == "version":
        out.write(f"gpu-switcher {__version__}\n")
        return EXIT_OK
    if request.command in ("restore", "reset"):
        # restore and reset write system files: root only, and the
        # configuration is read strictly (a broken configuration must not
        # drive a write).
        if os.geteuid() != 0:
            err.write(f"gpu-switcher: {request.command!r} must be run as root.\n")
            return EXIT_NOTHING_READ
        try:
            settings = load_settings()
        except SettingsError as exc:
            err.write(f"gpu-switcher: {exc}\n")
            return EXIT_NOTHING_READ
        i18n.configure(settings.locale_dir)
        if request.command == "restore":
            return cmd_restore(settings, out, err)
        return cmd_reset(settings, out, err)
    settings = try_load_settings()
    i18n.configure(settings.locale_dir)
    try:
        detection = detect.detect(settings)
    except Exception as exc:  # a missing lspci or sysfs is an answer, not a crash
        err.write(_("Detection failed: %s.") % exc + "\n")
        return EXIT_NOTHING_READ

    lines = (
        gpu_rows(detection) if request.command == "list" else status_lines(detection)
    )
    for line in lines:
        out.write(f"{line}\n")
    return EXIT_OK

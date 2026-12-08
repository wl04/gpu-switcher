"""Unprivileged primary-GPU detection.

Read-only: /sys, /proc, `lspci`, the gnome-shell journal and the managed
rule file; nothing here needs privileges. Parsing is pure (text in, data out)
so it is testable without the real tools; the thin wrappers do the I/O.

The running primary is read from the journal of the single gnome-shell pid
owned by our uid. With zero or several such pids the attribution is
ambiguous and the running primary is unknown.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import re
import socket
import struct
import subprocess
import time

from gpu_switcher.core.connectors import DisplayState, displays
from gpu_switcher.core.publication import PUBLICATION
from gpu_switcher.core.udev import (
    MANAGED_RULE,
    is_display_gpu,
    join_continuations,
    read_text,
    scan_rules,
    sets_preferred_gpu,
    tag_applied,
)

JOURNAL_UNIT = "/usr/bin/gnome-shell"
# One journal query is bounded: reading a whole boot would otherwise hold up the
# whole detection step.
JOURNAL_TIMEOUT_S = 15


class RuleState(enum.Enum):
    """Condition of the managed rule file.

    ABSENT: no file, so automatic selection. VALID: an active supported rule
    pins a PCI. UNRECOGNIZED: the file exists but holds no active supported
    rule (commented out, malformed, edited by hand). UNREADABLE: it could not
    be read, so the configured state is unknown.
    """

    ABSENT = "absent"
    VALID = "valid"
    UNRECOGNIZED = "unrecognized"
    UNREADABLE = "unreadable"


@dataclasses.dataclass
class Gpu:
    """One display GPU in this run's snapshot: its identity and what it does now."""

    card: str  # "card2"
    node: str  # "/dev/dri/card2"
    pci: str  # "0000:12:00.0"
    vendor: str  # "1002"
    device: str  # "13c0"
    name: str  # human-readable name (lspci or fallback)
    in_use: bool  # running primary of this boot (journal)
    preferred: bool  # configured preferred (managed rule on disk)
    # What sysfs says about monitors plugged into this card's outputs.
    display_state: DisplayState = DisplayState.UNKNOWN
    connected_displays: list[str] = dataclasses.field(default_factory=list)

    @property
    def alias(self) -> str:
        """Use the trailing lspci model alias when available."""
        _, separator, model = self.name.rpartition(" [")
        if separator and model.endswith("]") and model[:-1]:
            return model[:-1]
        return self.name


@dataclasses.dataclass
class Detection:
    """A snapshot the UI is built from: every GPU, what the session chose this
    boot, and what the managed rule configures."""

    gpus: list[Gpu]
    running_card: str | None  # card picked by gnome-shell this boot
    running_card_error: str | None  # set when the journal could not be read
    preferred_pci: str | None  # PCI from the managed rule on disk
    conflicts: list[str]  # other udev rules setting the tag
    gnome_wayland: bool
    rule_state: RuleState = RuleState.ABSENT  # managed rule on disk
    rule_mtime: float | None = None  # epoch seconds of the managed rule file
    session_start: float | None = None  # epoch seconds gnome-shell started
    # Whether udev currently carries the preferred-GPU tag on the configured card;
    # None when nothing was configured or udev could not be asked.
    tag_applied: bool | None = None
    rule_inactive: bool = False

    def gpu_title(self, gpu: Gpu) -> str:
        """Disambiguate identical model aliases with their PCI address."""
        if any(
            other.pci != gpu.pci and other.alias == gpu.alias for other in self.gpus
        ):
            return f"{gpu.alias} (PCI {gpu.pci})"
        return gpu.alias


# Display-controller PCI device classes: 0x0300 (VGA) and 0x0302 (3D).
_LSPCI_DISPLAY_CLASSES = ("0300", "0302")
_LSPCI_MM_ADDR_RE = re.compile(r'^\s*([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9])\s+"')
_LSPCI_CLASS_CODE_RE = re.compile(r"\[([0-9a-fA-F]{4})\]\s*$")
_LSPCI_ID_TAIL_RE = re.compile(r"\s*\[[0-9a-fA-F]{4}\]$")


def parse_lspci_mm(output: str) -> dict[str, str]:
    """Map PCI address -> display name from `lspci -Dmmnn` machine output.

    Each line is `ADDR "CLASS [code]" "VENDOR [id]" "DEVICE [id]" ...`. Only
    display-controller classes (0x0300 VGA, 0x0302 3D) are kept; the trailing
    `[id]` is stripped from the vendor and device so the name is
    "<vendor> <device>".
    """
    names: dict[str, str] = {}
    for line in output.splitlines():
        addr_match = _LSPCI_MM_ADDR_RE.match(line)
        if not addr_match:
            continue
        addr = addr_match.group(1)
        fields = re.findall(r'"([^"]*)"', line)
        if len(fields) < 3:
            continue
        class_field, vendor, device = fields[0], fields[1], fields[2]
        code_match = _LSPCI_CLASS_CODE_RE.search(class_field)
        if not code_match or code_match.group(1) not in _LSPCI_DISPLAY_CLASSES:
            continue
        vendor = _LSPCI_ID_TAIL_RE.sub("", vendor)
        device = _LSPCI_ID_TAIL_RE.sub("", device)
        name = " ".join(part for part in (vendor, device) if part).strip()
        if name:
            names[addr] = name
    return names


def lspci_names() -> dict[str, str]:
    """Map PCI address -> display name via `lspci -Dmmnn`; {} when lspci is
    missing or fails (names then fall back to vendor:device)."""
    try:
        out = subprocess.run(
            ["lspci", "-Dmmnn"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if out.returncode != 0:
        return {}
    return parse_lspci_mm(out.stdout)


def fallback_name(vendor: str, device: str) -> str:
    """Name for a card when lspci gave nothing: the PCI vendor and device ids."""
    return f"PCI v0x{vendor} d0x{device}"


# gnome-shell logs the primary selection once per session start, in two
# forms:
#   rule mode:  GPU /dev/dri/cardN selected primary given udev rule
#   auto mode:  Boot VGA GPU /dev/dri/cardN selected as primary
PRIMARY_LINE_RE = re.compile(r"GPU /dev/dri/(card[0-9]+) selected (?:as )?primary")


def primary_card_from_line(line: str) -> str | None:
    """Card name ('cardN') from a gnome-shell primary-selection journal line."""
    m = PRIMARY_LINE_RE.search(line)
    return m.group(1) if m else None


def last_primary_card(lines: list[str]) -> str | None:
    """Card from the last primary-selection journal line, or None."""
    card = None
    for line in lines:
        card = primary_card_from_line(line) or card
    return card


def gnome_shell_pids_for_uid(
    tree: dict[int, tuple[int, str, int | None]], uid: int
) -> list[int]:
    """gnome-shell pids owned by `uid`, sorted and deduplicated.

    Scopes the running-primary attribution to our user without logind:
    other users'/sessions' shells never count. Pids whose uid is unknown
    (unreadable status) never match.
    """
    found = set()
    for pid, (_ppid, comm, pid_uid) in tree.items():
        if comm == "gnome-shell" and pid_uid == uid:
            found.add(pid)
    return sorted(found)


def _process_tree(
    proc_root: str = "/proc",
) -> dict[int, tuple[int, str, int | None]]:
    """{pid: (ppid, comm, uid)} for the process table under `proc_root`.

    /proc/<pid>/stat is `pid (comm) state ppid ...`; comm may contain
    spaces and parentheses, so the line is split at the last ')'. The owner uid
    comes from the ownership of /proc/<pid> itself: one stat per process, rather
    than opening the status file of every process in the table to read one line.
    Unreadable entries are skipped (processes vanish mid-scan normally) and a
    process that vanished before it could be stat-ed keeps uid None. Non-UTF-8
    comm bytes are replaced, not fatal (see read_text).
    """
    tree: dict[int, tuple[int, str, int | None]] = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return tree
    for entry in entries:
        if not entry.isdigit():
            continue
        stat = read_text(f"{proc_root}/{entry}/stat")
        if not stat:
            continue
        try:
            head, rest = stat.rsplit(")", 1)
            comm = head.split("(", 1)[1]
            ppid = int(rest.split()[1])
        except (ValueError, IndexError):
            continue
        pid = int(entry)
        try:
            uid: int | None = os.stat(f"{proc_root}/{entry}").st_uid
        except OSError:
            uid = None  # vanished between the listing and the stat
        tree[pid] = (ppid, comm, uid)
    return tree


def _journal_argv(
    pid: int, since: str | None, user_journal: bool, executable: str = JOURNAL_UNIT
) -> list[str]:
    """Ask one journal for this shell's messages.

    The executable match guards against a recycled pid, `-q` drops journalctl's
    own headers and `-o cat` leaves bare message lines for
    primary_card_from_line. Selection lines are matched here, not with `--grep`:
    some distro builds of journalctl have no PCRE2 support and refuse the option
    outright.
    """
    argv = ["journalctl"]
    if user_journal:
        argv.append("--user")
    argv += ["-b", "-q", f"_PID={pid}", executable, "-o", "cat"]
    if since is not None:
        # Bounded to this shell: a previous session's choice must not answer
        # for the current one.
        argv += ["--since", since]
    return argv


def _journal_since(epoch: float | None) -> str | None:
    """journalctl `--since` value for a start instant, or None when unknown.

    Local wall clock, which is how journalctl reads the value back.
    """
    if epoch is None:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def _read_journal(argv: list[str], journal: str) -> tuple[list[str], str | None]:
    """Message lines from one query, plus what went wrong for `journal`.

    A journal that answers with nothing returns an empty list and no error; only
    a failed read reports an error. An empty journal therefore never masks a
    broken one, and the caller never guesses which of the two happened.
    """
    try:
        out = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=JOURNAL_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return [], f"{journal} journalctl could not be run ({error})"
    if out.returncode != 0:
        return [], f"{journal} journalctl exited with code {out.returncode}"
    return out.stdout.splitlines(), None


def running_primary(
    peer: tuple[int, str] | None = None,
) -> tuple[str | None, str | None]:
    """Card picked by gnome-shell in our session (e.g. 'card2'), and the
    error text when no journal could be read (None on success).

    The journal is scoped to the single gnome-shell pid owned by our uid;
    other users'/sessions' shells never count. With zero or multiple in-scope
    pids the attribution is ambiguous and (None, None) is returned - the
    existing "unknown" note covers it in the UI.

    Two journals are asked, in this order:

    1. `journalctl --user` - this user's own journal, readable without group
       membership. Where the system journal is restricted to adm or
       systemd-journal members it is the only one this app can read at all.
    2. `journalctl` - the system journal, for a session whose messages landed
       there instead, and for a distro without a user journal.

    Each query is bounded by the start time of the shell, so a previous
    session's selection never answers for the current one. A journal that cannot
    be read is only reported when neither journal answered: `journalctl --user`
    legitimately fails where no user journal exists, and warning about that on
    every start would train people to ignore the banner.
    """
    tree = _process_tree()
    pids = gnome_shell_pids_for_uid(tree, os.getuid())
    if peer is not None and peer[0] not in pids:
        # Linux may truncate the wrapped executable's comm; the socket identifies it.
        pids.append(peer[0])
    if len(pids) != 1:
        return None, None
    pid = pids[0]
    since = _journal_since(process_start_time(pid))
    errors: list[str] = []
    answered = False
    for user_journal, journal in ((True, "user"), (False, "system")):
        argv = _journal_argv(
            pid, since, user_journal, peer[1] if peer else JOURNAL_UNIT
        )
        lines, error = _read_journal(argv, journal)
        if error is not None:
            errors.append(error)
            continue
        answered = True
        card = last_primary_card(lines)
        if card is not None:
            return card, None
    if answered:
        return None, None
    return None, "; ".join(errors)


def process_start_time(
    pid: int, proc_root: str = "/proc", clock_ticks: int | None = None
) -> float | None:
    """Epoch seconds when `pid` started, or None when unreadable.

    /proc/<pid>/stat field 22 counts clock ticks since boot; /proc/stat
    `btime` is the boot epoch. The stat line is split at the last ')'
    because comm may contain spaces and parentheses.
    """
    if clock_ticks is None:
        clock_ticks = os.sysconf("SC_CLK_TCK")
    stat = read_text(f"{proc_root}/{pid}/stat")
    try:
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
    except (ValueError, IndexError):
        return None
    for line in read_text(f"{proc_root}/stat").splitlines():
        if line.startswith("btime "):
            try:
                return int(line.split()[1]) + ticks / clock_ticks
            except (ValueError, IndexError):
                return None
    return None


def rule_mtime(path: str = MANAGED_RULE) -> float | None:
    """Modification time of the managed rule file, or None when absent or
    unreadable."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


_KERNELS_RE = re.compile(r'(?<!\w)KERNELS\s*==\s*"([^"]+)"')


def managed_rule_pci_from_text(text: str) -> str | None:
    """PCI address pinned by an active preferred-GPU rule in `text`, or None.

    Comment lines and lines that do not assign the preferred-GPU tag are
    ignored, so a commented-out or unrelated KERNELS== never counts.
    """
    for line in join_continuations(text):
        if line.lstrip().startswith("#") or not sets_preferred_gpu(line):
            continue
        match = _KERNELS_RE.search(line)
        if match:
            return match.group(1)
    return None


def managed_rule_status(path: str = MANAGED_RULE) -> tuple[RuleState, str | None]:
    """Condition of the managed rule file and the PCI it pins (VALID only)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except FileNotFoundError:
        return RuleState.ABSENT, None
    except OSError:
        return RuleState.UNREADABLE, None
    pci = managed_rule_pci_from_text(text)
    if pci is None:
        return RuleState.UNRECOGNIZED, None
    return RuleState.VALID, pci


def is_gnome_wayland(
    session_type: str, xdg_current_desktop: str, native_shell_peer: bool
) -> bool:
    """Require native compositor evidence even when the desktop name is GNOME."""
    desktop = xdg_current_desktop.split(":")[-1].casefold()
    return (
        session_type.casefold() == "wayland"
        and desktop in ("", "gnome")
        and native_shell_peer
    )


def _peer_ids(connection: socket.socket) -> tuple[int, int]:
    creds = connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
    )
    pid, uid, _ = struct.unpack("iII", creds)
    return pid, uid


def _display_peer(display: str, connected: bool) -> tuple[int, int] | None:
    if not connected:  # A CLI process has no window or existing Wayland connection.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1)
            connection.connect(display)
            return _peer_ids(connection)

    # GDK can open a different display from WAYLAND_DISPLAY; its Wayland socket
    # is not exposed by PyGObject. Require a live connection to the named peer.
    try:
        descriptors = os.listdir("/proc/self/fd")
    except OSError:
        return None
    for fd in descriptors:
        try:
            if not os.readlink(f"/proc/self/fd/{fd}").startswith("socket:["):
                continue
            with socket.fromfd(
                int(fd), socket.AF_UNIX, socket.SOCK_STREAM
            ) as connection:
                if connection.getpeername() == display:
                    return _peer_ids(connection)
        except OSError:
            continue  # not a connected socket, or already closed
    return None


def _native_shell_peer(
    display: str, proc_root: str, *, connected: bool
) -> tuple[int, str] | None:
    """Identify the server of this socket, not an installed or same-uid bystander."""
    try:
        peer = _display_peer(display, connected)
        if peer is None:
            return None
        pid, uid = peer
        if pid <= 0 or uid != os.getuid():
            return None
        proc = os.path.join(proc_root, str(pid))
        executable = os.readlink(f"{proc}/exe")
        if os.path.basename(executable) != "gnome-shell" and not re.fullmatch(
            r"/nix/store/[a-z0-9]{32}-gnome-shell-[^/]+/bin/\.gnome-shell-wrapped",
            executable,
        ):
            return None
        argv = read_text(f"{proc}/cmdline").split("\x00")
        if not argv[0] or any(
            arg.partition("=")[0]
            in ("--nested", "--headless", "--devkit", "--virtual-monitor")
            for arg in argv[1:]
        ):
            return None
        with os.scandir(f"{proc}/fd") as descriptors:
            for fd in descriptors:
                try:
                    if re.fullmatch(r"/dev/dri/card[0-9]+", os.readlink(fd.path)):
                        return pid, executable
                except FileNotFoundError:
                    continue
    except OSError:
        return None
    return None


def _session_peer(
    proc_root: str = "/proc", *, window_is_wayland: bool | None = None
) -> tuple[int, str] | None:
    if window_is_wayland is False:
        return None
    display = os.environ.get("WAYLAND_DISPLAY")
    if not display or "WAYLAND_SOCKET" in os.environ or "SSH_CONNECTION" in os.environ:
        return None
    if not os.path.isabs(display):
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not os.path.isabs(runtime):
            return None
        display = os.path.join(runtime, display)
    if not is_gnome_wayland(
        os.environ.get("XDG_SESSION_TYPE", ""),
        os.environ.get("XDG_CURRENT_DESKTOP", ""),
        True,
    ):
        return None
    return _native_shell_peer(display, proc_root, connected=window_is_wayland is True)


def gnome_wayland_session(
    proc_root: str = "/proc", *, window_is_wayland: bool | None = None
) -> bool:
    """Whether the actual display peer is a native GNOME Wayland compositor."""
    return _session_peer(proc_root, window_is_wayland=window_is_wayland) is not None


def configured_tag_applied(
    gpus: list[Gpu], preferred_pci: str | None, rule_state: RuleState
) -> bool | None:
    """Ask udev whether the preferred-GPU tag is on the configured card now.

    None when there is no answer to give: automatic selection has no tag for udev
    to hold, the configured GPU is not among the detected cards, or udev could not
    be consulted.

    One udevadm call per refresh buys a fact no file on disk can give: whether the
    rule written earlier is the rule udev is acting on now.
    """
    if rule_state is RuleState.ABSENT:
        return None
    card = next((g.card for g in gpus if g.pci == preferred_pci), None)
    if card is None:
        return None
    return tag_applied(card)


def detect(*, window_is_wayland: bool | None = None) -> Detection:
    """Read the inventory and session state for a GTK display or a displayless CLI."""
    gpus = []
    try:
        entries = sorted(os.listdir("/sys/class/drm"))
    except OSError:
        entries = []
    names = lspci_names()
    for entry in entries:
        # Only real cards ("cardN"); connectors are "cardN-CONN".
        if not re.fullmatch(r"card[0-9]+", entry):
            continue
        pci = os.path.basename(os.path.realpath(f"/sys/class/drm/{entry}/device"))
        # The shared display-GPU contract (display class, bound driver,
        # exactly one card per PCI, /dev/dri node).
        if is_display_gpu(pci) != entry:
            continue
        pdir = f"/sys/bus/pci/devices/{pci}"
        vendor = read_text(f"{pdir}/vendor").removeprefix("0x").lower()
        device = read_text(f"{pdir}/device").removeprefix("0x").lower()
        card_displays = displays(entry)
        gpus.append(
            Gpu(
                card=entry,
                node=f"/dev/dri/{entry}",
                pci=pci,
                vendor=vendor,
                device=device,
                name=names.get(pci) or fallback_name(vendor, device),
                in_use=False,
                preferred=False,
                display_state=card_displays.state,
                connected_displays=card_displays.connected_names,
            )
        )
    peer = _session_peer(window_is_wayland=window_is_wayland)
    native_session = peer is not None
    running_card, running_card_error = running_primary(peer) if peer else (None, None)
    rule_state, preferred = managed_rule_status()
    for g in gpus:
        g.in_use = g.card == running_card
        g.preferred = g.pci == preferred
    return Detection(
        gpus=gpus,
        running_card=running_card,
        running_card_error=running_card_error,
        preferred_pci=preferred,
        # A rule this app cannot read is not reported as a conflict here: it
        # cannot be judged without root, and the helper refuses to write until it
        # has read every rule it is about to contradict.
        conflicts=scan_rules().conflicts,
        gnome_wayland=native_session,
        rule_state=rule_state,
        rule_mtime=rule_mtime(),
        session_start=process_start_time(peer[0]) if peer else None,
        tag_applied=configured_tag_applied(gpus, preferred, rule_state),
        rule_inactive=bool(PUBLICATION and preferred and not PUBLICATION.owns_live()),
    )

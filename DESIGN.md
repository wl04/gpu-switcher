# gpu-switcher — Design notes

What the app does and why it is built this way. For usage see
[README.md](README.md); for build and release instructions see
[CONTRIBUTING.md](CONTRIBUTING.md).

## Scope

**GNOME / Wayland (Mutter) only.** KDE Plasma and X11 are not supported; see
[What a Plasma or X11 port would take](#what-a-plasma-or-x11-port-would-take-not-supported-today)
for what supporting them would involve and why the verification signal is the blocker.

## Technology

Python 3 + GTK 4 (PyGObject); no compilation step.

- One language for the GUI app and the privileged helper; they share the
  D-Bus protocol and the detection logic.
- The `.deb` is assembled from source files; the runtime dependencies
  (`python3`, `python3-gi`, `libgtk-4-1`, ...) are standard on Ubuntu/Debian.
- The architecture (D-Bus protocol, helper contract) is independent of the
  UI technology.

i18n: all strings go through gettext — `po/gpu-switcher-{en,ru}.po` compiled
with `msgfmt` (build-time `gettext` dependency) and installed to
`/usr/share/gpu-switcher/locale/{lang}/LC_MESSAGES/`. Adding a language =
adding one `.po` file. Catalogs are looked up in that installed directory and
then in the checkout's `data/locale/` (`i18n.localedirs()`); the helper consults
the same list, so running it from a source tree answers in the caller's language
as well. The languages the helper accepts come from the shipped catalogs.

## How activation works (why a reboot is not strictly required)

Mutter reads the udev tag `mutter-device-preferred-primary` from the card's
**current tags** when the DRM backend initializes at **session start**; it
does not re-read tags mid-session. udev keeps two tag lists per device: the
cumulative `TAGS` (kept until the device's udev entry is replaced — in
practice, a reboot) and `CURRENT_TAGS` (recomputed on every uevent).
Consequences:

- After the rule file changes, the current tags are stale until udev
  re-runs its rules:
  - **reboot** — udev re-evaluates the devices at boot, or
  - `udevadm control --reload-rules` + scoped
    `udevadm trigger --subsystem-match=drm --settle` — udev re-emits the DRM
    events and every card's current tags are recomputed under the new rule
    (only the configured card carries the tag); a **logout/login** is then
    enough (gnome-shell restarts and reads the fresh current tags).
- The UI offers **Log out** only for a pending login, after a successful udev
  refresh. For a pending reboot it offers **Reboot now** instead. Both actions
  concern the saved preference, never an unsaved radio selection. The refresh
  runs as part of Apply under the same polkit authorization.
- Mutter's own docs phrase it the same way: "Reboot or manual triggering of
  udev rules to make it take effect may be required."

## Architecture

```
┌──────────────────────────────┐        ┌──────────────────────────────────────┐
│  gpu-switcher (GTK4, user)   │        │  helper (root, D-Bus-activated,      │
│                              │  D-Bus │  on demand, idle-exit ~60 s)          │
│  • enumerate GPUs (/sys)     │◄──────►│  • polkit CheckAuthorization         │
│  • journal → running primary │        │  • write/remove udev rule (+ backup) │
│  • managed rule → configured │        │  • reload-rules (+ scoped trigger)   │
│  • login1 → reboot, session  │
│    manager → logout          │        │  • refuses if conflicts found        │
└──────────────────────────────┘        └──────────────────────────────────────┘
```

### D-Bus interface (system bus)

- Service `com.github.wl04.gpu_switcher.Helper` (D-Bus names cannot contain
  `-`), object `/com/github/wl04/gpu_switcher/Helper`.
- Methods (all async from the app's point of view):
  - `SetPrimary(pci: s, locale: s) → (ok: b, message: s, backup_path: s,
    refresh_ok: b)` — writes the rule (or confirms it is already in place),
    then runs the udev refresh under the same authorization.
  - `SetAuto(locale: s) → (ok: b, message: s, refresh_ok: b)` — removes only
    the managed rule, then runs the same refresh.
- The refresh lives inside SetPrimary/SetAuto: one polkit prompt covers the
  rule change and its activation; a failed refresh is reported per call
  (`refresh_ok` is false) and leaves reboot as the fallback.
- The helper quits ~60 s after the last call (never while an operation is in
  flight: the interactive polkit dialog alone may outlast that); the D-Bus
  broker re-activates a fresh process from the on-disk code on the next call,
  so a package upgrade cannot leave a stale helper serving old method
  signatures.
- At most one mutating call runs at a time. A second one gets the
  `com.github.wl04.gpu_switcher.Error.Busy` D-Bus error; an unexpected
  failure releases the lock and is reported as
  `com.github.wl04.gpu_switcher.Error.Internal` (details go to the journal).
  Expected, user-facing failures are returned in the reply tuple
  (`ok = false` plus a localized `message`).
- All long work is asynchronous (polkit via `connection.call`, `udevadm` via
  `Gio.Subprocess` with a per-step timeout; a timed-out child is killed), so
  the helper's main loop stays responsive. The client's call timeout is
  derived from the helper's worst case (`core/udev.py`).
- `locale` is passed explicitly: a root-activated helper has **no user locale
  in its environment**, so the helper's reply messages are translated from
  the caller's locale (normalized to a shipped catalog language). The polkit
  dialog text is not affected: it comes from the policy file and the
  authentication agent's own locale.

### Polkit

- Custom action `com.github.wl04.gpu_switcher.set-primary`, `auth_admin`,
  localized `message`; the policy file is installed to
  `/usr/share/polkit-1/actions/gpu-switcher.policy`.
- `auth_admin`, not `auth_admin_keep`. The D-Bus config lets any user of the
  session call the helper, so this check is the only thing between a background
  process and `/etc/udev/rules.d`; a cached authorization would let one prompt
  cover every later call until logout. Each operation is authorized on its own,
  whether Apply writes a GPU preference or restores automatic selection.
  The app adds no prompt cache of its own: action buttons are insensitive while an
  operation is in flight, and a helper already working answers another call with
  `com.github.wl04.gpu_switcher.Error.Busy`.
- The privileged mechanism is a **D-Bus-activated system-bus helper**:
  the broker starts it on demand as the hardened systemd unit
  `gpu-switcher-helper.service` (root; `ProtectSystem=strict`, write access
  limited to `/etc/udev/rules.d`; no setuid, no resident root daemon, no
  pkexec). The helper checks authorization itself over raw D-Bus
  (`org.freedesktop.PolicyKit1.Authority.CheckAuthorization`); the GUI app
  never talks to polkit directly. Raw D-Bus is used because there is no Python
  Polkit typelib on the target systems — zero extra dependencies.
- Reboot uses login1's standard action (`org.freedesktop.login1.reboot`);
  Log out goes through the GNOME session manager on the session bus — no
  custom policy for either.

### Managed rule file

The managed file is `/etc/udev/rules.d/61-mutter-primary-gpu.rules`: one rule
line pinning the card (`KERNELS=="<PCI>"`, vendor/device) and tagging it
`mutter-device-preferred-primary`, backups as
`.bak.<UTC-timestamp>.<random-suffix>`, and a conflict scan that blocks the switch
when any *other* rule assigns the tag (every assignment on a line is inspected and
`\` continuations are joined). A rule the scan cannot read is a separate finding,
never a conflict: the app ignores it and the helper, which repeats the scan as
root, refuses the switch while naming the file it could not read. Hand-written
rules for the same tag coexist with the app's; `udevadm verify` runs when
available.

### Detection (unprivileged, app side)

1. **Enumerate**: `/sys/class/drm/card*` → `device` symlink → PCI address;
   keep only display-controller classes (`0x030000` VGA, `0x030200` 3D
   controller) with a bound driver. `core/connectors.py` reads the connector
   status the same directory tree publishes.
2. **Name**: `lspci -Dmmnn`; fallback: `PCI v<vendor> d<device>` (no
   hard-coded GPU table).
3. **Running primary**: latest line matching `GPU /dev/dri/cardN selected (as
   )?primary`, read from this user's own journal (`journalctl --user`) and only
   then from the system journal: a normal user can always read their own journal,
   while the system one is restricted to `adm` / `systemd-journal` members on many
   distros. mutter logs `GPU /dev/dri/cardN selected primary given udev rule` in
   rule mode and `Boot VGA GPU /dev/dri/cardN selected as primary` in auto mode.
   The app queries the journal only on a verified native GNOME display. It
   matches the single `gnome-shell` PID owned by the current UID (from
   `/proc/<pid>` ownership) and bounds the query to that Shell's start time.
   Zero or multiple matching PIDs leave the running primary unknown. The app
   matches selection lines itself: `journalctl --grep` requires a PCRE2 build.
4. **Configured preference**: the managed rule's `KERNELS` value, plus the
   conflict scan (the root helper repeats it authoritatively).
5. **Tag evidence**: `udevadm info --query=property` reports the TAGS list udev
   holds for the configured card, which an ordinary user may read. It answers a
   question the rule file cannot: whether udev is acting on that rule now. Asked
   only when a rule and a configured card exist; "udev could not be asked" is kept
   apart from "udev does not carry the tag", and the evidence is only ever used to
   make the diagnosis worse, never better (a tag can survive a reload that failed).
6. **Session guard**: a Wayland session with a GNOME (or unset) desktop name is
   eligible only if the current Wayland socket's peer is this user's `gnome-shell`,
   has a primary `/dev/dri/cardN` descriptor open, and is not running in a
   nested, headless, devkit or virtual-monitor mode. An SSH environment, an
   inherited `WAYLAND_SOCKET`, or missing peer evidence leaves the app read-only.
   The GUI must also be using GDK's Wayland backend with an open connection to
   that socket; an inherited display name cannot authorize an X11 window.
   Otherwise the inventory and saved preference remain available without a
   running-GPU badge. Apply (including auto), logout and reboot recheck the
   session before dispatch and refresh stale controls. This UI check does not
   replace helper-side polkit.

### Commands in a terminal

`gpu-switcher list` and `status` use the same detection code as the window.
`version` reports the installed package version.

- **Why there is no `set` verb.** Writing a rule needs three things a shell does
  not provide: an announced consequence, a confirmation, and a polkit prompt a
  terminal cannot show (`CheckAuthorization` describes the caller's window). So
  applying a preference (including auto) is a GUI operation; the CLI is read-only.
- **GTK is imported only for the window.** The wrapper hands every command line
  to `cli.run()`, which imports `main` in the no-command branch. `gpu-switcher
  list` therefore works over SSH, where the user has no display server.
- **Terminal labels describe the saved state.** `list` prints full device names
  and a **Preferred (configured)** badge. The window uses model aliases and a
  radio that can represent an unsaved choice. Neither changes the running mark.
- **The state is read with `Outcome.idle`.** A terminal read has no GUI apply outcome
  behind it and must not claim one; the state comes from the disk and session
  evidence alone.
- **Exit codes are the contract.** 0 when the answer was given, 2 when the command
  line was wrong (usage on stderr), 1 when nothing could be read. A read that finds
  a problem still exits 0: the problem is the answer.

## UI

One window (Adwaita, no custom CSS):

- GPU rows: radio for the preference being edited, a symbolic **In use now**
  mark for the running adapter, and a monitor icon with each connected output.
  Unknown display status is distinct from no display connected. Each GPU has an
  independent hardware disclosure with its full name, PCI address and DRM node.
  One bordered list separates the choices. Rows, confirmations and status messages
  use the model alias; the PCI address distinguishes cards with the same alias.
- The window fits its content at the current width. When space is limited, the
  device list, messages and help scroll together above the visible action buttons.
- Apply to a card whose outputs are all free adds a warning to the confirmation:
  the session can end up with no screen until a cable is moved onto one of that
  card's outputs, which the app cannot fix from software.
- Radio selection: each GPU plus **System default (auto)**. An unsaved selection
  reveals the saved preference above the footer buttons without changing their height.
- **Apply** confirms a changed preference and requests polkit authorization:
  `SetPrimary` for a GPU or `SetAuto` for the system default.
- **Reboot now** — offered for pending reboot; two confirmations → login1 `Manager.Reboot`.
- **Log out** — offered for pending login; calls `Logout` on the GNOME session
  manager without a separate polkit prompt. Neither session action is shown in
  other states.
- **Refresh** — re-read GPUs, the rule on disk and the running adapter; needs no
  authorization. Returning to the window does the same automatically when the
  snapshot is older than ~15 s and nothing is in flight (a confirmation dialog or
  an action awaiting its reply) — re-detection rebuilds the content, so it never
  happens under the user's hands.
- Contextual status banners: applied / denied / conflict / unavailable
  configured GPU / unknown outcome after a timeout.
- The status row explains a pending login, pending reboot, ignored rule, or
  unknown running GPU. Active and automatic states need no summary row; a
  specific rule warning also takes precedence over a generic unknown message.
  `gpu_state.py` derives the state from the running adapter, managed rule,
  session and rule timestamps, udev tag and outcome of the last Apply.
- Collapsible verification hint: the exact `journalctl` command to confirm
  after restart; expanded by default only when the state is unknown or ignored.

Interaction rules: privileged calls are async (the buttons are disabled while
an operation or a re-detection runs; the UI never blocks, detection runs on a
worker thread); Apply changes the udev rule, and every destructive step
has a confirmation dialog.

## What a Plasma or X11 port would take (not supported today)

**The lever is different on every compositor.** What the app really changes is which
GPU the *compositor* treats as primary, and that is compositor-specific:

- **Mutter (GNOME on Wayland)** — a udev tag, `mutter-device-preferred-primary`, read
  when the session starts. Mutter also logs which card it picked, which is the
  evidence the app reports.
- **KWin (Plasma on Wayland)** — an environment variable, `KWIN_DRM_DEVICES`: a
  colon-separated list of DRI device paths whose first entry becomes the primary
  ([KWin !9003](https://invent.kde.org/plasma/kwin/-/merge_requests/9003)). There is
  no udev rule to write, so the change goes into the session environment (a systemd
  user environment entry or `~/.config/environment.d/`) - no root needed, but a
  different privilege story and a different rollback story. Card numbering is not
  stable across reboots or unbind/rebind, so paths must be resolved from PCI
  (`/dev/dri/by-path/`) at write time instead of remembered.
- **X11 (Xorg)** — an `OutputClass` section in `/etc/X11/xorg.conf.d/` matching the
  driver with `Option "PrimaryGPU" "true"`. Root again, and that file is shared with
  whatever else configures X. Per-process render offload (`DRI_PRIME=1`,
  `xrandr --setprovideroffloadsink`, the vendor offload variables) answers a *different*
  question: which GPU renders one application, not which one drives the screen.

**Evidence is the hard part, not writing.** The state machine (active / pending
login / pending reboot / ignored / unknown) rests on two observable facts on GNOME:
the tag udev actually applied, and the compositor naming the card it chose. Neither
is established for KWin or Xorg, and a port that cannot confirm its own result would
sit in "unknown" after every Apply. The verification signal has to be found before
the writing mechanism is built, not after.

**What already carries over:** GPU enumeration and PCI naming, the per-card display
outputs read from sysfs, the helper's rule discipline (atomic write, backups,
retention, verification), the D-Bus and polkit shape, and the state machine and UI
states.

**Cross-GPU compositing is the cost.** KWin's !9003 describes a hybrid laptop
composited on the iGPU while the only active output was an external monitor on the
discrete card. That is why this app reports display-connected outputs per card
instead of guessing from card order, and why Apply to a card with no connected
display is warned about.

**Explicit non-goals for such a port:** one udev rule claimed to work for all
compositors; writing a user's session environment from the root helper (that is the
user's own configuration, and it does not belong to a privileged process).

## File layout

```
gpu-switcher/
├── data/
│   ├── gpu-switcher.desktop
│   ├── polkit/gpu-switcher.policy
│   ├── dbus/com.github.wl04.gpu_switcher.Helper.service
│   │   # D-Bus activation (SystemdService=, Exec= fallback; file name must be
│   │   # exactly <service name>.service)
│   ├── dbus/system.d/com.github.wl04.gpu_switcher.Helper.conf
│   │   # system-bus policy: root owns the helper name, any user may call it
│   ├── icons/          # app icon + symbolic
│   └── locale/         # compiled .mo (built from po/)
├── debian/
│   ├── control  gpu-switcher.manpages  source/format  rules
│   ├── changelog  copyright  postinst  postrm  lintian-overrides
│   └── gpu-switcher-helper.service    # systemd unit for the helper
├── man/gpu-switcher.1        # @VERSION@ / @DATE@ rendered by `make man`
├── po/                 # gpu-switcher-en.po  gpu-switcher-ru.po
├── src/
│   ├── wrapper/gpu-switcher           # installed as /usr/bin/gpu-switcher
│   └── gpu_switcher/
│       ├── main.py                    # GTK4 UI: builds widgets, decides
│       │                              #   nothing (see decisions.py)
│       ├── cli.py                     # read-only terminal front-end: list,
│       │                              #   status, version; imports GTK only for
│       │                              #   the window
│       ├── detect.py                  # GPU enumeration, names, running/configured
│       │                              #   primary, conflicts, session guard
│       ├── selection.py               # pure radio-selection logic
│       ├── decisions.py               # pure presentation decisions: what a GPU
│       │                              #   row advertises, what Apply means for a
│       │                              #   selection, which warning a snapshot
│       │                              #   deserves first
│       ├── state.py                   # operation outcome, banner/button rules
│       ├── gpu_state.py               # pure derived state: what runs now versus
│       │                              #   what is configured, and the row that
│       │                              #   result gets
│       ├── bus.py                     # D-Bus clients: helper, login1, session
│       │                              #   manager
│       ├── i18n.py                    # gettext setup; the helper shares its
│       │                              #   catalog directories
│       ├── core/                      # shared by app and helper (stdlib only,
│       │   │                          #   no gi import)
│       │   ├── udev.py                # rule constants, timeouts, rule scan
│       │   ├── gpu.py                 # PCI validation, GPU resolution, rule text
│       │   └── connectors.py          # sysfs connector states: what is plugged
│       │                              #   into a card
│       └── helper/                    # root D-Bus service
│           ├── __main__.py            # entry: python3 -m gpu_switcher.helper
│           ├── service.py             # D-Bus object, dispatch, lock, idle timer
│           ├── auth.py                # raw-D-Bus polkit CheckAuthorization
│           ├── rule_store.py          # atomic rule write, backups, removal
│           ├── udev.py                # async udevadm steps and verification
│           └── errors.py              # HelperFailure
├── tests/                             # unit tests (stdlib unittest), one
│                                      #   test_<module>.py per area
├── tools/
│   ├── build-deb.sh                   # .deb builder (plain dpkg-deb)
│   ├── render-man.sh                  # man header (@VERSION@ / @DATE@) from
│   │                                  #   debian/changelog
│   ├── screenshot.sh                  # render the window to PNG in a language
│   ├── screenshot.py                  # the GTK render that script drives
│   ├── verify-helper-sandbox.sh       # probe the unit's sandbox on a real system
│   ├── release.sh                     # prepare a release PR; publish a verified SHA
│   ├── ci_changed_jobs.py             # select jobs from changed build inputs
│   └── verify_release_checks.py       # check hosted CI and desktop evidence for a release SHA
├── .github/workflows/ci.yml           # routine checks on PRs and main
├── .github/workflows/desktop-preflight.yml  # merged release commits and manual runs
├── docs/screenshot.png
├── Makefile  pyproject.toml  requirements-dev.txt
├── DESIGN.md                       # this file
├── README.md  CONTRIBUTING.md  ROADMAP.md
└── LICENSE
```

## Packaging

- Package `gpu-switcher` (`Architecture: all`); GApplication/desktop ID
  `com.github.wl04.gpu-switcher`; the D-Bus service name uses `gpu_switcher`
  (hyphens are not allowed in D-Bus names).
- `tools/build-deb.sh` (plain `dpkg-deb`, no debhelper required) is the
  canonical build; `debian/` (control, rules, manpages, changelog, copyright,
  postinst, postrm, `gpu-switcher-helper.service`; source format `3.0 (quilt)`) supports
  the `dpkg-buildpackage -us -uc` flow. Both paths call the same
  `make install` target (the single file list), which also compiles the
  catalogs with `msgfmt`, so their contents are identical by construction. The
  `.deb` version is read from the top entry of `debian/changelog` (single
  source of truth).
- Installed docs: `changelog.Debian.gz` (gzip-compressed per Debian policy),
  plain `copyright`, gzipped man page. Its `.TH` header comes from `make man`,
  which renders the `@VERSION@` / `@DATE@` tokens in `man/gpu-switcher.1` from
  the changelog's top entry into `build/man/` (both build paths install that
  file), so an installed page cannot name a version or a date the package never
  had.
- Maintainer scripts are hand-written and shared by both build paths
  (`dh_installsystemd` is disabled in `debian/rules`). `postinst` reloads systemd
  (an upgraded unit file is not picked up otherwise) and, on an upgrade only,
  `try-restart`s a helper that is still running so the next call gets the new
  code; `postrm` reloads systemd again once the unit files are gone. `systemctl`
  is called directly; the deviation from `deb-systemd-invoke` is justified in
  `debian/gpu-switcher.lintian-overrides`.
- `postrm` leaves the managed rule and its `.bak.*` backups in place on
  `apt remove` — they are the user's primary-GPU choice, not package data.
- Quality gates: `lintian` clean on the built `.deb`, `dpkg-deb --info` /
  `--contents` sanity, `systemd-analyze verify` on the helper unit (CI).

## Versioning

- The `.deb` version is `<upstream>-<revision>` (e.g. `0.1.0-26`):
  `<upstream>` is the semver-style app version, `<revision>` counts
  public releases. The top entry of `debian/changelog` is the single
  source of truth (per Debian policy, `debian/control` has no `Version:`).
- `gpu_switcher.__version__` (what `gpu-switcher version` prints) and
  `pyproject.toml` carry the upstream part. Release preparation synchronizes
  both before desktop verification; publication tags the tested commit without
  changing its files. See [Releasing](CONTRIBUTING.md#releasing).
- **Revision `-NN`**: bumped by every public release.
- **Patch (`0.1.0 → 0.1.1`)**: bug fixes, hardening, and maintenance
  only — no new user-facing features, no breaking changes.
- **Minor (`0.1.x → 0.2.0`)**: new user-facing features (the roadmap
  items).
- **Major / `1.0.0`**: a stable release; breaking contract changes.
- When the upstream component changes, the Debian revision restarts
  from 1 (e.g. `0.1.1-1`, not `0.1.1-27`).

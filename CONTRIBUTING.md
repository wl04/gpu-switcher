# Contributing

Thanks for helping out. This page covers building, testing and releasing
`gpu-switcher`; for the architecture (polkit, D-Bus helper, detection) read
[DESIGN.md](DESIGN.md).

## Setup

- Plain Python 3 (>= 3.12) + PyGObject (GTK 4); there is nothing to compile.
- Dev tools (not package dependencies) are pinned in `requirements-dev.txt`.
  Create the venv the checks use and install them into it:

  ```sh
  uv venv --system-site-packages .venv
  uv pip install --python .venv/bin/python -r requirements-dev.txt
  ```

  `--system-site-packages` is required, not a convenience: the tests import `gi`
  from the system dist-packages. `make` uses `.venv/bin/python` when it exists and
  the system `python3` otherwise (that is what CI runs).
- The release tests use Git and `dpkg-parsechangelog` (`dpkg-dev`) with temporary
  local remotes. They do not need Docker, GitHub credentials, or network access.
- gettext catalogs (`po/`) compile with `msgfmt` (build-time `gettext`
  dependency).

## Checks

Run before every commit:

- `make test` — unit tests. Plain stdlib `unittest` (no test-framework
  dependencies); test names follow `Operation_Behavior_Context`.
- `make lint` — ruff lint and format check.
- `make lint-shell` — shellcheck over the build and desktop-test scripts and the
  maintainer scripts, which run as root under `/bin/sh`. `shellcheck` comes from
  the pinned `shellcheck-py` wheel, so the gate is versioned like the Python tools.
- `make typecheck` — mypy over `src/` and `tests/`; `disallow_untyped_defs` is
  enforced for the pure modules (`core/*`, `cli`, `decisions`, `selection`,
  `state`, `gpu_state`, `i18n`, `detect`) and the test modules listed in
  `pyproject.toml`. The helper package and the GTK UI are checked for type errors
  only: PyGObject ships no stubs, so a Gio/Gtk annotation there documents the
  contract rather than constrains it.
- `make coverage` — run the unit tests under coverage. The floor in `pyproject.toml`
  must pass even with the window-building tests skipped. Raise it when coverage
  goes up; never lower it to make a red build green.
- `make locale` — compile the gettext catalogs into the source tree.
- `make package` — build the `.deb`.

[Routine CI](.github/workflows/ci.yml) runs on every PR and push to `main`.
It always runs the headless and Xvfb tests, lint and type checks, and the Nix
installed-package check. Two jobs are conditional:

| Changed paths | Debian `packages` | `nixos-switching` VM |
| --- | --- | --- |
| Repository docs only (not installed man pages or package metadata) | Skip | Skip |
| `nix/`, `flake.nix`, or `flake.lock` only | Skip | Run |
| Debian-only metadata, maintainer scripts, or Debian build/CI tools | Run | Skip |
| Shared inputs, both platforms, workflow changes, or unknown paths | Run | Run |

The selector compares the tested tree with the PR base or the previous `main`
tip. It runs both jobs if the base is unavailable. The Debian job builds and
lints both `.deb` variants, verifies the systemd unit, and uploads the packages.
The NixOS job boots a KVM guest. Neither job runs the Docker desktop preflight.
See [CI maintenance](docs/project-instructions.md#ci-maintenance) when changing
build inputs or job names.

The window tests are gated by `GPU_SWITCHER_GUI_TESTS=1` and skipped without it:
they assemble the real window, so they need a display, and a developer's live
session is not where a test belongs. To run them on Xvfb with a private session bus:

```sh
GDK_BACKEND=x11 GPU_SWITCHER_GUI_TESTS=1 dbus-run-session -- xvfb-run -a make test
```

Use `make coverage` in place of `make test` for the same measured run as CI.

## Unattended GNOME and Plasma tests

[Desktop preflight](.github/workflows/desktop-preflight.yml) tests **the merged
release commit on `main`**, not the PR head. A push to `main` that changes
`debian/changelog` triggers a read-only lookup: Docker runs only if that exact
SHA was introduced by a merged, same-repository PR labeled `release-candidate`.
A direct changelog edit is not sufficient. Opening, updating, or marking a PR
ready runs no desktop tests.

Maintainers can test any branch explicitly with
`gh workflow run desktop-preflight.yml --ref BRANCH` once the workflow exists
on the default branch. To run exactly the same harness locally:

```sh
make test-desktops
```

This requires access to a Linux Docker daemon. The first build downloads Ubuntu
26.04 and both desktop stacks. It builds and installs the checkout's `.deb` in
one image, then runs two disposable containers in sequence. Neither desktop
needs to be installed or running on the host.

- **Real desktop checks:** GNOME Shell with a virtual monitor; KWin with a
  virtual output and `plasmashell`. Each must publish a Wayland output and
  answer its shell-specific D-Bus probe. The installed `gpu-switcher list` and
  `status` run. A cold `gpu-switcher` launch must own its application bus name
  and commit a buffer to its own Wayland toplevel. The window probe checks that
  GPU detection finishes and the session is read-only: no running-GPU claim and
  no Apply, Reset, logout or reboot dispatch.
- **Simulated switching:** the same fixtures run against the installed package
  on both desktops. They distinguish the selected, configured and running
  cards, exercise pending activation and a missing configured GPU, and check
  Apply and Reset against temporary rule files with mocked authorization and udev.

The containers run as a non-root user with software rendering, private buses,
a temporary home and no runtime network, host mounts or DRM devices. A failed
probe or timeout fails the target and prints the desktop logs. No logout,
reboot or physical seat is involved. This does **not** verify physical scanout,
a GPU switch across login, or support for writing a KDE preference.

## End-to-end verification

On a real GNOME/Wayland machine: run the app, apply a switch through the
polkit prompt, restart the session, then confirm with

```sh
journalctl -b "_UID=$(id -u)" | grep -E 'GPU /dev/dri/card[0-9]+ selected (as )?primary'
```

Also check that the packaged unit's sandbox (`ProtectSystem=strict`,
`ProtectKernelTunables=yes`) still lets the helper write its rule and nothing
more:

```sh
sudo ./tools/verify-helper-sandbox.sh
```

It copies the `[Service]` section of `debian/gpu-switcher-helper.service` into a
throwaway unit, replaces only the process, and reports whether the probe could
write outside `/etc/udev/rules.d` (only `EROFS` counts as a correct refusal) and
whether that directory is still writable. Edit the unit and the probe follows it:
a sandbox change that breaks the helper has to fail here rather than on someone's
machine. The probe never writes to the rule directory — it asks with `access(2)`;
where it does write, and why, is in the script's header.

The udev refresh is a separate risk that neither `systemd-analyze verify` nor the
sandbox probe can see. On a multi-GPU machine with the package installed, apply a
switch and inspect

```sh
journalctl -u gpu-switcher-helper.service | grep -i 'udev refresh'
```

Expect `udev refresh: reload-rules, DRM trigger and tag check succeeded`.

## Packaging

- `tools/build-deb.sh` — plain `dpkg-deb` build.
- `dpkg-buildpackage -us -uc` — the `debian/` flow.
- Both paths build the same package; the version comes from the top entry of
  `debian/changelog`.

On x86-64 Linux, `nix build -L .#checks.x86_64-linux.installed` tests the installed
CLI, GTK runtime and isolated helper interpreter. For the NixOS module run
`nix build -L .#checks.x86_64-linux.nixos-switching` on a KVM-capable builder.
It boots a disposable guest, exercises the system bus and polkit, checks live DRM
tags across reboots, and switches between enabled, masked and disabled system
configurations. No manual VM or access to the host display is required. Neither
check verifies physical switching. Thanks to [remus-selea](https://github.com/wl04/gpu-switcher/pull/1)
for identifying the NixOS packaging and persistence requirements.

## Releasing

Use a clean checkout of `main` at the tip of `origin/main`, the development tools
above, `gettext`, `dpkg-dev`, `lintian`, and `gh` authenticated for `origin`.
`origin` must have one effective push URL, identical to its fetch URL. The
version includes the Debian revision (e.g. `0.6.0-1`).

1. **Prepare the candidate.** Put the changelog bullets in a file outside the
   checkout, one `  * ` bullet per line. Run:

   ```sh
   tools/release.sh prepare 0.6.0-1 ../release-notes/bullets.txt --dry-run
   tools/release.sh prepare 0.6.0-1 ../release-notes/bullets.txt
   ```

   In a disposable worktree, `prepare` writes the top `debian/changelog` entry
   (`URGENCY` defaults to `low`), syncs the upstream versions in `pyproject.toml`
   and `src/gpu_switcher/__init__.py`, runs the fast checks, builds and lints the
   `.deb`. A dry run is offline; the live command pushes `release/<version>`
   and opens a **draft** PR into `main` with the `release-candidate` label
   (created if absent). Rerun with revised bullets to update the same open,
   labeled PR. Automatic updates require the candidate to contain current `main`
   plus only the version and release-note edits. If the branch already exists
   without that PR, or has other changes, inspect it rather than overwriting it.
   A dry run previews local sources without inspecting remote branches. Neither
   form pushes `main`, creates a tag, or publishes a release.

2. **Review and merge.** Check the final version and changelog, keep the
   `release-candidate` label, and wait for routine CI. Merge when ready. There
   is no pre-merge desktop run to wait for.

3. **Wait for the merged SHA.** Fast-forward your clean `main` with
   `git pull --ff-only` and confirm it is the release PR's merged commit. Check
   the automatic runs for that SHA:

   ```sh
   sha=$(git rev-parse HEAD)
   gh run list --workflow ci.yml --branch main --event push --commit "$sha"
   gh run list --workflow desktop-preflight.yml --commit "$sha"
   gh run watch RUN_ID --exit-status  # repeat for both runs
   ```

   Check that routine CI ran and passed both `packages` and `nixos-switching`.
   If either failed, fix the cause and verify the new release SHA, or rerun **all
   jobs** for a transient failure. If either was skipped, inspect the path
   selector and release diff; a green workflow with a skipped job is not enough.
   If the desktop run is missing or skipped, check the label and merge SHA.
   For desktop recovery, a maintainer can run
   `gh workflow run desktop-preflight.yml --ref main` and verify the resulting
   SHA. Don't dispatch again if the matching run is queued, running, or green.
   If `main` advances, review the new tip before choosing it for release.

4. **Publish.** Both commands rebuild and lint the package from committed files
   and require the latest eligible runs for that **exact SHA** to have passed:
   the `packages` and `nixos-switching` jobs in the `ci.yml` push to `main`, and
   the `desktops` job and SHA-specific test step in `desktop-preflight.yml`.
   Both commands reuse the results; neither starts Docker. Missing, skipped,
   failed, or unreadable evidence stops publication. The publish dry run reads
   GitHub but creates no tag or release.

   ```sh
   tools/release.sh publish 0.6.0-1 --dry-run
   tools/release.sh publish 0.6.0-1
   ```

   The live command tags that commit as `v<version>`, records the asset's SHA-256
   in the annotation, pushes only that tag, and attaches the `.deb` to the GitHub
   release. There is no post-check version commit. A copy of the built package is
   kept at `../gpu-switcher_<version>_all.deb`. If publication stops after tagging,
   inspect the tag and compare that file's checksum before finishing the upload;
   never move or replace a release tag.

## Conventions

- Keep commits small and focused; behaviour changes come with a test that
  fails first.
- Callback contracts crossing the app/helper boundary are named aliases:
  `Translator` (i18n), `HelperDone` and `PowerDone` (bus), `StepDone`,
  `RefreshDone`, `OkDone` and `Cancellable` (helper/udev), `AuthDone`
  (helper/auth), `RuleWriteDone` (helper/rule_store). A new reply field or step
  extends the alias instead of restating a `Callable[...]` at each call site.
- Code and identifiers are in English; user-facing strings go through gettext
  (`po/`).

## Adding a language

The languages the project ships are the `po/gpu-switcher-<lang>.po` files: the
Makefile targets, both `.deb` build paths and the catalog tests derive the
language set from that directory, so a new translation is one file and a compile.

1. Add `po/gpu-switcher-<lang>.po`: copy `po/gpu-switcher-en.po`, keep the header entry
   (the empty `msgid ""`), and fill every `msgstr`.
2. Run `make locale`. The compiled catalog lands in `data/locale/<lang>/LC_MESSAGES/`,
   and `make package` / `tools/build-deb.sh` install it.
3. Run `make test`. The catalog guards then cover the new language on their own: every
   msgid needs a non-empty, non-fuzzy translation; every string the code asks for must
   be present in every catalog; and the committed `.mo` must answer exactly what its
   `.po` declares (that last one is why the `.po` and the regenerated `.mo` are
   committed together).

Nothing under `src/` lists languages: gettext resolves the catalog from
`LANGUAGE`/`LC_ALL` and falls back to English, so an untranslated string stays English
instead of breaking the UI. A language with a `.po` but no compiled catalog fails the
suite rather than shipping silently.

`tools/screenshot.sh <lang>` renders the window in that language, which is how
`docs/screenshot-ru.png` is produced.

## Updating the screenshot

`docs/screenshot.png` is English regardless of your system language:

```sh
make locale
tools/screenshot.sh        # en -> docs/screenshot.png
tools/screenshot.sh ru     # ru -> docs/screenshot-ru.png
```

The script sets `LANGUAGE`/`LC_ALL` for the app (gettext and GTK) and renders
the window to PNG with GTK itself (`tools/screenshot.py`), so it needs no
screenshot tool and works on Wayland. It must run in a graphical session; the
window shows your real GPU names and PCI addresses.

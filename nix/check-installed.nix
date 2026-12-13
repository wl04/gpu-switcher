{ runCommand, package }:

runCommand "gpu-switcher-installed" { } ''
  # No development shell, source checkout, user packages, or display.
  app=${package}/bin/gpu-switcher
  clean=(env -i HOME="$TMPDIR" LANG=C PATH=/no-tools)
  test "$("''${clean[@]}" "$app" version)" = 'gpu-switcher ${package.version}'
  "''${clean[@]}" "$app" list
  "''${clean[@]}" "$app" status

  for asset in \
    share/applications/com.github.wl04.gpu-switcher.desktop \
    share/icons/hicolor/scalable/apps/com.github.wl04.gpu-switcher.svg \
    share/dbus-1/system.d/com.github.wl04.gpu_switcher.Helper.conf \
    share/polkit-1/actions/gpu-switcher.policy \
    share/man/man1/gpu-switcher.1.gz; do
    test -s "${package}/$asset"
  done

  helper=$(sed -n 's/^Exec=//p' ${package}/share/dbus-1/system-services/*.service)
  test "ExecStart=$helper" = "$(grep '^ExecStart=' ${package}/lib/systemd/system/gpu-switcher-helper.service)"
  test "$helper" = '${package}/libexec/python -I -B -m gpu_switcher.helper'
  mkdir -p "$TMPDIR/untrusted/gpu_switcher"
  echo 'raise RuntimeError("imported from PYTHONPATH")' > "$TMPDIR/untrusted/gpu_switcher/__init__.py"
  "''${clean[@]}" PYTHONPATH="$TMPDIR/untrusted" PYTHONHOME="$TMPDIR/untrusted" \
    ${package}/libexec/python -I -B - <<'PY'
  import gettext
  import sys
  from pathlib import Path
  import warnings
  from gi import PyGIWarning
  warnings.simplefilter('error', PyGIWarning)
  from gpu_switcher import i18n, main
  from gpu_switcher.core.publication import PUBLICATION
  from gpu_switcher.helper import service, udev
  assert sys.flags.isolated
  assert main.Gtk.get_major_version() == 4
  assert PUBLICATION is None
  udevadm = Path(udev.UDEVADM)
  assert udevadm.is_absolute() and udevadm.is_file()
  assert udev.DRM_TRIGGER == [str(udevadm), 'trigger', '--subsystem-match=drm', '--settle']
  assert i18n.INSTALLED_LOCALE_DIR == '${package}/share/gpu-switcher/locale'
  gettext.translation(i18n.APP_NAME, i18n.INSTALLED_LOCALE_DIR, languages=['ru'])
  PY
  touch "$out"
''

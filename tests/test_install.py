"""Makefile install-layout tests.

`make install` is the single source of truth for the package file list. Each
test runs it against a throwaway copy of the tree and asserts that the
defaults keep the Debian layout while PREFIX, BINDIR, LIBDIR, DATADIR, PYDIR
and UNITDIR let a packaging derivation move every location without patching
the recipe.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _copy_tree(target: Path) -> None:
    def ignore(_dir: str, names: list[str]) -> list[str]:
        return [n for n in names if n in (".git", ".venv", "build", "__pycache__")]

    shutil.copytree(REPO, target, ignore=ignore)


class InstallLayout(unittest.TestCase):
    """One DESTDIR staged from one fresh copy of the tree per test."""

    def setUp(self) -> None:
        if shutil.which("make") is None or shutil.which("msgfmt") is None:
            self.skipTest("make or msgfmt is not available")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        _copy_tree(self.root)
        self.dest = Path(tmp.name) / "dest"
        self.dest.mkdir()

    def _install(self, *variables: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "make",
                "-C",
                str(self.root),
                "install",
                f"DESTDIR={self.dest}",
                *variables,
            ],
            capture_output=True,
            text=True,
        )

    def test_default_layout_keeps_the_debian_paths(self) -> None:
        result = self._install()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (
            "usr/bin/gpu-switcher",
            "usr/lib/python3/dist-packages/gpu_switcher/__init__.py",
            "usr/lib/python3/dist-packages/gpu_switcher/core/config.py",
            "usr/share/applications/com.github.wl04.gpu-switcher.desktop",
            "usr/share/icons/hicolor/scalable/apps/com.github.wl04.gpu-switcher.svg",
            "usr/share/icons/hicolor/symbolic/apps/com.github.wl04.gpu-switcher-symbolic.svg",
            "usr/share/gpu-switcher/locale/en/LC_MESSAGES/gpu-switcher.mo",
            "usr/share/gpu-switcher/locale/ru/LC_MESSAGES/gpu-switcher.mo",
            "usr/share/polkit-1/actions/gpu-switcher.policy",
            "usr/share/dbus-1/system-services/com.github.wl04.gpu_switcher.Helper.service",
            "usr/share/dbus-1/system.d/com.github.wl04.gpu_switcher.Helper.conf",
            "usr/lib/systemd/system/gpu-switcher-helper.service",
            "usr/share/doc/gpu-switcher/copyright",
        ):
            self.assertTrue((self.dest / path).is_file(), path)

    def test_every_python_source_is_installed(self) -> None:
        result = self._install()
        self.assertEqual(result.returncode, 0, result.stderr)
        for py in (self.root / "src" / "gpu_switcher").rglob("*.py"):
            rel = py.relative_to(self.root / "src")
            target = self.dest / "usr/lib/python3/dist-packages" / rel
            self.assertTrue(target.is_file(), str(rel))

    def test_prefix_moves_the_whole_tree(self) -> None:
        # PREFIX names the on-system location; DESTDIR stays the staging
        # root, so the tree lands at DESTDIR + PREFIX.
        result = self._install("PREFIX=/opt")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (
            "opt/bin/gpu-switcher",
            "opt/lib/python3/dist-packages/gpu_switcher/__init__.py",
            "opt/share/gpu-switcher/locale/ru/LC_MESSAGES/gpu-switcher.mo",
            "opt/lib/systemd/system/gpu-switcher-helper.service",
        ):
            self.assertTrue((self.dest / path).is_file(), path)

    def test_individual_directory_overrides(self) -> None:
        result = self._install(
            "BINDIR=/bin",
            "DATADIR=/share",
            "PYDIR=/py",
            "UNITDIR=/units",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (
            "bin/gpu-switcher",
            "share/applications/com.github.wl04.gpu-switcher.desktop",
            "py/gpu_switcher/core/udev.py",
            "units/gpu-switcher-helper.service",
        ):
            self.assertTrue((self.dest / path).is_file(), path)

    def test_empty_unitdir_skips_the_systemd_unit(self) -> None:
        result = self._install("UNITDIR=")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipping the systemd unit", result.stdout)
        self.assertFalse(
            (self.dest / "usr/lib/systemd/system/gpu-switcher-helper.service").exists()
        )

    def test_install_requires_destdir(self) -> None:
        result = subprocess.run(
            ["make", "-C", str(self.root), "install"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DESTDIR", result.stdout)


if __name__ == "__main__":
    unittest.main()

"""Check the staged payload without installing anything on the host."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstallTest(unittest.TestCase):
    def test_install_stages_payload_in_requested_layout(self) -> None:
        for options, prefix, site in (
            ([], "usr", "usr/lib/python3/dist-packages"),
            (
                ["PREFIX=", "PYTHON_SITE=/runtime/site-packages"],
                "",
                "runtime/site-packages",
            ),
        ):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                stage = Path(tmp)

                subprocess.run(
                    ["make", "install", f"DESTDIR={stage}", *options],
                    cwd=ROOT,
                    check=True,
                    stdout=subprocess.DEVNULL,
                )

                self.assertTrue((stage / prefix / "bin/gpu-switcher").is_file())
                helper = stage / site / "gpu_switcher/helper/__main__.py"
                catalogs = stage / prefix / "share/gpu-switcher/locale"
                self.assertTrue(helper.is_file())
                self.assertTrue((catalogs / "ru/LC_MESSAGES/gpu-switcher.mo").is_file())
                if not prefix:
                    self.assertFalse((stage / "usr").exists())

    def test_install_uses_configured_interpreter_for_helper_activation(self) -> None:
        interpreter = "/opt/gpu-switcher/libexec/python"
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            checkout.mkdir()
            shutil.copy2(ROOT / "Makefile", checkout)
            for directory in ("data", "debian", "po", "src"):
                shutil.copytree(ROOT / directory, checkout / directory)
            dbus_service = "com.github.wl04.gpu_switcher.Helper.service"
            (checkout / "data/dbus" / dbus_service).write_text(
                "[D-BUS Service]\nExec = /old/path/python -I -B -m gpu_switcher.helper\n"
            )
            (checkout / "debian/gpu-switcher-helper.service").write_text(
                "[Service]\nExecStart = /old/path/python -I -B -m gpu_switcher.helper\n"
            )
            stage = Path(tmp) / "stage"

            subprocess.run(
                ["make", "install", f"DESTDIR={stage}", f"HELPER_PYTHON={interpreter}"],
                cwd=checkout,
                check=True,
                stdout=subprocess.DEVNULL,
            )

            command = f"{interpreter} -I -B -m gpu_switcher.helper"
            dbus = stage / "usr/share/dbus-1/system-services" / dbus_service
            systemd = stage / "usr/lib/systemd/system/gpu-switcher-helper.service"
            self.assertEqual(dbus.read_text(), f"[D-BUS Service]\nExec={command}\n")
            self.assertEqual(systemd.read_text(), f"[Service]\nExecStart={command}\n")

    def test_install_rejects_interpreter_with_unsafe_characters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    "make",
                    "install",
                    f"DESTDIR={tmp}",
                    "HELPER_PYTHON=/opt/gpu&switcher/python",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("error: invalid HELPER_PYTHON", result.stderr)
            self.assertFalse((Path(tmp) / "usr").exists())

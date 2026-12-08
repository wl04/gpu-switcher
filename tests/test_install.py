"""Check the staged payload without installing anything on the host."""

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

"""Unit tests for the persistent GPU preference file layer
(gpu_switcher/core/preference.py).

Covers the file path, the strict format/parse contract, the read that must
never treat a broken file as "no preference", and the atomic write (directory
creation, file mode, temp-file cleanup on failure). The SetPrimary/SetAuto
transactions and the root restore/reset commands that build on this layer are
covered in test_helper.py and test_cli.py.
"""

import os
import tempfile
import unittest
from unittest import mock

os.environ["LC_ALL"] = "en"
os.environ.pop("LANGUAGE", None)

from gpu_switcher.core import preference
from gpu_switcher.core.config import DEFAULT_STATE_DIR

PCI = "0000:01:00.0"


class PreferencePath(unittest.TestCase):
    """The preference lives inside the configured state directory."""

    def test_default_path_is_in_the_default_state_dir(self) -> None:
        self.assertEqual(
            preference.preference_path(),
            os.path.join(DEFAULT_STATE_DIR, preference.PREFERENCE_FILENAME),
        )

    def test_path_is_inside_the_given_state_dir(self) -> None:
        self.assertEqual(
            preference.preference_path("/srv/state"),
            os.path.join("/srv/state", preference.PREFERENCE_FILENAME),
        )


class FormatPreference(unittest.TestCase):
    def test_valid_pci_yields_header_and_pci_line(self) -> None:
        content = preference.format_preference(PCI)
        self.assertTrue(content.startswith(preference.PREFERENCE_HEADER))
        self.assertIn(f'pci = "{PCI}"\n', content)

    def test_invalid_pci_raises(self) -> None:
        for bad in ("", "01:00.0", "0000:1:00.0", "0000:01:00", "0000:01:00.10"):
            with self.assertRaises(preference.PreferenceError):
                preference.format_preference(bad)


class ParsePreference(unittest.TestCase):
    def test_valid_table_returns_pci(self) -> None:
        self.assertEqual(preference.parse_preference({"pci": PCI}), PCI)

    def test_non_table_raises(self) -> None:
        for data in ([PCI], "pci", 42, None):
            with self.assertRaises(preference.PreferenceError):
                preference.parse_preference(data)

    def test_unknown_key_raises(self) -> None:
        with self.assertRaises(preference.PreferenceError) as ctx:
            preference.parse_preference({"pci": PCI, "extra": 1})
        self.assertIn("unknown preference keys", str(ctx.exception))

    def test_missing_pci_raises(self) -> None:
        with self.assertRaises(preference.PreferenceError):
            preference.parse_preference({})

    def test_wrong_type_pci_raises(self) -> None:
        with self.assertRaises(preference.PreferenceError):
            preference.parse_preference({"pci": 42})

    def test_invalid_pci_raises(self) -> None:
        with self.assertRaises(preference.PreferenceError):
            preference.parse_preference({"pci": "nope"})


class ReadPreference(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = preference.preference_path(self._tmp.name)

    def write(self, content: str) -> None:
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def test_absent_file_returns_none(self) -> None:
        self.assertIsNone(preference.read_preference(self.path))

    def test_valid_file_returns_pci(self) -> None:
        self.write(preference.format_preference(PCI))
        self.assertEqual(preference.read_preference(self.path), PCI)

    def test_malformed_toml_raises(self) -> None:
        self.write("this is not toml [[[")
        with self.assertRaises(preference.PreferenceError):
            preference.read_preference(self.path)

    def test_unknown_key_raises(self) -> None:
        self.write(f'pci = "{PCI}"\nextra = 1\n')
        with self.assertRaises(preference.PreferenceError):
            preference.read_preference(self.path)

    def test_invalid_pci_raises(self) -> None:
        self.write('pci = "nope"\n')
        with self.assertRaises(preference.PreferenceError):
            preference.read_preference(self.path)

    def test_unreadable_file_raises(self) -> None:
        self.write(preference.format_preference(PCI))
        with (
            mock.patch("builtins.open", side_effect=PermissionError("denied")),
            self.assertRaises(preference.PreferenceError),
        ):
            preference.read_preference(self.path)


class WritePreference(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = self._tmp.name
        self.path = preference.preference_path(self.directory)

    def test_write_creates_a_file_that_reads_back(self) -> None:
        with mock.patch("os.chown"):
            preference.write_preference(self.path, PCI)
        self.assertEqual(preference.read_preference(self.path), PCI)

    def test_write_creates_the_missing_state_directory(self) -> None:
        nested = os.path.join(self.directory, "nested", preference.PREFERENCE_FILENAME)
        with mock.patch("os.chown"):
            preference.write_preference(nested, PCI)
        self.assertTrue(os.path.isfile(nested))
        self.assertEqual(preference.read_preference(nested), PCI)

    def test_written_file_is_world_readable(self) -> None:
        with mock.patch("os.chown"):
            preference.write_preference(self.path, PCI)
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, preference.PREFERENCE_FILE_MODE)

    def test_invalid_pci_raises_and_writes_nothing(self) -> None:
        with self.assertRaises(preference.PreferenceError):
            preference.write_preference(self.path, "nope")
        self.assertFalse(os.path.exists(self.path))

    def test_failed_rename_cleans_up_the_temp_file(self) -> None:
        with (
            mock.patch("os.chown"),
            mock.patch("os.rename", side_effect=OSError("disk full")),
            self.assertRaises(preference.PreferenceError),
        ):
            preference.write_preference(self.path, PCI)
        leftovers = [
            name
            for name in os.listdir(self.directory)
            if name.startswith(".gpu-switcher-")
        ]
        self.assertEqual(leftovers, [])


class RemovePreference(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = preference.preference_path(self._tmp.name)

    def write(self, content: str) -> None:
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def test_removes_existing_file_and_returns_true(self) -> None:
        self.write(preference.format_preference(PCI))
        self.assertTrue(preference.remove_preference(self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_missing_file_returns_false(self) -> None:
        self.assertFalse(preference.remove_preference(self.path))


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the trusted system configuration (core/config.py).

Covers validation of the administrator-owned settings file (strict TOML,
absolute paths, unknown keys rejected), the strict loader the privileged
helper uses (a broken configuration is fatal), the front-end loader (a broken
configuration falls back to defaults with one warning per path), and the
defaults that keep conventional distributions unchanged.
"""

import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO

from gpu_switcher.core import udev as udev_rules
from gpu_switcher.core.config import (
    CONFIG_PATH,
    DEFAULT_RULE_DIR,
    DEFAULT_SHELL_EXE,
    DEFAULT_STATE_DIR,
    Settings,
    SettingsError,
    default_settings,
    load_settings,
    parse_settings,
    try_load_settings,
)


class ParseSettings(unittest.TestCase):
    def test_empty_table_yields_defaults(self) -> None:
        self.assertEqual(parse_settings({}), default_settings())

    def test_all_keys_accepted(self) -> None:
        settings = parse_settings(
            {
                "state_dir": "/var/lib/gpu-switcher",
                "rule_dir": "/run/udev/rules.d",
                "udevadm": "/nix/store/abc-systemd/bin/udevadm",
                "locale_dir": "/nix/store/abc-locale",
                "shell_exe": ".gnome-shell-wrapped",
            }
        )
        self.assertEqual(
            settings,
            Settings(
                state_dir="/var/lib/gpu-switcher",
                rule_dir="/run/udev/rules.d",
                udevadm="/nix/store/abc-systemd/bin/udevadm",
                locale_dir="/nix/store/abc-locale",
                shell_exe=".gnome-shell-wrapped",
            ),
        )

    def test_omitted_optional_keys_are_none(self) -> None:
        settings = parse_settings({"state_dir": "/state", "rule_dir": "/rules"})
        self.assertEqual(settings.state_dir, "/state")
        self.assertEqual(settings.rule_dir, "/rules")
        self.assertIsNone(settings.udevadm)
        self.assertIsNone(settings.locale_dir)

    def test_top_level_must_be_a_table(self) -> None:
        with self.assertRaises(SettingsError):
            parse_settings(["state_dir"])

    def test_unknown_key_is_rejected(self) -> None:
        with self.assertRaises(SettingsError) as ctx:
            parse_settings({"state_dirz": "/state"})
        self.assertIn("state_dirz", str(ctx.exception))

    def test_each_key_requires_a_nonempty_absolute_path(self) -> None:
        for key in ("state_dir", "rule_dir", "udevadm", "locale_dir"):
            for bad in (42, "", "relative/path"):
                with self.subTest(key=key, value=bad), self.assertRaises(SettingsError):
                    parse_settings({key: bad})

    def test_shell_exe_defaults_to_the_conventional_name(self) -> None:
        settings = parse_settings({"state_dir": "/state", "rule_dir": "/rules"})
        self.assertEqual(settings.shell_exe, DEFAULT_SHELL_EXE)

    def test_shell_exe_accepts_a_wrapped_basename(self) -> None:
        # A wrapped basename is a plain non-empty string; it is not required to
        # be absolute and may carry a leading dot and a slash.
        settings = parse_settings({"shell_exe": ".gnome-shell-wrapped"})
        self.assertEqual(settings.shell_exe, ".gnome-shell-wrapped")

    def test_shell_exe_requires_a_nonempty_string(self) -> None:
        for bad in (42, ""):
            with self.subTest(value=bad), self.assertRaises(SettingsError):
                parse_settings({"shell_exe": bad})


class LoadSettings(unittest.TestCase):
    def test_missing_file_means_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_settings(f"{tmp}/absent.toml"), default_settings())

    def test_valid_file_is_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/gpu-switcher.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write('rule_dir = "/run/udev/rules.d"\nudevadm = "/x/udevadm"\n')
            settings = load_settings(path)
        self.assertEqual(settings.state_dir, DEFAULT_STATE_DIR)
        self.assertEqual(settings.rule_dir, "/run/udev/rules.d")
        self.assertEqual(settings.udevadm, "/x/udevadm")
        self.assertIsNone(settings.locale_dir)

    def test_invalid_toml_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/bad.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write("rule_dir = oops\n")
            with self.assertRaises(SettingsError):
                load_settings(path)

    def test_relative_path_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/bad.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write('rule_dir = "relative/dir"\n')
            with self.assertRaises(SettingsError):
                load_settings(path)

    def test_unknown_key_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/bad.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write('state_dirz = "/state"\n')
            with self.assertRaises(SettingsError):
                load_settings(path)


class TryLoadSettings(unittest.TestCase):
    def test_missing_file_means_defaults_without_warning(self) -> None:
        buf = StringIO()
        with redirect_stderr(buf):
            settings = try_load_settings("/nonexistent/gpu-switcher.toml")
        self.assertEqual(settings, default_settings())
        self.assertEqual(buf.getvalue(), "")

    def test_broken_file_falls_back_to_defaults_and_warns_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/bad.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write("rule_dir = oops\n")
            buf = StringIO()
            with redirect_stderr(buf):
                first = try_load_settings(path)
                second = try_load_settings(path)
        self.assertEqual(first, default_settings())
        self.assertEqual(second, default_settings())
        warnings = [
            line for line in buf.getvalue().splitlines() if line.startswith("warning:")
        ]
        self.assertEqual(len(warnings), 1)

    def test_valid_file_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/gpu-switcher.toml"
            with open(path, "w", encoding="utf-8") as f:
                f.write('state_dir = "/custom/state"\n')
            self.assertEqual(try_load_settings(path).state_dir, "/custom/state")


class DefaultsKeepConventionalLayout(unittest.TestCase):
    """No configuration file: every path stays where it always was, so a
    conventional distribution behaves exactly as before."""

    def test_config_file_path(self) -> None:
        self.assertEqual(CONFIG_PATH, "/etc/gpu-switcher/gpu-switcher.toml")

    def test_default_dirs(self) -> None:
        self.assertEqual(DEFAULT_STATE_DIR, "/var/lib/gpu-switcher")
        self.assertEqual(DEFAULT_RULE_DIR, "/etc/udev/rules.d")

    def test_default_settings(self) -> None:
        self.assertEqual(
            default_settings(),
            Settings(state_dir=DEFAULT_STATE_DIR, rule_dir=DEFAULT_RULE_DIR),
        )

    def test_managed_rule_default_path(self) -> None:
        self.assertEqual(
            udev_rules.MANAGED_RULE,
            "/etc/udev/rules.d/61-mutter-primary-gpu.rules",
        )
        self.assertEqual(udev_rules.managed_rule_path(), udev_rules.MANAGED_RULE)
        self.assertEqual(
            udev_rules.managed_rule_path("/run/udev/rules.d"),
            "/run/udev/rules.d/61-mutter-primary-gpu.rules",
        )

    def test_rule_dirs_unchanged(self) -> None:
        self.assertEqual(
            udev_rules.RULE_DIRS,
            (
                "/etc/udev/rules.d",
                "/run/udev/rules.d",
                "/usr/local/lib/udev/rules.d",
                "/usr/lib/udev/rules.d",
                "/lib/udev/rules.d",
            ),
        )


if __name__ == "__main__":
    unittest.main()

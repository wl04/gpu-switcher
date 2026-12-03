"""Trusted system configuration for gpu-switcher.

The configuration file is read-only to unprivileged callers and is the only
source for runtime paths.  It is parsed with :mod:`tomllib`, so no third-party
dependency is introduced.  The helper treats a broken configuration as fatal;
the front-ends fall back to defaults and warn once per path.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass

CONFIG_PATH = "/etc/gpu-switcher/gpu-switcher.toml"
DEFAULT_STATE_DIR = "/var/lib/gpu-switcher"
DEFAULT_RULE_DIR = "/etc/udev/rules.d"
DEFAULT_SHELL_EXE = "gnome-shell"


class SettingsError(Exception):
    """Raised when the configuration cannot be parsed or is invalid."""


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings."""

    state_dir: str
    rule_dir: str
    udevadm: str | None = None
    locale_dir: str | None = None
    shell_exe: str = DEFAULT_SHELL_EXE


def default_settings() -> Settings:
    """The settings used when the configuration file is absent."""
    return Settings(
        state_dir=DEFAULT_STATE_DIR,
        rule_dir=DEFAULT_RULE_DIR,
        shell_exe=DEFAULT_SHELL_EXE,
    )


def _absolute_path(value: object, key: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{key}: value must be a string")
    if not value:
        raise SettingsError(f"{key}: value must be non-empty")
    if not os.path.isabs(value):
        raise SettingsError(f"{key}: value must be an absolute path")
    return value


def _nonempty_string(value: object, key: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{key}: value must be a string")
    if not value:
        raise SettingsError(f"{key}: value must be non-empty")
    return value


def parse_settings(data: object) -> Settings:
    """Parse and validate a configuration table.

    The top level must be a flat table.  Unknown keys are an error so that a
    typo cannot silently disable a setting.
    """
    if not isinstance(data, dict):
        raise SettingsError("configuration must be a table")
    known = {"state_dir", "rule_dir", "udevadm", "locale_dir", "shell_exe"}
    unknown = set(data) - known
    if unknown:
        raise SettingsError("unknown configuration keys: " + ", ".join(sorted(unknown)))

    state = data.get("state_dir")
    state_dir = (
        DEFAULT_STATE_DIR if state is None else _absolute_path(state, "state_dir")
    )

    rule = data.get("rule_dir")
    rule_dir = DEFAULT_RULE_DIR if rule is None else _absolute_path(rule, "rule_dir")

    udevadm = data.get("udevadm")
    udevadm_value = None if udevadm is None else _absolute_path(udevadm, "udevadm")

    locale = data.get("locale_dir")
    locale_value = None if locale is None else _absolute_path(locale, "locale_dir")

    shell_exe = data.get("shell_exe")
    shell_exe_value = (
        DEFAULT_SHELL_EXE
        if shell_exe is None
        else _nonempty_string(shell_exe, "shell_exe")
    )

    return Settings(
        state_dir=state_dir,
        rule_dir=rule_dir,
        udevadm=udevadm_value,
        locale_dir=locale_value,
        shell_exe=shell_exe_value,
    )


def load_settings(path: str = CONFIG_PATH) -> Settings:
    """Load strict settings.

    A missing file means defaults.  An unreadable file, invalid TOML, or an
    invalid value raises :class:`SettingsError`.
    """
    if not os.path.exists(path):
        return default_settings()
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError(f"{path}: {exc}") from exc
    try:
        return parse_settings(data)
    except SettingsError as exc:
        raise SettingsError(f"{path}: {exc}") from exc


_warned_paths: set[str] = set()


def try_load_settings(path: str = CONFIG_PATH) -> Settings:
    """Load settings for front-ends, warning once per broken path."""
    try:
        return load_settings(path)
    except SettingsError as exc:
        if path not in _warned_paths:
            _warned_paths.add(path)
            print(f"warning: {exc}; using defaults", file=sys.stderr)
        return default_settings()

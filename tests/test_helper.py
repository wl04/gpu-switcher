"""Unit tests for the root D-Bus helper (gpu_switcher/helper/).

Covers PCI validation and /sys resolution, the managed rule text, polkit
authorization, the SetPrimary/SetAuto transactions (failure paths, the
idempotent no-write path, backup retention), the Busy lock, the translator
fallback, and the contract between bus.py, the helper and INTROSPECTION_XML.

Patches target the module that looks the name up at call time: service,
auth, hud (udevadm steps) and rule_store.

Two fakes make the async chain run inline and deterministically: a connection
that delivers the CheckAuthorization reply synchronously and a Gio.Subprocess
whose communicate_async callback fires immediately.
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

from gpu_switcher import bus, i18n
from gpu_switcher.core import gpu, preference
from gpu_switcher.core import udev as udev_rules
from gpu_switcher.core.config import SettingsError
from gpu_switcher.helper import auth, rule_store, service
from gpu_switcher.helper import udev as hud
from gpu_switcher.helper.auth import AuthStatus
from gpu_switcher.helper.errors import HelperFailure

_IO_QUARK = Gio.io_error_quark()


def _polkit_conn(reply: Any = None, call_error: Any = None) -> Any:
    """A fake connection delivering the CheckAuthorization reply inline."""
    conn = mock.Mock()

    def call_finish(_task: Any) -> Any:
        if call_error is not None:
            raise call_error
        return reply

    conn.call_finish.side_effect = call_finish

    def call(*args: Any) -> None:
        # (dest, path, iface, method, params, type, flags, timeout,
        #  cancellable, callback[, user_data])
        # Model real pygobject: it hands the callback an extra user_data
        # argument iff one was passed, so a 2-parameter callback only works
        # when user_data is omitted.
        callback = args[9]
        if len(args) >= 11:
            callback(conn, None, args[10])
        else:
            callback(conn, None)

    conn.call.side_effect = call
    return conn


def _run_authorize(
    conn: Any, sender: str = ":1.29", locale: str = "en", cancellable: Any = None
) -> Any:
    result: list[Any] = []

    def capture(*args: Any) -> None:
        result.append(args)

    auth.authorize(conn, sender, locale, capture, cancellable)
    assert result, "authorize did not call on_done"
    return result[0]


def _fake_udev(results: dict[Any, Any], started: list[list[Any]]) -> Any:
    """Patch Gio.Subprocess.new: `results` maps argv-tuple to rc/out/err or
    a GLib.Error that communicate_finish raises (step timeout/cancel)."""

    def factory(argv: Any, _flags: Any) -> Any:
        key = tuple(argv)
        spec = None
        for k, v in results.items():  # "*" matches any element (e.g. temp path)
            if len(k) == len(key) and all(
                a == b or a == "*" for a, b in zip(k, key, strict=True)
            ):
                spec = v
                break
        if spec is None:
            raise AssertionError(f"unexpected udev command: {key}")
        proc = mock.Mock()

        def communicate_async(
            _stdin: Any, _cancellable: Any, callback: Any, ud: Any
        ) -> None:
            callback(proc, None, ud)

        proc.communicate_async.side_effect = communicate_async
        if spec.get("error") is not None:
            proc.communicate_finish.side_effect = spec["error"]
        else:
            # The real communicate_finish returns GLib.Bytes (or None for an
            # empty stream), not Python bytes. Model that faithfully so a
            # decode() call on the stream surfaces in the test.
            def _gb(v: str) -> Any:
                return GLib.Bytes.new(v.encode("utf-8")) if v else None

            proc.communicate_finish.return_value = (
                True,
                _gb(spec.get("out", "")),
                _gb(spec.get("err", "")),
            )
        proc.get_exit_status.return_value = spec.get("rc", 0)
        started.append(list(argv))
        return proc

    return mock.patch.object(Gio.Subprocess, "new", factory)


def _fake_authorize(status: AuthStatus, detail: str) -> Any:
    def fake(
        _connection: Any,
        _sender: Any,
        _locale: Any,
        on_done: Any,
        _cancellable: Any = None,
    ) -> None:
        on_done(status, detail)

    return fake


def _invocation(sender: str = ":1.42") -> Any:
    # Model the real GDBusMethodInvocation API, which has NO get_cancellable()
    # in this pygobject build. The handler must not rely on it. return_value /
    # return_dbus_error / get_message are the members the handler actually uses.
    # get_message().get_sender() must be a string: auth.authorize puts it into
    # a GVariant('s'), which rejects any other type.
    message = mock.Mock()
    message.get_sender.return_value = sender
    return mock.Mock(
        spec_set=["return_value", "return_dbus_error", "get_message"],
        get_message=mock.Mock(return_value=message),
    )


hud.configure("udevadm")

RELOAD_ARGV = (hud.UDEVADM, "control", "--reload-rules")
TRIGGER_ARGV = (hud.UDEVADM, "trigger", "--subsystem-match=drm", "--settle")
TAGGED_INFO = "CURRENT_TAGS=:seat:mutter-device-preferred-primary:\nTAGS=:seat:\n"


def _info_argv(card: str) -> tuple[Any, ...]:
    return (hud.UDEVADM, "info", "--query=property", f"--path=/sys/class/drm/{card}")


def _ok_results(card: str | None = None) -> dict[Any, dict[str, Any]]:
    results: dict[Any, dict[str, Any]] = {
        RELOAD_ARGV: {"rc": 0},
        TRIGGER_ARGV: {"rc": 0},
    }
    if card is not None:
        results[_info_argv(card)] = {"rc": 0, "out": TAGGED_INFO}
    return results


class IsValidPciFormat(unittest.TestCase):
    def test_is_valid_pci_format_accepts_full_pci_address(self) -> None:
        self.assertTrue(gpu.is_valid_pci_format("0000:12:00.0"))

    def test_is_valid_pci_format_rejects_domain_omitted_address(self) -> None:
        self.assertFalse(gpu.is_valid_pci_format("12:00.0"))

    def test_is_valid_pci_format_rejects_non_hex_address(self) -> None:
        self.assertFalse(gpu.is_valid_pci_format("0000:GG:00.0"))


class RuleText(unittest.TestCase):
    def test_rule_text_produces_reference_rule_line_for_valid_pci(self) -> None:
        self.assertEqual(
            gpu.rule_text("0000:12:00.0", "0x1002", "0x7550"),
            "# Managed by gpu-switcher; selected PCI 0000:12:00.0\n"
            "# Mutter uses TAG; ENV is kept for compatibility "
            "with rules that still use it.\n"
            'SUBSYSTEM=="drm", ENV{DEVTYPE}=="drm_minor", '
            'KERNEL=="card[0-9]*", KERNEL!="card*-*", '
            'SUBSYSTEMS=="pci", KERNELS=="0000:12:00.0", '
            'ATTRS{vendor}=="0x1002", ATTRS{device}=="0x7550", '
            'ENV{MUTTER_DEVICE_PREFERRED_PRIMARY}="1", '
            'TAG+="mutter-device-preferred-primary"\n',
        )


class ResolveGpu(unittest.TestCase):
    def test_resolve_gpu_returns_none_for_malformed_pci(self) -> None:
        self.assertIsNone(gpu.resolve_gpu("12:00.0"))

    def test_resolve_gpu_returns_none_when_pci_not_a_display_gpu(self) -> None:
        with mock.patch.object(gpu, "is_display_gpu", return_value=None):
            self.assertIsNone(gpu.resolve_gpu("0000:12:00.0"))

    def test_resolve_gpu_reads_vendor_and_device_from_sys(self) -> None:
        with (
            mock.patch.object(gpu, "is_display_gpu", return_value="card1"),
            mock.patch.object(
                gpu,
                "read_text",
                side_effect=lambda p: {
                    "vendor": "0x1002",
                    "device": "0x7550",
                }.get(os.path.basename(p)),
            ),
        ):
            self.assertEqual(
                gpu.resolve_gpu("0000:12:00.0"), ("card1", "0x1002", "0x7550")
            )

    def test_resolve_gpu_returns_none_when_vendor_or_device_unreadable(self) -> None:
        for vendor, device in (("", "0x7550"), ("0x1002", ""), ("garbage", "0x7550")):
            with (
                mock.patch.object(gpu, "is_display_gpu", return_value="card1"),
                mock.patch.object(
                    gpu,
                    "read_text",
                    side_effect=lambda p, v=vendor, d=device: (
                        v if p.endswith("vendor") else d
                    ),
                ),
            ):
                self.assertIsNone(gpu.resolve_gpu("0000:12:00.0"))

    def test_resolve_gpu_returns_none_when_two_cards_bound_to_same_pci(self) -> None:
        # Ambiguous binding: is_display_gpu already refuses it.
        with mock.patch.object(gpu, "is_display_gpu", return_value=None):
            self.assertIsNone(gpu.resolve_gpu("0000:12:00.0"))


class Translator(unittest.TestCase):
    def test_translator_returns_identity_when_catalog_is_missing(self) -> None:
        self.assertEqual(service.translator("en")("Some text"), "Some text")


class ShippedLocales(unittest.TestCase):
    """SUPPORTED_LOCALES is derived from the locale tree, never hand-kept:"""

    def test_shipped_locales_lists_catalog_dirs_and_always_includes_english(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ru", "LC_MESSAGES"))
            os.makedirs(os.path.join(tmp, "en", "LC_MESSAGES"))
            # A stray non-directory entry must not count as a locale.
            open(os.path.join(tmp, "README"), "w").close()
            self.assertEqual(service._shipped_locales((tmp,)), ("en", "ru"))

    def test_shipped_locales_collects_languages_from_every_directory(self) -> None:
        # A source checkout keeps its catalogs under data/locale instead of
        # /usr/share/gpu-switcher, so the accepted languages come from both.
        with tempfile.TemporaryDirectory() as tmp:
            installed = os.path.join(tmp, "installed")
            checkout = os.path.join(tmp, "checkout")
            os.makedirs(os.path.join(installed, "ru", "LC_MESSAGES"))
            os.makedirs(os.path.join(checkout, "de", "LC_MESSAGES"))
            self.assertEqual(
                service._shipped_locales((installed, checkout)), ("en", "de", "ru")
            )

    def test_shipped_locales_falls_back_to_english_when_dir_missing(self) -> None:
        self.assertEqual(service._shipped_locales(("/nonexistent/locale",)), ("en",))


class HelperLocaleFallback(unittest.TestCase):
    """Only the app knew that a source checkout keeps its catalogs in the tree.
    Run from a checkout — `make dev`, the tests, CI — the installed directory
    was absent, so the helper answered English while the dialog answered
    Russian."""

    MSGID = "Authorization was denied. Nothing changed."
    SRC = os.path.abspath(
        os.path.join(os.path.dirname(i18n.__file__), "..", "..", "data", "locale")
    )

    def test_supported_locales_include_the_checkout_catalogs(self) -> None:
        # The catalog directory shipped next to the sources must be accepted,
        # not only the one an installed system has.
        self.assertTrue(os.path.isdir(self.SRC), "data/locale is missing")
        self.assertIn("ru", service.SUPPORTED_LOCALES)

    def test_translator_reads_checkout_catalogs_when_installed_ones_are_absent(
        self,
    ) -> None:
        with mock.patch.object(
            service, "LOCALE_DIRS", ["/nonexistent/gpu-switcher/locale", self.SRC]
        ):
            self.assertNotEqual(service.translator("ru")(self.MSGID), self.MSGID)

    def test_translator_answers_english_when_no_catalog_exists_anywhere(self) -> None:
        with mock.patch.object(
            service, "LOCALE_DIRS", ["/nonexistent/a", "/nonexistent/b"]
        ):
            self.assertEqual(service.translator("ru")(self.MSGID), self.MSGID)


class NormalizeLocale(unittest.TestCase):
    # SUPPORTED_LOCALES is derived from the installed locale tree at import
    # time; pin it so the assertions hold regardless of what is installed.
    def setUp(self) -> None:
        self._patcher = mock.patch.object(service, "SUPPORTED_LOCALES", ("en", "ru"))
        self._patcher.start()

    def tearDown(self) -> None:
        self._patcher.stop()

    def test_normalize_locale_maps_known_language(self) -> None:
        self.assertEqual(service.normalize_locale("ru_RU.UTF-8"), "ru")

    def test_normalize_locale_falls_back_to_english_for_unknown_language(self) -> None:
        self.assertEqual(service.normalize_locale("de_DE.UTF-8"), "en")

    def test_normalize_locale_rejects_path_shaped_values(self) -> None:
        self.assertEqual(service.normalize_locale("../evil"), "en")
        self.assertEqual(service.normalize_locale("/etc/passwd"), "en")
        self.assertEqual(service.normalize_locale(".."), "en")

    def test_normalize_locale_rejects_overlong_values(self) -> None:
        self.assertEqual(service.normalize_locale("a" * 40), "en")


class TranslatorLocale(unittest.TestCase):
    def test_translator_uses_normalized_locale_for_catalog_lookup(self) -> None:
        with (
            mock.patch.object(service, "normalize_locale", return_value="en"),
            mock.patch("gettext.translation") as translation,
        ):
            translation.return_value.gettext = lambda s: s
            service.translator("ru_RU.UTF-8")
            langs = translation.call_args.kwargs["languages"]
            self.assertEqual(langs, ["en"])


class Authorize(unittest.TestCase):
    """polkit authorization: subject bound to the caller's bus name, a
    unique cancellation id, the result statuses, and timeout cancellation."""

    def test_authorize_builds_system_bus_name_subject_from_message_sender(self) -> None:
        conn = _polkit_conn(reply=((True, False, {}),))
        _run_authorize(conn, sender=":1.29")
        args = conn.call.call_args[0]
        self.assertEqual(args[0], "org.freedesktop.PolicyKit1")
        self.assertEqual(args[2], auth.POLKIT_IFACE)
        self.assertEqual(args[3], "CheckAuthorization")
        subject, action, _details, flags, _cancellation_id = args[4]
        self.assertEqual(subject[0], "system-bus-name")
        self.assertEqual(subject[1]["name"], ":1.29")
        self.assertEqual(action, auth.POLKIT_ACTION)
        self.assertEqual(flags, auth.POLKIT_INTERACTIVE)

    def test_authorize_passes_unique_cancellation_id_per_invocation(self) -> None:
        ids = []
        for _ in range(2):
            conn = _polkit_conn(reply=((True, False, {}),))
            _run_authorize(conn)
            ids.append(conn.call.call_args[0][4][4])
        self.assertEqual(len(set(ids)), 2)

    def test_authorize_reports_authorized(self) -> None:
        conn = _polkit_conn(reply=((True, False, {}),))
        self.assertEqual(_run_authorize(conn), (AuthStatus.AUTHORIZED, ""))

    def test_authorize_reports_denied(self) -> None:
        conn = _polkit_conn(reply=((False, False, {}),))
        self.assertEqual(_run_authorize(conn), (AuthStatus.DENIED, ""))

    def test_authorize_reports_cancelled_when_dialog_dismissed(self) -> None:
        conn = _polkit_conn(reply=((False, False, {"polkit.dismissed": True}),))
        self.assertEqual(_run_authorize(conn), (AuthStatus.CANCELLED, ""))

    def test_authorize_reports_error_on_check_authorization_failure(self) -> None:
        conn = _polkit_conn(
            call_error=GLib.Error.new_literal(_IO_QUARK, "polkitd is not running", 8)
        )
        self.assertEqual(
            _run_authorize(conn), (AuthStatus.ERROR, "polkitd is not running")
        )

    def test_authorize_returns_timeout_cancels_check_when_polkit_times_out(
        self,
    ) -> None:
        conn = _polkit_conn(
            call_error=GLib.Error.new_literal(
                _IO_QUARK, "timed out", int(Gio.IOErrorEnum.TIMED_OUT)
            )
        )
        cancellable = Gio.Cancellable.new()
        status, detail = _run_authorize(conn, cancellable=cancellable)
        self.assertEqual((status, detail), (AuthStatus.TIMEOUT, ""))
        self.assertTrue(cancellable.is_cancelled())
        methods = [c[0][3] for c in conn.call.call_args_list]
        self.assertEqual(methods, ["CheckAuthorization", "CancelCheckAuthorization"])
        self.assertFalse(conn.call_sync.called)

    def test_authorize_does_not_treat_io_error_code_5_as_timeout(self) -> None:
        conn = _polkit_conn(call_error=GLib.Error.new_literal(_IO_QUARK, "io", 5))
        status, detail = _run_authorize(conn)
        self.assertEqual(status, AuthStatus.ERROR)
        self.assertEqual(detail, "io")
        self.assertFalse(conn.call_sync.called)


class SetPrimaryAuthorization(unittest.TestCase):
    def setUp(self) -> None:
        service._operation_in_progress = False

    def tearDown(self) -> None:
        service._operation_in_progress = False

    def test_set_primary_returns_distinct_messages_for_denial_vs_service_error(
        self,
    ) -> None:
        def run(status: AuthStatus, detail: str) -> Any:
            invocation = _invocation()
            with (
                mock.patch.object(auth, "authorize", _fake_authorize(status, detail)),
                mock.patch.object(
                    service, "scan_rules", return_value=udev_rules.RuleScan()
                ),
                mock.patch.object(
                    service, "resolve_gpu", return_value=("card1", "0x1002", "0x7550")
                ),
            ):
                service.handle_set_primary(
                    mock.Mock(), "sender", ("0000:12:00.0", "en"), invocation
                )
            return invocation.return_value.call_args[0][0].unpack()

        denied = run(AuthStatus.DENIED, "")
        error = run(AuthStatus.ERROR, "polkitd is not running")

        self.assertEqual(
            denied, (False, "Authorization was denied. Nothing changed.", "", False)
        )
        self.assertEqual(
            error,
            (
                False,
                "Could not check authorization (polkitd is not running). "
                "Nothing changed.",
                "",
                False,
            ),
        )

    def test_set_primary_reports_conflict_when_other_rule_sets_tag(self) -> None:
        invocation = _invocation()
        with (
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(
                service,
                "scan_rules",
                return_value=udev_rules.RuleScan(
                    conflicts=["/etc/udev/rules.d/10-x.rules"]
                ),
            ),
        ):
            service.handle_method_call(
                mock.Mock(),
                "sender",
                service.OBJECT_PATH,
                service.INTERFACE,
                "SetPrimary",
                ("0000:12:00.0", "en"),
                invocation,
            )
        self.assertEqual(
            invocation.return_value.call_args[0][0].unpack(),
            (
                False,
                "Another udev rule sets the preferred GPU: "
                "/etc/udev/rules.d/10-x.rules. Resolve it manually first.",
                "",
                False,
            ),
        )

    def test_set_primary_names_unreadable_rule_without_calling_it_a_conflict(
        self,
    ) -> None:
        # A rule nobody can read may or may not set the tag. Accusing it sends
        # the user to resolve a file that has nothing to do with the switch.
        invocation = _invocation()
        with (
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(
                service,
                "scan_rules",
                return_value=udev_rules.RuleScan(
                    unreadable=["/run/udev/rules.d/90-netplan.rules"]
                ),
            ),
        ):
            service.handle_method_call(
                mock.Mock(),
                "sender",
                service.OBJECT_PATH,
                service.INTERFACE,
                "SetPrimary",
                ("0000:12:00.0", "en"),
                invocation,
            )
        self.assertEqual(
            invocation.return_value.call_args[0][0].unpack(),
            (
                False,
                "Could not read the udev rule /run/udev/rules.d/90-netplan.rules. "
                "It might set the preferred GPU; make it readable or remove it.",
                "",
                False,
            ),
        )

    def test_set_primary_reports_a_conflict_before_an_unreadable_rule(self) -> None:
        # One finding is definite and the other is not: the definite one is what
        # the user has to fix first.
        invocation = _invocation()
        with (
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(
                service,
                "scan_rules",
                return_value=udev_rules.RuleScan(
                    conflicts=["/etc/udev/rules.d/10-x.rules"],
                    unreadable=["/run/udev/rules.d/90-netplan.rules"],
                ),
            ),
        ):
            service.handle_method_call(
                mock.Mock(),
                "sender",
                service.OBJECT_PATH,
                service.INTERFACE,
                "SetPrimary",
                ("0000:12:00.0", "en"),
                invocation,
            )
        self.assertIn(
            "Another udev rule sets the preferred GPU",
            invocation.return_value.call_args[0][0].unpack()[1],
        )

    def test_set_primary_reports_invalid_pci(self) -> None:
        invocation = _invocation()
        with (
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(
                service, "scan_rules", return_value=udev_rules.RuleScan()
            ),
            mock.patch.object(service, "resolve_gpu", return_value=None),
        ):
            service.handle_method_call(
                mock.Mock(),
                "sender",
                service.OBJECT_PATH,
                service.INTERFACE,
                "SetPrimary",
                ("0000:12:00.0", "en"),
                invocation,
            )
        self.assertEqual(
            invocation.return_value.call_args[0][0].unpack(),
            (
                False,
                "Target PCI 0000:12:00.0 is not a valid display controller.",
                "",
                False,
            ),
        )


class OperationInProgress(unittest.TestCase):
    """The in-progress lock: a second mutating call while an operation is
    in flight gets the Busy D-Bus error."""

    def setUp(self) -> None:
        service._operation_in_progress = False

    def tearDown(self) -> None:
        service._operation_in_progress = False

    def test_set_primary_rejects_concurrent_second_call_as_busy(self) -> None:
        def never_authorize(
            _connection: Any,
            _sender: Any,
            _locale: Any,
            _on_done: Any,
            _cancellable: Any = None,
        ) -> None:
            pass  # the operation stays in flight

        with (
            mock.patch.object(auth, "authorize", never_authorize),
            mock.patch.object(
                service, "scan_rules", return_value=udev_rules.RuleScan()
            ),
            mock.patch.object(
                service, "resolve_gpu", return_value=("card1", "0x1002", "0x7550")
            ),
        ):
            inv1 = _invocation()
            service.handle_set_primary(
                mock.Mock(), "sender", ("0000:12:00.0", "en"), inv1
            )
            inv2 = _invocation()
            service.handle_set_primary(
                mock.Mock(), "sender", ("0000:12:00.0", "en"), inv2
            )
            inv2.return_dbus_error.assert_called_once()
            name, message = inv2.return_dbus_error.call_args[0]
            self.assertEqual(name, udev_rules.DBUS_ERROR_BUSY)
            self.assertTrue(message)
            inv1.return_value.assert_not_called()
            inv2.return_value.assert_not_called()

    def test_set_auto_rejects_concurrent_second_call_as_busy(self) -> None:
        def never_authorize(
            _connection: Any,
            _sender: Any,
            _locale: Any,
            _on_done: Any,
            _cancellable: Any = None,
        ) -> None:
            pass

        with mock.patch.object(auth, "authorize", never_authorize):
            inv1 = _invocation()
            service.handle_set_auto(mock.Mock(), "sender", ("en",), inv1)
            inv2 = _invocation()
            service.handle_set_auto(mock.Mock(), "sender", ("en",), inv2)
            inv2.return_dbus_error.assert_called_once()
            self.assertEqual(
                inv2.return_dbus_error.call_args[0][0], udev_rules.DBUS_ERROR_BUSY
            )


class OperationLock(unittest.TestCase):
    """Claim and release of the single-operation lock, including the
    active-invocation bookkeeping every failure path depends on."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def test_claim_operation_grants_the_lock_when_idle(self) -> None:
        invocation = _invocation()

        self.assertTrue(service._claim_operation(invocation))

        self.assertTrue(service._operation_in_progress)
        self.assertIs(service._active_invocation, invocation)

    def test_claim_operation_refuses_a_second_call_while_in_progress(self) -> None:
        holder = _invocation()
        service._claim_operation(holder)

        self.assertFalse(service._claim_operation(_invocation()))

        self.assertIs(service._active_invocation, holder)

    def test_release_operation_frees_the_lock_for_the_next_call(self) -> None:
        service._claim_operation(_invocation())

        service._release_operation()

        self.assertFalse(service._operation_in_progress)
        self.assertIsNone(service._active_invocation)
        self.assertTrue(service._claim_operation(_invocation()))


class FailOperation(unittest.TestCase):
    """A failure releases the lock only for the call that holds it, so a
    late reply from a finished call cannot unlock an operation in flight."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None

    def test_fail_operation_answers_internal_error_and_logs_detail(self) -> None:
        invocation = _invocation()
        service._claim_operation(invocation)
        log = io.StringIO()

        with contextlib.redirect_stderr(log):
            service._fail_operation(invocation, "disk full")

        invocation.return_dbus_error.assert_called_once_with(
            udev_rules.DBUS_ERROR_INTERNAL, "Internal error; see the journal."
        )
        self.assertIn("disk full", log.getvalue())
        self.assertFalse(service._operation_in_progress)

    def test_fail_operation_keeps_the_lock_of_another_in_flight_call(self) -> None:
        holder = _invocation()
        service._claim_operation(holder)
        other = _invocation()

        with contextlib.redirect_stderr(io.StringIO()):
            service._fail_operation(other, "a finished call failed late")

        other.return_dbus_error.assert_called_once()
        self.assertTrue(service._operation_in_progress)
        self.assertIs(service._active_invocation, holder)


class AbortActiveOperation(unittest.TestCase):
    """A failure reported by an asynchronous step of the in-flight
    operation: it answers the call that owns the lock and re-arms the idle
    timer."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def test_abort_active_operation_answers_the_active_invocation(self) -> None:
        invocation = _invocation()
        service._claim_operation(invocation)
        log = io.StringIO()

        with (
            contextlib.redirect_stderr(log),
            mock.patch.object(GLib, "timeout_add", return_value=1) as armed,
            mock.patch.object(GLib, "source_remove"),
        ):
            service._abort_active_operation("udev step failed")

        invocation.return_dbus_error.assert_called_once_with(
            udev_rules.DBUS_ERROR_INTERNAL, "Internal error; see the journal."
        )
        self.assertIn("udev step failed", log.getvalue())
        self.assertFalse(service._operation_in_progress)
        armed.assert_called_once()

    def test_abort_active_operation_releases_lock_when_no_call_is_active(self) -> None:
        service._operation_in_progress = True
        log = io.StringIO()

        with (
            contextlib.redirect_stderr(log),
            mock.patch.object(GLib, "timeout_add", return_value=1),
            mock.patch.object(GLib, "source_remove"),
        ):
            service._abort_active_operation("failure with no owning call")

        self.assertFalse(service._operation_in_progress)
        self.assertIn("failure with no owning call", log.getvalue())

    def test_udev_step_failures_are_routed_to_the_active_operation_abort(self) -> None:
        # helper/udev.py reports a callback error through this hook, so a
        # step failure can never leave the lock held.
        self.assertIs(hud.callback_error_handler, service._abort_active_operation)


class GuardedCallback(unittest.TestCase):
    """_guarded keeps the main loop responsive: an unexpected exception in a
    callback answers the call and frees the lock instead of wedging it."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def test_guarded_callback_runs_the_callback_unchanged(self) -> None:
        seen: list[str] = []

        service._guarded(_invocation(), lambda: seen.append("ran"), mock.Mock())()

        self.assertEqual(seen, ["ran"])

    def test_guarded_callback_answers_expected_failure_with_the_failure_reply(
        self,
    ) -> None:
        # service.py documents HelperFailure as an expected failure answered
        # with the method's failure tuple; an internal error would hide which
        # rule the user has to fix.
        invocation = _invocation()
        service._claim_operation(invocation)
        replied: list[Any] = []

        def fail_expected(message: str) -> None:
            service._release_operation()
            replied.append((False, message, False))

        def refusing() -> None:
            raise HelperFailure("The managed rule is a symlink; refusing to remove it.")

        service._guarded(invocation, refusing, fail_expected)()

        self.assertEqual(
            replied,
            [(False, "The managed rule is a symlink; refusing to remove it.", False)],
        )
        invocation.return_dbus_error.assert_not_called()
        self.assertFalse(service._operation_in_progress)

    def test_guarded_callback_answers_call_when_callback_raises(self) -> None:
        invocation = _invocation()
        service._claim_operation(invocation)
        log = io.StringIO()
        fail_expected = mock.Mock()

        def explode() -> None:
            raise RuntimeError("callback exploded")

        with (
            contextlib.redirect_stderr(log),
            mock.patch.object(GLib, "timeout_add", return_value=1),
            mock.patch.object(GLib, "source_remove"),
        ):
            service._guarded(invocation, explode, fail_expected)()

        invocation.return_dbus_error.assert_called_once_with(
            udev_rules.DBUS_ERROR_INTERNAL, "Internal error; see the journal."
        )
        fail_expected.assert_not_called()
        self.assertIn("callback exploded", log.getvalue())
        self.assertFalse(service._operation_in_progress)


class IdleTimerSource(unittest.TestCase):
    """The idle timer makes a package upgrade take effect: it waits out an
    in-flight operation and never stacks duplicate sources."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        if service._IDLE_SOURCE is not None:
            GLib.source_remove(service._IDLE_SOURCE)
        service._IDLE_SOURCE = None

    def test_idle_timeout_keeps_timer_while_operation_in_progress(self) -> None:
        service._operation_in_progress = True
        loop = mock.Mock()

        with (
            contextlib.redirect_stderr(io.StringIO()),
            mock.patch.object(service, "_LOOP", loop),
        ):
            keep = service._on_idle_timeout()

        self.assertTrue(keep)
        loop.quit.assert_not_called()

    def test_idle_timeout_quits_loop_and_stops_when_idle(self) -> None:
        loop = mock.Mock()

        with (
            contextlib.redirect_stderr(io.StringIO()),
            mock.patch.object(service, "_LOOP", loop),
        ):
            keep = service._on_idle_timeout()

        self.assertFalse(keep)
        loop.quit.assert_called_once()

    def test_reset_idle_timer_removes_previous_source_before_arming(self) -> None:
        armed: list[int] = []

        def arm(interval: int, _callback: Any) -> int:
            armed.append(interval)
            return 4242

        with (
            mock.patch.object(service, "_IDLE_SOURCE", 777),
            mock.patch.object(GLib, "source_remove") as removed_source,
            mock.patch.object(GLib, "timeout_add", arm),
        ):
            service._reset_idle_timer()

            removed_source.assert_called_once_with(777)
            self.assertEqual(armed, [service.IDLE_TIMEOUT_MS])
            self.assertEqual(service._IDLE_SOURCE, 4242)


class AuthorizationMessage(unittest.TestCase):
    """The user must be able to tell a denied dialog from a dismissed one and
    from a check that never answered; every reply states nothing changed."""

    @staticmethod
    def _identity(text: str) -> str:
        return text

    def test_authorization_message_replies_distinct_text_per_status(self) -> None:
        messages = [
            service.authorization_message(self._identity, status, "")
            for status in (
                AuthStatus.DENIED,
                AuthStatus.CANCELLED,
                AuthStatus.TIMEOUT,
            )
        ]

        self.assertEqual(len(set(messages)), 3)
        for message in messages:
            self.assertIn("Nothing changed.", message)

    def test_authorization_message_includes_detail_of_failed_check(self) -> None:
        message = service.authorization_message(
            self._identity, AuthStatus.ERROR, "polkitd is unavailable"
        )

        self.assertIn("polkitd is unavailable", message)
        self.assertIn("Nothing changed.", message)


class MethodCallCleanup(unittest.TestCase):
    """handle_method_call must not leave the lock held when a handler fails
    before its asynchronous chain starts."""

    def setUp(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def tearDown(self) -> None:
        service._operation_in_progress = False
        service._active_invocation = None
        service._IDLE_SOURCE = None

    def _call(self, method: str, invocation: Any) -> Any:
        return service.handle_method_call(
            mock.Mock(),
            ":1.42",
            service.OBJECT_PATH,
            service.INTERFACE,
            method,
            ("0000:12:00.0", "en") if method == "SetPrimary" else ("en",),
            invocation,
        )

    def test_method_call_releases_lock_after_preauthorization_failure(self) -> None:
        invocation = _invocation()

        with (
            mock.patch.object(
                service,
                "_set_primary_plan",
                side_effect=HelperFailure("Another udev rule sets the preferred GPU."),
            ),
            mock.patch.object(auth, "authorize") as authorize,
            mock.patch.object(GLib, "timeout_add", return_value=1),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self._call("SetPrimary", invocation)

        invocation.return_value.assert_called_once_with(
            GLib.Variant(
                "(bssb)",
                (False, "Another udev rule sets the preferred GPU.", "", False),
            )
        )
        authorize.assert_not_called()
        self.assertFalse(service._operation_in_progress)
        self.assertIsNone(service._active_invocation)

    def test_method_call_replies_failure_tuple_shape_for_set_auto(self) -> None:
        # A synchronous HelperFailure (before the async chain starts) must be
        # answered with the SetAuto reply shape, not the SetPrimary one.
        invocation = _invocation()

        def refusing_translator(_locale: str) -> Any:
            raise HelperFailure("The managed rule is a symlink; refusing to remove it.")

        with (
            mock.patch.object(service, "translator", refusing_translator),
            mock.patch.object(GLib, "timeout_add", return_value=1),
            mock.patch.object(GLib, "source_remove"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self._call("SetAuto", invocation)

        invocation.return_value.assert_called_once_with(
            GLib.Variant(
                "(bsb)",
                (False, "The managed rule is a symlink; refusing to remove it.", False),
            )
        )
        self.assertFalse(service._operation_in_progress)

    def test_method_call_reports_internal_error_for_unexpected_exception(self) -> None:
        invocation = _invocation()

        with (
            mock.patch.object(
                service, "_set_primary_plan", side_effect=RuntimeError("boom")
            ),
            mock.patch.object(GLib, "timeout_add", return_value=1),
            mock.patch.object(GLib, "source_remove"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self._call("SetPrimary", invocation)

        invocation.return_dbus_error.assert_called_once_with(
            udev_rules.DBUS_ERROR_INTERNAL, "Internal error; see the journal."
        )
        self.assertFalse(service._operation_in_progress)

    def test_method_call_failure_does_not_make_next_call_busy(self) -> None:
        invocation = _invocation()

        with (
            mock.patch.object(
                service,
                "_set_primary_plan",
                side_effect=HelperFailure("conflicting rule"),
            ),
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.DENIED, "")
            ),
            mock.patch.object(GLib, "timeout_add", return_value=1),
            mock.patch.object(GLib, "source_remove"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self._call("SetPrimary", invocation)
            self._call("SetAuto", invocation)

        invocation.return_dbus_error.assert_not_called()
        replies = [
            call.args[0].unpack() for call in invocation.return_value.call_args_list
        ]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0], (False, "conflicting rule", "", False))
        self.assertIn("Authorization was denied.", replies[1][1])


class ErrorNames(unittest.TestCase):
    """The D-Bus error names are a stable contract shared by both sides."""

    def test_error_names_are_valid_and_shared(self) -> None:
        self.assertIs(service.DBUS_ERROR_BUSY, udev_rules.DBUS_ERROR_BUSY)
        self.assertIs(service.DBUS_ERROR_INTERNAL, udev_rules.DBUS_ERROR_INTERNAL)
        for name in (service.DBUS_ERROR_BUSY, service.DBUS_ERROR_INTERNAL):
            self.assertRegex(name, r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


@contextlib.contextmanager
def _verify_capability(supported: bool | None) -> Any:
    """Seed the helper's one-shot `udevadm verify` capability cache (None
    means not probed yet) and restore it afterwards."""
    previous = hud._udev_verify_supported
    hud._udev_verify_supported = supported
    try:
        yield
    finally:
        hud._udev_verify_supported = previous


class VerifyRule(unittest.TestCase):
    def test_verify_rule_returns_verified_when_udevadm_accepts(self) -> None:
        started: list[list[str]] = []
        with (
            _verify_capability(True),
            _fake_udev({(hud.UDEVADM, "verify", "/tmp/r.rules"): {"rc": 0}}, started),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)
            self.assertEqual(result, [hud.RefreshState.VERIFIED])
        self.assertEqual(started, [[hud.UDEVADM, "verify", "/tmp/r.rules"]])

    def test_verify_rule_returns_failed_when_udevadm_rejects(self) -> None:
        with (
            _verify_capability(True),
            _fake_udev({(hud.UDEVADM, "verify", "/tmp/r.rules"): {"rc": 1}}, []),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)
            self.assertEqual(result, [hud.RefreshState.FAILED])

    def test_verify_rule_returns_failed_when_step_times_out(self) -> None:
        error = GLib.Error.new_literal(_IO_QUARK, "Operation was cancelled", 8)
        with (
            _verify_capability(True),
            _fake_udev({(hud.UDEVADM, "verify", "/tmp/r.rules"): {"error": error}}, []),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)
            self.assertEqual(result, [hud.RefreshState.FAILED])

    def test_verify_rule_returns_unsupported_when_udevadm_missing(self) -> None:
        started: list[list[str]] = []
        with mock.patch.object(hud, "check_udevadm", return_value=False):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)
            self.assertEqual(result, [hud.RefreshState.UNSUPPORTED])
        self.assertEqual(started, [])

    def test_verify_rule_reports_unsupported_when_udevadm_has_no_verify_verb(
        self,
    ) -> None:
        # An udevadm older than 253 exits 1 for an unknown verb: the same code
        # it uses to reject a rule, so it must not be reported as a rejection
        # of the user's rule.
        started: list[list[str]] = []
        with (
            _verify_capability(None),
            _fake_udev(
                {
                    (hud.UDEVADM, "verify", "--help"): {
                        "rc": 1,
                        "err": "Unknown command verb 'verify'.",
                    },
                    (hud.UDEVADM, "verify", "/tmp/r.rules"): {"rc": 1},
                },
                started,
            ),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)

        self.assertEqual(result, [hud.RefreshState.UNSUPPORTED])
        self.assertEqual(started, [[hud.UDEVADM, "verify", "--help"]])

    def test_verify_rule_probes_the_verb_only_once_per_process(self) -> None:
        started: list[list[str]] = []
        with (
            _verify_capability(None),
            _fake_udev(
                {
                    (hud.UDEVADM, "verify", "--help"): {"rc": 0},
                    (hud.UDEVADM, "verify", "/tmp/r.rules"): {"rc": 0},
                },
                started,
            ),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            result: list[hud.RefreshState] = []
            hud.verify_rule_async("/tmp/r.rules", result.append)
            hud.verify_rule_async("/tmp/r.rules", result.append)

        self.assertEqual(result, [hud.RefreshState.VERIFIED, hud.RefreshState.VERIFIED])
        self.assertEqual(
            started,
            [
                [hud.UDEVADM, "verify", "--help"],
                [hud.UDEVADM, "verify", "/tmp/r.rules"],
                [hud.UDEVADM, "verify", "/tmp/r.rules"],
            ],
        )


class RefreshUdev(unittest.TestCase):
    def setUp(self) -> None:
        self.started: list[list[str]] = []

    def _run(
        self, results: dict[Any, dict[str, Any]], card: str | None
    ) -> hud.RefreshState:
        with (
            _fake_udev(results, self.started),
            mock.patch.object(hud, "check_udevadm", return_value=True),
        ):
            out: list[hud.RefreshState] = []
            hud.refresh_udev_async(card, out.append)
            self.assertEqual(len(out), 1)
            return out[0]

    def test_refresh_udev_returns_verified_when_every_step_succeeds_and_tag_present(
        self,
    ) -> None:
        self.assertEqual(
            self._run(_ok_results("card1"), "card1"), hud.RefreshState.VERIFIED
        )
        self.assertEqual(
            self.started,
            [
                [RELOAD_ARGV[0], "control", "--reload-rules"],
                [TRIGGER_ARGV[0], "trigger", "--subsystem-match=drm", "--settle"],
                list(_info_argv("card1")),
            ],
        )

    def test_refresh_udev_returns_failed_when_reload_fails(self) -> None:
        results = {RELOAD_ARGV: {"rc": 1}, TRIGGER_ARGV: {"rc": 0}}
        self.assertEqual(self._run(results, None), hud.RefreshState.FAILED)
        self.assertEqual(len(self.started), 1)

    def test_refresh_udev_returns_failed_when_trigger_fails(self) -> None:
        results = {RELOAD_ARGV: {"rc": 0}, TRIGGER_ARGV: {"rc": 1}}
        self.assertEqual(self._run(results, None), hud.RefreshState.FAILED)
        self.assertEqual(len(self.started), 2)

    def test_refresh_udev_returns_failed_when_tag_absent(self) -> None:
        results = _ok_results("card1")
        results[_info_argv("card1")] = {"rc": 0, "out": "CURRENT_TAGS=:seat:\n"}
        self.assertEqual(self._run(results, "card1"), hud.RefreshState.FAILED)

    def test_refresh_udev_returns_failed_when_tag_query_fails(self) -> None:
        results = _ok_results("card1")
        results[_info_argv("card1")] = {"rc": 1}
        self.assertEqual(self._run(results, "card1"), hud.RefreshState.FAILED)

    def test_refresh_udev_without_card_skips_tag_check(self) -> None:
        self.assertEqual(self._run(_ok_results(None), None), hud.RefreshState.VERIFIED)
        self.assertEqual(len(self.started), 2)

    def test_refresh_udev_returns_unsupported_when_udevadm_missing(self) -> None:
        with (
            _fake_udev({}, self.started),
            mock.patch.object(hud, "check_udevadm", return_value=False),
        ):
            out: list[hud.RefreshState] = []
            hud.refresh_udev_async(None, out.append)
            self.assertEqual(out, [hud.RefreshState.UNSUPPORTED])
        self.assertEqual(self.started, [])


class UdevStepWrappers(unittest.TestCase):
    """The single udevadm steps the refresh chain runs. Each one maps its exit
    code to the bool its caller acts on; a step that cannot start never counts
    as success."""

    _SPAWN_ERROR = GLib.Error.new_literal(
        _IO_QUARK, 'Failed to execute child process "udevadm"', 0
    )

    def _result(self, argv: tuple[Any, ...], spec: dict[str, Any], start: Any) -> Any:
        """Run one step wrapper against a fake udevadm and return what the
        step handed to its callback."""
        out: list[Any] = []
        with _fake_udev({tuple(argv): spec}, []):
            start(out.append)
        self.assertEqual(len(out), 1, "the step did not answer")
        return out[0]

    def _spawn_failure_result(self, argv: tuple[Any, ...], start: Any) -> Any:
        out: list[Any] = []
        with mock.patch.object(Gio.Subprocess, "new", side_effect=self._SPAWN_ERROR):
            start(out.append)
        self.assertEqual(len(out), 1, "the step did not answer")
        return out[0]

    def _check_card_tag(self, on_done: Any) -> None:
        hud.card_has_tag_async("card1", on_done)

    def test_reload_and_trigger_steps_succeed_when_udevadm_exits_zero(
        self,
    ) -> None:
        for argv, start in (
            (RELOAD_ARGV, hud.reload_rules_async),
            (TRIGGER_ARGV, hud.trigger_drm_async),
        ):
            with self.subTest(step=argv[1]):
                self.assertTrue(self._result(argv, {"rc": 0}, start))

    def test_reload_and_trigger_steps_fail_when_udevadm_exits_nonzero(self) -> None:
        for argv, start in (
            (RELOAD_ARGV, hud.reload_rules_async),
            (TRIGGER_ARGV, hud.trigger_drm_async),
        ):
            with self.subTest(step=argv[1]):
                self.assertFalse(self._result(argv, {"rc": 1}, start))

    def test_reload_and_trigger_steps_fail_when_udevadm_cannot_start(self) -> None:
        for argv, start in (
            (RELOAD_ARGV, hud.reload_rules_async),
            (TRIGGER_ARGV, hud.trigger_drm_async),
        ):
            with self.subTest(step=argv[1]):
                self.assertFalse(self._spawn_failure_result(argv, start))

    def test_card_has_tag_is_true_when_current_tags_carry_the_mutter_tag(self) -> None:
        result = self._result(
            _info_argv("card1"), {"rc": 0, "out": TAGGED_INFO}, self._check_card_tag
        )
        self.assertTrue(result)

    def test_card_has_tag_is_false_when_current_tags_lack_the_mutter_tag(self) -> None:
        result = self._result(
            _info_argv("card1"),
            {"rc": 0, "out": "CURRENT_TAGS=:seat:uaccess:\n"},
            self._check_card_tag,
        )
        self.assertFalse(result)

    def test_card_has_tag_is_false_when_the_info_query_fails(self) -> None:
        self.assertFalse(
            self._result(_info_argv("card1"), {"rc": 1}, self._check_card_tag)
        )

    def test_card_has_tag_is_false_when_udevadm_cannot_start(self) -> None:
        self.assertFalse(
            self._spawn_failure_result(_info_argv("card1"), self._check_card_tag)
        )


class ParseUdevCurrentTags(unittest.TestCase):
    def test_parse_udev_current_tags_extracts_current_tag_list_from_property_output(
        self,
    ) -> None:
        # udev prints CURRENT_TAGS colon-separated with a leading and
        # trailing colon, alongside the cumulative TAGS line.
        out = (
            "SUBSYSTEM=drm\n"
            "DEVTYPE=drm_minor\n"
            "CURRENT_TAGS=:seat:mutter-device-preferred-primary:uaccess:\n"
            "TAGS=:seat:uaccess:\n"
        )
        self.assertEqual(
            hud.parse_udev_current_tags(out),
            ["seat", "mutter-device-preferred-primary", "uaccess"],
        )

    def test_parse_udev_current_tags_returns_empty_list_when_no_current_tags(
        self,
    ) -> None:
        self.assertEqual(hud.parse_udev_current_tags("CURRENT_TAGS=:\n"), [])
        self.assertEqual(hud.parse_udev_current_tags("SUBSYSTEM=drm\n"), [])


class SetPrimaryTransactionBase(unittest.TestCase):
    """Shared setup for the SetPrimary write-path tests."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gpu-switcher-sp-")
        self.addCleanup(self._tmp.cleanup)
        self.rules_dir = self._tmp.name
        self.rule = os.path.join(self.rules_dir, "61-mutter-primary-gpu.rules")
        self.pref = os.path.join(self._tmp.name, "preference.toml")
        self.started: list[list[str]] = []
        service._operation_in_progress = False

    def tearDown(self) -> None:
        service._operation_in_progress = False

    def _run_set_primary(
        self,
        results: dict[Any, dict[str, Any]],
        invocation: Any = None,
        udevadm: bool = True,
        verify_verb: bool = True,
    ) -> Any:
        inv = invocation or _invocation()
        self.started.clear()
        patches = [
            _fake_udev(results, self.started),
            _verify_capability(verify_verb),
            mock.patch.object(rule_store, "MANAGED_RULE", self.rule),
            mock.patch.object(rule_store, "PREFERENCE_PATH", self.pref),
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(
                service, "scan_rules", return_value=udev_rules.RuleScan()
            ),
            mock.patch.object(
                service, "resolve_gpu", return_value=("card1", "0x1002", "0x7550")
            ),
            mock.patch.object(hud, "check_udevadm", return_value=udevadm),
            mock.patch("os.chown"),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            service.handle_set_primary(
                mock.Mock(), "sender", ("0000:12:00.0", "en"), inv
            )
        self.assertTrue(inv.return_value.called, "SetPrimary did not reply")
        return inv.return_value.call_args[0][0].unpack()


class SetPrimaryTransaction(SetPrimaryTransactionBase):
    def test_set_primary_writes_rule_backs_up_and_refreshes_udev(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write('SUBSYSTEM=="drm", TAG="something-else"\n')
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            **_ok_results("card1"),
        }
        with mock.patch.object(rule_store, "fsync_dir") as fsync_dir:
            ok, message, backup, refresh_ok = self._run_set_primary(results)
        self.assertTrue(ok)
        self.assertTrue(refresh_ok)
        self.assertTrue(message.startswith("Rule written for 0000:12:00.0."))
        self.assertNotIn("backup", message.lower())
        self.assertTrue(backup.startswith(self.rule + ".bak."))
        self.assertTrue(os.path.exists(backup))
        with open(self.rule, encoding="utf-8") as f:
            self.assertIn('KERNELS=="0000:12:00.0"', f.read())
        fsync_dir.assert_called_once_with(self.rules_dir)

    def test_set_primary_does_not_rename_when_verify_rejects(self) -> None:
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 1},
            **_ok_results("card1"),
        }
        ok, message, backup, refresh_ok = self._run_set_primary(results)
        self.assertEqual(
            (ok, message, backup, refresh_ok),
            (False, "udevadm verify rejected the rule; nothing changed.", "", False),
        )
        self.assertFalse(os.path.exists(self.rule))

    def test_set_primary_writes_the_rule_when_udevadm_has_no_verify_verb(self) -> None:
        # With no `verify` verb the write proceeds, and a passing step must not
        # be reported as if the rule had been checked.
        ok, message, _backup, refresh_ok = self._run_set_primary(
            {(hud.UDEVADM, "verify", "*"): {"rc": 0}, **_ok_results("card1")},
            verify_verb=False,
        )

        self.assertTrue(ok)
        self.assertTrue(refresh_ok)
        self.assertEqual(
            message,
            "Rule written for 0000:12:00.0 without udevadm verification. "
            "Udev rules reloaded.",
        )
        self.assertTrue(os.path.exists(self.rule))

    def test_set_primary_runs_the_udevadm_steps_the_timeout_budget_counts(
        self,
    ) -> None:
        # core.udev sizes the client's D-Bus timeout from this step count: a
        # step added without the budget would make the app give up on a helper
        # that is still working. The worst case is verify + the full refresh
        # chain (reload, trigger, tag check) that then fails, plus the card-less
        # rollback refresh (reload, trigger) that re-syncs udev.
        results: dict[Any, dict[str, Any]] = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            RELOAD_ARGV: {"rc": 0},
            TRIGGER_ARGV: {"rc": 0},
            # No mutter tag -> the tag check fails -> the refresh reports FAILED,
            # which triggers the rollback refresh.
            _info_argv("card1"): {"rc": 0, "out": "CURRENT_TAGS=:seat:\n"},
        }
        self._run_set_primary(results)

        verbs = [argv[1] for argv in self.started if argv[0] == hud.UDEVADM]
        self.assertEqual(
            verbs, ["verify", "control", "trigger", "info", "control", "trigger"]
        )
        self.assertEqual(len(verbs), udev_rules.SET_PRIMARY_STEP_COUNT)

    def test_set_primary_does_not_rename_when_backup_fails(self) -> None:
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            **_ok_results("card1"),
        }
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        with mock.patch.object(rule_store, "backup_rule", return_value=""):
            ok, message, backup, refresh_ok = self._run_set_primary(results)
        self.assertEqual(
            (ok, message, backup, refresh_ok),
            (False, "Backup of the existing rule failed; nothing changed.", "", False),
        )
        with open(self.rule, encoding="utf-8") as f:
            self.assertEqual(f.read(), "old rule\n")

    def test_set_primary_reports_failure_when_rename_fails(self) -> None:
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            **_ok_results("card1"),
        }
        # Fail only the rule's rename: the preference's atomic rename now runs
        # first and must still succeed for this to exercise the rule path.
        real_rename = os.rename

        def rename_rule_only(*args, **kwargs):
            if len(args) >= 2 and args[1] == self.rule:
                raise OSError("boom")
            return real_rename(*args, **kwargs)

        with mock.patch.object(os, "rename", side_effect=rename_rule_only):
            ok, message, backup, refresh_ok = self._run_set_primary(results)
        self.assertEqual(
            (ok, message, backup, refresh_ok),
            (False, "Failed to write the managed rule; nothing changed.", "", False),
        )

    def test_set_primary_idempotent_when_rule_already_matches(self) -> None:
        content = gpu.rule_text("0000:12:00.0", "0x1002", "0x7550")
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write(content)
        results = _ok_results("card1")  # no verify step on the idempotent path
        with mock.patch.object(rule_store, "fsync_dir") as fsync_dir:
            ok, message, backup, refresh_ok = self._run_set_primary(results)
        self.assertTrue(ok)
        self.assertTrue(refresh_ok)
        self.assertEqual(backup, "")
        self.assertEqual(
            message, "The rule is already set for 0000:12:00.0. Udev rules reloaded."
        )
        fsync_dir.assert_not_called()

    def test_set_primary_retains_only_the_newest_backups(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        for i in range(rule_store.BACKUP_KEEP + 2):
            with open(
                f"{self.rule}.bak.2026010{i}T000000Z.{i:06x}", "w", encoding="utf-8"
            ) as f:
                f.write(f"backup {i}\n")
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            **_ok_results("card1"),
        }
        ok, _message, backup, _refresh_ok = self._run_set_primary(results)
        self.assertTrue(ok)
        backups = sorted(
            e
            for e in os.listdir(self.rules_dir)
            if e.startswith("61-mutter-primary-gpu.rules.bak.")
        )
        self.assertEqual(len(backups), rule_store.BACKUP_KEEP)
        self.assertIn(os.path.basename(backup), backups)

    def test_set_primary_restores_rule_and_preference_when_refresh_fails(self) -> None:
        # A switch whose udev refresh fails must leave the system exactly as it
        # was: the previous rule and the previous preference come back, and a
        # card-less rollback refresh re-syncs udev afterwards.
        old_rule = 'SUBSYSTEM=="drm", TAG="old-gpu"\n'
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write(old_rule)
        with open(self.pref, "w", encoding="utf-8") as f:
            f.write(preference.format_preference("0000:01:00.0"))
        results: dict[Any, dict[str, Any]] = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            RELOAD_ARGV: {"rc": 0},
            TRIGGER_ARGV: {"rc": 0},
            # No mutter tag -> the tag check fails -> the refresh reports
            # FAILED, which triggers the rollback.
            _info_argv("card1"): {"rc": 0, "out": "CURRENT_TAGS=:seat:\n"},
        }
        ok, message, backup, refresh_ok = self._run_set_primary(results)

        self.assertFalse(ok)
        self.assertTrue(refresh_ok)  # the rollback refresh itself succeeded
        self.assertEqual(backup, "")
        self.assertTrue(
            message.startswith(
                "The switch could not be completed; the previous state was restored."
            )
        )
        with open(self.rule, encoding="utf-8") as f:
            self.assertEqual(f.read(), old_rule)
        self.assertEqual(preference.read_preference(self.pref), "0000:01:00.0")
        # verify + (reload, trigger, tag check) then the card-less rollback
        # (reload, trigger).
        verbs = [argv[1] for argv in self.started if argv[0] == hud.UDEVADM]
        self.assertEqual(
            verbs, ["verify", "control", "trigger", "info", "control", "trigger"]
        )

    def test_set_primary_removes_rule_and_preference_when_first_set_fails(self) -> None:
        # A first-time switch with no previous rule or preference, whose refresh
        # fails, must undo both the written rule and the written preference.
        results: dict[Any, dict[str, Any]] = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            RELOAD_ARGV: {"rc": 0},
            TRIGGER_ARGV: {"rc": 0},
            _info_argv("card1"): {"rc": 0, "out": "CURRENT_TAGS=:seat:\n"},
        }
        ok, message, _backup, _refresh_ok = self._run_set_primary(results)

        self.assertFalse(ok)
        self.assertTrue(
            message.startswith(
                "The switch could not be completed; the previous state was restored."
            )
        )
        self.assertFalse(os.path.exists(self.rule))
        self.assertIsNone(preference.read_preference(self.pref))


class SetPrimaryNonUtf8(SetPrimaryTransactionBase):
    def test_set_primary_overwrites_non_utf8_existing_rule(self) -> None:
        # A broken hand edit may leave invalid UTF-8 in the rule; the read
        # is byte-based so the comparison and overwrite must not crash.
        with open(self.rule, "wb") as f:
            f.write(b'SUBSYSTEM=="drm", TAG\x80="x"\n')
        results = {
            (hud.UDEVADM, "verify", "*"): {"rc": 0},
            **_ok_results("card1"),
        }
        ok, _message, backup, _refresh_ok = self._run_set_primary(results)
        self.assertTrue(ok)
        with open(self.rule, encoding="utf-8") as f:
            self.assertIn('KERNELS=="0000:12:00.0"', f.read())
        self.assertTrue(backup)


class SetPrimaryUnsupported(SetPrimaryTransactionBase):
    """udevadm missing: verification is impossible, and a refresh cannot
    be reported as fresh - the user must be told a reboot is required."""

    def test_set_primary_reports_unsupported_when_udevadm_missing(self) -> None:
        results = _ok_results("card1")
        ok, message, _backup, refresh_ok = self._run_set_primary(results, udevadm=False)
        self.assertTrue(ok)  # the rule was still written
        self.assertFalse(refresh_ok)
        self.assertIn("could not be verified", message)
        self.assertIn("reboot is required", message)
        self.assertTrue(os.path.exists(self.rule))


class SetAutoTransactionBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gpu-switcher-sa-")
        self.addCleanup(self._tmp.cleanup)
        self.rules_dir = self._tmp.name
        self.rule = os.path.join(self.rules_dir, "61-mutter-primary-gpu.rules")
        self.pref = os.path.join(self._tmp.name, "preference.toml")
        service._operation_in_progress = False

    def tearDown(self) -> None:
        service._operation_in_progress = False

    def _run_set_auto(
        self,
        results: dict[Any, dict[str, Any]] | None = None,
        invocation: Any = None,
        udevadm: bool = True,
    ) -> Any:
        inv = invocation or _invocation()
        patches = [
            _fake_udev(results or _ok_results(None), []),
            mock.patch.object(rule_store, "MANAGED_RULE", self.rule),
            mock.patch.object(rule_store, "PREFERENCE_PATH", self.pref),
            mock.patch.object(
                auth, "authorize", _fake_authorize(AuthStatus.AUTHORIZED, "")
            ),
            mock.patch.object(hud, "check_udevadm", return_value=udevadm),
            mock.patch("os.chown"),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            service.handle_set_auto(mock.Mock(), "sender", ("en",), inv)
        self.assertTrue(inv.return_value.called, "SetAuto did not reply")
        return inv.return_value.call_args[0][0].unpack()


class SetAutoTransaction(SetAutoTransactionBase):
    def test_set_auto_retains_only_the_newest_backups(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        for i in range(rule_store.BACKUP_KEEP + 2):
            with open(
                f"{self.rule}.bak.2026010{i}T000000Z.{i:06x}", "w", encoding="utf-8"
            ) as f:
                f.write(f"backup {i}\n")

        ok, _message, _refresh_ok = self._run_set_auto()

        self.assertTrue(ok)
        backups = [
            e
            for e in os.listdir(self.rules_dir)
            if e.startswith("61-mutter-primary-gpu.rules.bak.")
        ]
        self.assertEqual(len(backups), rule_store.BACKUP_KEEP)

    def test_set_auto_removes_rule_backs_up_and_refreshes(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write('SUBSYSTEM=="drm", TAG="x"\n')
        ok, message, refresh_ok = self._run_set_auto()
        self.assertTrue(ok)
        self.assertTrue(refresh_ok)
        self.assertFalse(os.path.exists(self.rule))
        self.assertIn("Managed rule removed.", message)
        self.assertNotIn("backup", message.lower())
        self.assertEqual(
            len(
                [
                    e
                    for e in os.listdir(self.rules_dir)
                    if e.startswith("61-mutter-primary-gpu.rules.bak.")
                ]
            ),
            1,
        )

    def test_set_auto_refuses_symlink(self) -> None:
        os.symlink("/nonexistent-target", self.rule)
        ok, message, refresh_ok = self._run_set_auto()
        self.assertEqual(
            (ok, message, refresh_ok),
            (False, "The managed rule is a symlink; refusing to remove it.", False),
        )
        self.assertTrue(os.path.islink(self.rule))

    def test_set_auto_reports_failure_when_backup_fails(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        with mock.patch.object(rule_store, "backup_rule", return_value=""):
            ok, message, refresh_ok = self._run_set_auto()
        self.assertEqual(
            (ok, message, refresh_ok),
            (False, "Backup of the existing rule failed; nothing removed.", False),
        )
        with open(self.rule, encoding="utf-8") as f:
            self.assertEqual(f.read(), "old rule\n")

    def test_set_auto_reports_failure_when_unlink_fails(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        with (
            mock.patch.object(
                rule_store, "backup_rule", return_value=self.rule + ".bak.x"
            ),
            mock.patch.object(os, "unlink", side_effect=OSError("boom")),
        ):
            ok, message, refresh_ok = self._run_set_auto()
        self.assertEqual(
            (ok, message, refresh_ok),
            (False, "Failed to remove the managed rule; nothing changed.", False),
        )
        self.assertTrue(os.path.exists(self.rule))


class SetAutoAlreadyAuto(SetAutoTransactionBase):
    def test_set_auto_is_idempotent_when_rule_is_absent(self) -> None:
        ok, message, refresh_ok = self._run_set_auto()
        self.assertTrue(ok)
        self.assertTrue(refresh_ok)
        self.assertEqual(
            message,
            "No managed rule (auto selection already in effect). Udev rules reloaded.",
        )

    def test_set_auto_reports_unsupported_when_rule_absent_and_udevadm_missing(
        self,
    ) -> None:
        ok, message, refresh_ok = self._run_set_auto(udevadm=False)
        self.assertTrue(ok)
        self.assertFalse(refresh_ok)
        self.assertIn("could not be verified", message)


class SetAutoUnsupported(SetAutoTransactionBase):
    """udevadm missing: a removal refresh must be reported as unverifiable."""

    def test_set_auto_reports_unsupported_when_udevadm_missing(self) -> None:
        with open(self.rule, "w", encoding="utf-8") as f:
            f.write("old rule\n")
        ok, message, refresh_ok = self._run_set_auto(udevadm=False)
        self.assertTrue(ok)
        self.assertFalse(refresh_ok)
        self.assertIn("could not be verified", message)
        self.assertIn("reboot is required", message)
        self.assertFalse(os.path.exists(self.rule))


class UdevadmConfigure(unittest.TestCase):
    """The udevadm executable comes from trusted system configuration, then
    from PATH: a caller's environment cannot point the helper at another
    binary."""

    def setUp(self) -> None:
        self.previous = hud.UDEVADM

    def tearDown(self) -> None:
        hud.UDEVADM = self.previous
        hud._udevadm_available = None

    def test_explicit_configured_path_wins_over_path_lookup(self) -> None:
        with mock.patch.object(hud.shutil, "which", return_value="/usr/bin/udevadm"):
            hud.configure("/nix/store/abc-systemd/bin/udevadm")
        self.assertEqual(hud.UDEVADM, "/nix/store/abc-systemd/bin/udevadm")

    def test_falls_back_to_first_udevadm_on_path(self) -> None:
        with mock.patch.object(hud.shutil, "which", return_value="/usr/bin/udevadm"):
            hud.configure(None)
        self.assertEqual(hud.UDEVADM, "/usr/bin/udevadm")

    def test_stays_unset_and_unavailable_when_udevadm_is_nowhere(self) -> None:
        with mock.patch.object(hud.shutil, "which", return_value=None):
            hud.configure(None)
        self.assertEqual(hud.UDEVADM, "")
        self.assertFalse(hud.check_udevadm())

    def test_availability_is_rechecked_after_reconfigure(self) -> None:
        hud.configure("/definitely/absent/udevadm")
        self.assertFalse(hud.check_udevadm())
        hud.configure(sys.executable)
        self.assertTrue(hud.check_udevadm())


class MainConfiguration(unittest.TestCase):
    """main() binds the runtime paths from trusted configuration before it
    touches udev or the bus, and refuses to start on a broken configuration."""

    def test_broken_configuration_refuses_to_start(self) -> None:
        with (
            mock.patch.object(
                service, "load_settings", side_effect=SettingsError("broken")
            ),
            mock.patch.object(hud, "configure") as configure,
            mock.patch.object(hud, "check_udevadm"),
            mock.patch.object(GLib, "MainLoop"),
            self.assertRaises(SystemExit) as ctx,
        ):
            service.main()
        self.assertEqual(ctx.exception.code, 1)
        configure.assert_not_called()

    def test_start_binds_udevadm_rule_path_and_locales_from_settings(self) -> None:
        settings = mock.Mock(
            udevadm="/x/udevadm",
            rule_dir="/run/udev/rules.d",
            state_dir="/var/lib/gpu-switcher",
            locale_dir="/y/locale",
        )
        with (
            mock.patch.object(service, "load_settings", return_value=settings),
            mock.patch.object(hud, "configure") as configure,
            mock.patch.object(hud, "check_udevadm", return_value=True),
            mock.patch.object(rule_store, "MANAGED_RULE"),
            mock.patch.object(service, "LOCALE_DIRS"),
            mock.patch.object(service, "SUPPORTED_LOCALES"),
            mock.patch.object(
                service.i18n, "localedirs", return_value=["/y/locale"]
            ) as localedirs,
            mock.patch.object(service, "_shipped_locales", return_value=("en",)),
            mock.patch.object(Gio, "bus_get_sync", return_value=mock.Mock()),
            mock.patch.object(Gio, "bus_own_name"),
            mock.patch.object(GLib, "MainLoop") as loop_cls,
            mock.patch.object(service, "_IDLE_SOURCE", None),
        ):
            loop_cls.return_value.run.return_value = None
            service.main()
            self.assertEqual(
                rule_store.MANAGED_RULE,
                "/run/udev/rules.d/61-mutter-primary-gpu.rules",
            )
        configure.assert_called_once_with("/x/udevadm")
        localedirs.assert_called_once_with("/y/locale")


class IdleTimerInMain(unittest.TestCase):
    def test_main_arms_idle_timer_without_any_handled_call(self) -> None:
        # A D-Bus-answered call (gdbus introspect) must not keep the
        # helper alive: the idle timer is armed as soon as the name is
        # owned, so 60 s after the last real call the process exits.
        with (
            mock.patch.object(
                service,
                "load_settings",
                return_value=mock.Mock(
                    udevadm="udevadm",
                    rule_dir="udevadm",
                    state_dir="state",
                    locale_dir=None,
                ),
            ),
            mock.patch.object(hud, "configure"),
            mock.patch.object(hud, "check_udevadm", return_value=True),
            mock.patch.object(rule_store, "MANAGED_RULE", "udevadm"),
            mock.patch.object(service, "managed_rule_path", return_value="udevadm"),
            mock.patch.object(
                service.i18n, "localedirs", return_value=service.LOCALE_DIRS
            ),
            mock.patch.object(
                service, "_shipped_locales", return_value=service.SUPPORTED_LOCALES
            ),
            mock.patch.object(Gio, "bus_get_sync", return_value=mock.Mock()),
            mock.patch.object(Gio, "bus_own_name"),
            mock.patch.object(GLib, "MainLoop") as loop_cls,
            mock.patch.object(service, "_IDLE_SOURCE", None),
        ):
            loop_cls.return_value.run.return_value = None
            service.main()
            self.assertIsNotNone(service._IDLE_SOURCE)


class BusContract(unittest.TestCase):
    def test_bus_contract_matches_helper_service_name_and_path_and_interface(
        self,
    ) -> None:
        self.assertEqual(bus.HELPER_NAME, service.SERVICE_NAME)
        self.assertEqual(bus.HELPER_PATH, service.OBJECT_PATH)
        self.assertEqual(bus.HELPER_IFACE, service.INTERFACE)

    def test_bus_contract_matches_introspection_methods_and_signatures(self) -> None:
        """INTROSPECTION_XML must declare the signatures the app side
        (bus.py) actually sends and expects, method for method."""

        def flat(sig: str) -> str:
            # A variant's format string is parenthesized for tuples, while
            # the introspection's per-arg concatenation is not.
            if sig.startswith("(") and sig.endswith(")"):
                return sig[1:-1]
            return sig

        expected = {
            "SetPrimary": ("ss", "bssb"),
            "SetAuto": ("s", "bsb"),
        }
        node = Gio.DBusNodeInfo.new_for_xml(service.INTROSPECTION_XML)
        iface = node.interfaces[0]
        self.assertEqual(iface.name, service.INTERFACE)
        self.assertEqual(iface.name, bus.HELPER_IFACE)
        for name, signatures in expected.items():
            method = iface.lookup_method(name)
            declared = (
                "".join(a.signature for a in method.in_args),
                "".join(a.signature for a in method.out_args),
            )
            self.assertEqual(declared, signatures, name)

        sent = []
        connection = mock.Mock()
        connection.call.side_effect = lambda *args: sent.append(args)
        with mock.patch.object(Gio, "bus_get_sync", return_value=connection):
            bus.set_primary("0000:12:00.0", "en", lambda *a: None)
            bus.set_auto("en", lambda *a: None)
        self.assertEqual(len(sent), 2)
        for args, (method_name, signatures) in zip(
            sent,
            (("SetPrimary", expected["SetPrimary"]), ("SetAuto", expected["SetAuto"])),
            strict=True,
        ):
            bus_name, bus_path, iface_name, method, params, reply_type = args[:6]
            self.assertEqual(
                (bus_name, bus_path, iface_name, method),
                (bus.HELPER_NAME, bus.HELPER_PATH, bus.HELPER_IFACE, method_name),
            )
            self.assertEqual(flat(params.get_type_string()), signatures[0])
            self.assertEqual(flat(reply_type.dup_string()), signatures[1])


class UdevRealRuntime(unittest.TestCase):
    """Exercise the real pygobject Subprocess runtime (no mock) so the
    communicate_finish return type is what the code actually sees."""

    def test_run_udev_async_decodes_real_subprocess_output(self) -> None:
        result: list[Any] = []
        loop = GLib.MainLoop()

        def on_done(rc: Any, out: Any, err: Any) -> None:
            result.append((rc, out, err))
            loop.quit()

        def _safety() -> bool:
            # A regression that never fires on_done must not hang the suite.
            loop.quit()
            return False

        GLib.timeout_add(15000, _safety)
        hud.run_udev_async(["echo", "hello-world"], on_done)
        loop.run()
        # stdout must come back as decoded str (from GLib.Bytes), not raw
        # bytes/Bytes; empty stderr is "".
        self.assertEqual(result, [(0, "hello-world\n", "")])


if __name__ == "__main__":
    unittest.main()

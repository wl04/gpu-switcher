"""gpu-switcher helper: root, D-Bus-activated system-bus service.

Methods:
  SetPrimary(pci, locale) -> (ok, message, backup_path, refresh_ok)
  SetAuto(locale)         -> (ok, message, refresh_ok)

Each call authorizes through polkit (auth.py), changes the managed rule, then
refreshes udev under the same authorization. A failed refresh sets
refresh_ok to False and leaves reboot as the fallback. SetPrimary also checks
that the chosen card's current udev tags carry the mutter tag.

Concurrency: one mutating call runs at a time; a concurrent one gets the Busy
D-Bus error. All long work is asynchronous, so the main loop stays
responsive. Expected failures are HelperFailure and reply with the failure
tuple; anything else becomes the Internal D-Bus error, with the detail logged
to stderr (the journal).

GDBus: method calls are served by the object registered with
connection.register_object(); its handler is called with (connection, sender,
path, interface, method, params, invocation). The object is registered before
g_bus_own_name() because the broker retries a client's pending call the
instant the name is acquired.
"""

import gettext
import os
import sys
import traceback
from collections.abc import Sequence

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from gpu_switcher import i18n
from gpu_switcher.core import preference
from gpu_switcher.core.config import SettingsError, load_settings
from gpu_switcher.core.gpu import resolve_gpu, rule_text
from gpu_switcher.core.preference import preference_path
from gpu_switcher.core.udev import (
    DBUS_ERROR_BUSY,
    DBUS_ERROR_INTERNAL,
    managed_rule_path,
    scan_rules,
)
from gpu_switcher.helper import auth, rule_store
from gpu_switcher.helper import udev as hud
from gpu_switcher.helper.auth import AuthStatus
from gpu_switcher.helper.errors import HelperFailure

SERVICE_NAME = "com.github.wl04.gpu_switcher.Helper"
OBJECT_PATH = "/com/github/wl04/gpu_switcher/Helper"
INTERFACE = "com.github.wl04.gpu_switcher.Helper"

INTROSPECTION_XML = f"""<node name="{OBJECT_PATH}">
  <interface name="{INTERFACE}">
    <method name="SetPrimary">
      <arg type="s" name="pci" direction="in"/>
      <arg type="s" name="locale" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
      <arg type="s" name="message" direction="out"/>
      <arg type="s" name="backup_path" direction="out"/>
      <arg type="b" name="refresh_ok" direction="out"/>
    </method>
    <method name="SetAuto">
      <arg type="s" name="locale" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
      <arg type="s" name="message" direction="out"/>
      <arg type="b" name="refresh_ok" direction="out"/>
    </method>
  </interface>
</node>
"""


# The locale arrives from an unauthenticated caller. Only catalog languages
# that are actually shipped are accepted; anything else (unknown, path-shaped,
# over-long) becomes English, so a catalog lookup never leaves LOCALE_DIRS.
def _shipped_locales(localedirs: Sequence[str]) -> tuple[str, ...]:
    """The languages with catalogs in these directories, plus the English
    fallback. A missing or unreadable directory contributes nothing."""
    languages: set[str] = set()
    for localedir in localedirs:
        try:
            entries = os.listdir(localedir)
        except OSError:
            continue
        languages.update(
            e for e in entries if os.path.isdir(os.path.join(localedir, e))
        )
    return tuple(("en", *sorted(languages - {"en"})))


# Installed catalog directories, plus this checkout's: a helper run from sources
# answers in the caller's language the way the polkit dialog does.
LOCALE_DIRS = i18n.localedirs()
SUPPORTED_LOCALES = _shipped_locales(LOCALE_DIRS)
_MAX_LOCALE_LEN = 32


def normalize_locale(locale: str) -> str:
    """Map a caller-supplied locale to a supported catalog language.

    Returns the language part ('ru_RU.UTF-8' -> 'ru') when supported, else
    'en'. Path-shaped values and values over _MAX_LOCALE_LEN are rejected:
    gettext would use them as path components and could open files outside
    LOCALE_DIRS.
    """
    if not isinstance(locale, str) or not locale:
        return "en"
    if len(locale) > _MAX_LOCALE_LEN:
        return "en"
    if "/" in locale or "\\" in locale or ".." in locale:
        return "en"
    language = locale.split(".")[0].split("_")[0].split("-")[0]
    return language if language in SUPPORTED_LOCALES else "en"


def translator(locale: str) -> i18n.Translator:
    """gettext for this helper invocation (locale supplied by the caller).

    The locale goes through normalize_locale first, and catalogs are read from
    LOCALE_DIRS only. English when no catalog ships the language anywhere.
    """
    language = normalize_locale(locale)
    langs = [language] if language == "en" else [language, "en"]
    for localedir in LOCALE_DIRS:
        try:
            return gettext.translation(
                "gpu-switcher", localedir, languages=langs, fallback=False
            ).gettext
        except OSError:
            continue
    return lambda s: s


# Operation lock: one mutating call at a time; a concurrent one gets Busy.
_operation_in_progress = False
# The invocation holding the lock: a failure releases the lock only if it is
# the failing call's.
_active_invocation = None


def _claim_operation(invocation=None) -> bool:
    """Claim the operation lock; False when another operation is in flight."""
    global _operation_in_progress, _active_invocation
    if _operation_in_progress:
        return False
    _operation_in_progress = True
    _active_invocation = invocation
    return True


def _release_operation() -> None:
    global _operation_in_progress, _active_invocation
    _operation_in_progress = False
    _active_invocation = None


def _internal_error(invocation, detail):
    """Reply with the internal-error D-Bus error and log the detail."""
    print("error: " + detail, file=sys.stderr)
    invocation.return_dbus_error(
        DBUS_ERROR_INTERNAL, "Internal error; see the journal."
    )


def _fail_operation(invocation, detail):
    """Unexpected failure: release the lock when this call holds it, then
    reply with the internal error."""
    if _operation_in_progress and _active_invocation is invocation:
        _release_operation()
    _internal_error(invocation, detail)


def _abort_active_operation(detail):
    """Failure inside an asynchronous callback of the in-flight operation."""
    invocation = _active_invocation
    if invocation is None:
        print("error: " + detail, file=sys.stderr)
        _release_operation()
        return
    _fail_operation(invocation, detail)
    _reset_idle_timer()


hud.callback_error_handler = _abort_active_operation


def _guarded(invocation, fn, fail_expected):
    """Wrap an asynchronous callback so a failure answers the call and frees
    the lock instead of wedging the helper.

    `fail_expected(message)` replies an expected failure (HelperFailure) with
    this method's own failure tuple, which is what the client and the
    localized text expect; only an unexpected exception is the internal error.
    """

    def wrapper(*args):
        try:
            fn(*args)
        except HelperFailure as failure:
            print(f"failure: {failure.args[0]}", file=sys.stderr)
            fail_expected(failure.args[0])
        except Exception:
            _fail_operation(
                invocation,
                f"unhandled exception in callback:\n{traceback.format_exc()}",
            )
            _reset_idle_timer()

    return wrapper


def authorization_message(tr: i18n.Translator, status: AuthStatus, detail: str) -> str:
    """Localized reply for a call that was not authorized."""
    if status is AuthStatus.DENIED:
        return tr("Authorization was denied. Nothing changed.")
    if status is AuthStatus.CANCELLED:
        return tr("Authorization was cancelled. Nothing changed.")
    if status is AuthStatus.TIMEOUT:
        return tr("The authorization check timed out. Nothing changed.")
    return tr("Could not check authorization (%s). Nothing changed.") % detail


def _set_primary_plan(pci, tr):
    """Pre-authorization checks for SetPrimary; raises HelperFailure.

    A rule root cannot read is refused but not accused: without reading it there
    is no way to tell whether it sets the tag. Returns (card, vendor, device)
    when the target is valid.
    """
    # Exclude the rule this helper owns by its configured path, not the
    # compiled-in default: a custom rule_dir must not read as a conflict.
    scan = scan_rules(managed_rule=rule_store.MANAGED_RULE)
    if scan.conflicts:
        print(f"SetPrimary: conflicts found: {scan.conflicts}", file=sys.stderr)
        raise HelperFailure(
            tr(
                "Another udev rule sets the preferred GPU: %s. Resolve it manually first."
            )
            % scan.conflicts[0]
        )
    if scan.unreadable:
        # Calling this a conflict would send the user to resolve a file that may
        # never have set the tag; the honest answer is which one could not be read.
        print(f"SetPrimary: unreadable rules: {scan.unreadable}", file=sys.stderr)
        raise HelperFailure(
            tr(
                "Could not read the udev rule %s. It might set the preferred GPU; make it readable or remove it."
            )
            % scan.unreadable[0]
        )
    resolved = resolve_gpu(pci)
    if resolved is None:
        print(f"SetPrimary: invalid PCI {pci!r}", file=sys.stderr)
        raise HelperFailure(
            tr("Target PCI %s is not a valid display controller.") % pci
        )
    card, vendor, device = resolved
    print(
        f"SetPrimary: resolved {pci} -> card={card} vendor={vendor} device={device}",
        file=sys.stderr,
    )
    rule_store.check_not_symlink(
        tr("The managed rule is a symlink; refusing to modify it.")
    )
    return card, vendor, device


def handle_set_primary(
    connection: Gio.DBusConnection,
    sender: str,
    params: GLib.Variant,
    invocation: Gio.DBusMethodInvocation,
) -> None:
    """SetPrimary(pci, locale). Expected failures raise HelperFailure and are
    answered with this method's failure tuple; unexpected exceptions become
    the internal error. The async chain replies through finish()."""
    pci, locale = params
    tr = translator(locale)
    print(f"SetPrimary: pci={pci!r} locale={locale!r} sender={sender}", file=sys.stderr)
    if not _claim_operation(invocation):
        print("SetPrimary: operation already in progress; rejecting", file=sys.stderr)
        invocation.return_dbus_error(
            DBUS_ERROR_BUSY, "Another operation is in progress."
        )
        return
    _set_primary_plan(pci, tr)  # validate early; rechecked after authorization
    # GDBusMethodInvocation has no get_cancellable() in pygobject; use our own.
    cancellable = Gio.Cancellable.new()

    def finish(ok, message, backup, refresh_ok):
        _release_operation()
        _reset_idle_timer()
        invocation.return_value(
            GLib.Variant("(bssb)", (ok, message, backup, refresh_ok))
        )

    def fail_expected(message):
        finish(False, message, "", False)

    def on_auth(status, detail):
        if status is not AuthStatus.AUTHORIZED:
            print(
                f"SetPrimary: authorization {status}; nothing changed", file=sys.stderr
            )
            finish(False, authorization_message(tr, status, detail), "", False)
            return
        print("SetPrimary: authorized", file=sys.stderr)
        # The authorization wait can last minutes: recheck the GPU, the
        # conflicts and the rule path before touching anything.
        try:
            card, vendor, device = _set_primary_plan(pci, tr)
        except HelperFailure as failure:
            finish(False, failure.args[0], "", False)
            return
        content = rule_text(pci, vendor, device)
        # The preference is the source of truth and is read back before the
        # write so a failed refresh can be rolled back to it. A broken
        # preference is read as "none": the rule still reflects the last
        # working state, and the write below replaces the preference anyway.
        try:
            prev_pref = preference.read_preference(rule_store.PREFERENCE_PATH)
        except preference.PreferenceError as error:
            print(f"SetPrimary: unreadable preference: {error}", file=sys.stderr)
            prev_pref = None
        # Read as bytes: the existing rule may hold invalid UTF-8 (a broken
        # hand edit); comparing bytes keeps the overwrite path working. Absent
        # is None (restore removes it); unreadable is b"" (restore rewrites it).
        try:
            with open(rule_store.MANAGED_RULE, "rb") as f:
                prev_rule = f.read()
        except FileNotFoundError:
            prev_rule = None
        except OSError:
            prev_rule = b""

        def restore_preference(stored):
            """Put the preference back to `stored` (None removes it). Raises
            on failure; the caller turns that into the internal error."""
            if stored is None:
                preference.remove_preference(rule_store.PREFERENCE_PATH)
            else:
                preference.write_preference(rule_store.PREFERENCE_PATH, stored)

        def on_rule_written(ok, message, backup, state):
            if ok and state is hud.RefreshState.VERIFIED:
                finish(True, message, backup, True)
                return
            if ok and state is hud.RefreshState.UNSUPPORTED:
                finish(True, message, backup, False)
                return
            if ok:  # state is FAILED: undo the write, then re-sync udev
                print(
                    "SetPrimary: refresh failed; restoring previous state",
                    file=sys.stderr,
                )
                rule_store.restore_rule_content(prev_rule)
                restore_preference(prev_pref)

                def on_rollback_refresh(rstate):
                    message = rule_store.refresh_message(
                        tr,
                        rstate,
                        leading=tr(
                            "The switch could not be completed; "
                            "the previous state was restored."
                        ),
                        verified_sentence=tr("Udev rules reloaded."),
                    )
                    finish(False, message, "", rstate is hud.RefreshState.VERIFIED)

                hud.refresh_udev_async(None, on_rollback_refresh, cancellable)
                return
            # ok is False: the rule was never changed; undo the preference.
            restore_preference(prev_pref)
            finish(False, message, "", False)

        # Persist the choice before the rule so a crash in between still keeps
        # it: the boot-time restore turns a preference without a rule back into
        # a rule. A failure here is unexpected (disk/permission) and becomes the
        # internal error via _guarded.
        if prev_pref != pci:
            preference.write_preference(rule_store.PREFERENCE_PATH, pci)
            print(f"SetPrimary: preference saved for {pci}", file=sys.stderr)
        if prev_rule == content.encode():
            print(
                f"SetPrimary: rule already set for {pci}; nothing to do",
                file=sys.stderr,
            )

            def on_refresh_idempotent(state):
                finish(
                    True,
                    rule_store.refresh_message(
                        tr,
                        state,
                        leading=tr("The rule is already set for %s.") % pci,
                        verified_sentence=tr("Udev rules reloaded."),
                    ),
                    "",
                    state == hud.RefreshState.VERIFIED,
                )

            hud.refresh_udev_async(card, on_refresh_idempotent, cancellable)
            return
        rule_store.write_rule_atomically(
            pci, content, card, tr, on_rule_written, cancellable
        )

    sender_bus = invocation.get_message().get_sender()
    auth.authorize(
        connection,
        sender_bus,
        locale,
        _guarded(invocation, on_auth, fail_expected),
        cancellable,
    )


def _set_auto_apply(tr):
    """Remove the managed rule after authorization; raises HelperFailure.
    Returns (backup, leading, verified_sentence) for the reply message."""
    rule_store.check_not_symlink(
        tr("The managed rule is a symlink; refusing to remove it.")
    )
    backup = ""
    if os.path.exists(rule_store.MANAGED_RULE):
        backup = rule_store.backup_rule()
        if backup == "":
            raise HelperFailure(
                tr("Backup of the existing rule failed; nothing removed.")
            )
        rule_store.retain_backups()
        try:
            rule_store.unlink_managed_rule()
        except OSError as error:
            print("SetAuto: failed to remove the managed rule", file=sys.stderr)
            raise HelperFailure(
                tr("Failed to remove the managed rule; nothing changed.")
            ) from error
        print(f"SetAuto: rule removed (backup: {backup})", file=sys.stderr)
        leading = tr("Managed rule removed.")
        verified_sentence = tr("Udev rules reloaded.")
    else:
        print("SetAuto: no managed rule; already auto", file=sys.stderr)
        # The refresh can still be pending from a removal whose own refresh
        # failed, so the refresh runs even when the rule is already absent.
        leading = tr("No managed rule (auto selection already in effect).")
        verified_sentence = tr("Udev rules reloaded.")
    # The rule is gone, so the runtime is already auto; dropping the
    # preference is bookkeeping. Best effort: the choice is gone either way,
    # so a failure to remove it must not fail the operation.
    try:
        if preference.remove_preference(rule_store.PREFERENCE_PATH):
            print("SetAuto: preference removed", file=sys.stderr)
    except OSError as error:
        print(f"SetAuto: could not remove the preference: {error}", file=sys.stderr)
    return backup, leading, verified_sentence


def handle_set_auto(
    connection: Gio.DBusConnection,
    sender: str,
    params: GLib.Variant,
    invocation: Gio.DBusMethodInvocation,
) -> None:
    """SetAuto(locale). Authorization and file failures reply with the
    failure tuple; otherwise the async udev refresh replies through
    finish()."""
    locale = params[0]
    tr = translator(locale)
    print(f"SetAuto: locale={locale!r} sender={sender}", file=sys.stderr)
    if not _claim_operation(invocation):
        print("SetAuto: operation already in progress; rejecting", file=sys.stderr)
        invocation.return_dbus_error(
            DBUS_ERROR_BUSY, "Another operation is in progress."
        )
        return
    # GDBusMethodInvocation has no get_cancellable() in pygobject; use our own.
    cancellable = Gio.Cancellable.new()

    def finish(ok, message, refresh_ok):
        _release_operation()
        _reset_idle_timer()
        invocation.return_value(GLib.Variant("(bsb)", (ok, message, refresh_ok)))

    def fail_expected(message):
        finish(False, message, False)

    def on_auth(status, detail):
        if status is not AuthStatus.AUTHORIZED:
            print(f"SetAuto: authorization {status}; nothing changed", file=sys.stderr)
            finish(False, authorization_message(tr, status, detail), False)
            return
        print("SetAuto: authorized", file=sys.stderr)
        try:
            _backup, leading, verified_sentence = _set_auto_apply(tr)
        except HelperFailure as failure:
            finish(False, failure.args[0], False)
            return

        def on_refresh(state):
            message = rule_store.refresh_message(
                tr,
                state,
                leading=leading,
                verified_sentence=verified_sentence,
            )
            finish(True, message, state == hud.RefreshState.VERIFIED)

        hud.refresh_udev_async(None, on_refresh, cancellable)

    sender_bus = invocation.get_message().get_sender()
    auth.authorize(
        connection,
        sender_bus,
        locale,
        _guarded(invocation, on_auth, fail_expected),
        cancellable,
    )


def handle_method_call(
    connection: Gio.DBusConnection,
    sender: str,
    object_path: str,
    interface_name: str,
    method_name: str,
    params: GLib.Variant,
    invocation: Gio.DBusMethodInvocation,
) -> None:
    """Dispatch a declared method call and answer every failure.

    GDBus only dispatches methods the introspection node declares, so
    method_name is SetPrimary or SetAuto. An expected HelperFailure replies with
    that method's failure tuple; anything else becomes the internal D-Bus error
    with the detail logged. Both paths leave the idle timer armed.
    """
    print(f"method call: {method_name} from {sender}", file=sys.stderr)
    try:
        if method_name == "SetPrimary":
            handle_set_primary(connection, sender, params, invocation)
        elif method_name == "SetAuto":
            handle_set_auto(connection, sender, params, invocation)
        # GDBus dispatches only the methods declared in the introspection
        # node, so there is no "unknown method" case here.
    except HelperFailure as failure:
        # Expected failure: reply with the failure tuple. The async chain has
        # not started, so finish() will not release the lock; do it here.
        _release_operation()
        if method_name == "SetPrimary":
            invocation.return_value(
                GLib.Variant("(bssb)", (False, failure.args[0], "", False))
            )
        else:  # SetAuto
            invocation.return_value(
                GLib.Variant("(bsb)", (False, failure.args[0], False))
            )
    except Exception:
        _fail_operation(
            invocation,
            f"unhandled exception in {method_name}:\n{traceback.format_exc()}",
        )
    _reset_idle_timer()


# Quit shortly after the last call so a package upgrade is never served by a
# stale process; the broker re-activates the helper from the on-disk code.
IDLE_TIMEOUT_MS = 60000
_IDLE_SOURCE = None


def _on_idle_timeout():
    """Idle timer tick; True keeps the timer (an operation is in flight: the
    polkit dialog alone may outlast the idle timeout), False ends it."""
    if _operation_in_progress:
        return True
    print(
        "idle timeout; exiting so the next call re-activates fresh code",
        file=sys.stderr,
    )
    if _LOOP is not None:
        _LOOP.quit()
    return False


def _reset_idle_timer():
    global _IDLE_SOURCE
    if _IDLE_SOURCE is not None:
        GLib.source_remove(_IDLE_SOURCE)

    _IDLE_SOURCE = GLib.timeout_add(IDLE_TIMEOUT_MS, _on_idle_timeout)


_LOOP = None


def on_bus_acquired(connection: Gio.DBusConnection, name: str) -> None:
    """The bus connection is up; the object is registered before this happens."""
    print(f"connected to system bus (name: {name})", file=sys.stderr)


def on_name_acquired(connection: Gio.DBusConnection, name: str) -> None:
    """The helper owns its bus name and can answer calls from here on."""
    print(f"name acquired: {name}; ready to serve calls", file=sys.stderr)


def on_name_lost(connection: Gio.DBusConnection | None, name: str) -> None:
    """The name was lost or the connection closed: stop, so the next call
    re-activates the helper."""
    where = (
        "on the owning connection" if connection is not None else "connection closed"
    )
    print(f"name lost: {name} {where}; exiting", file=sys.stderr)
    if _LOOP is not None:
        _LOOP.quit()


def main() -> None:
    """Serve the helper: register the D-Bus object, own the name, and run the
    main loop until the idle timer ends it."""
    global _LOOP, LOCALE_DIRS, SUPPORTED_LOCALES
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"error: {exc}; refusing to start", file=sys.stderr)
        sys.exit(1)
    hud.configure(settings.udevadm)
    rule_store.MANAGED_RULE = managed_rule_path(settings.rule_dir)
    rule_store.PREFERENCE_PATH = preference_path(settings.state_dir)
    LOCALE_DIRS = i18n.localedirs(settings.locale_dir)
    SUPPORTED_LOCALES = _shipped_locales(LOCALE_DIRS)
    print(f"helper starting (uid={os.getuid()}, argv={sys.argv})", file=sys.stderr)
    hud.check_udevadm()
    _LOOP = GLib.MainLoop.new(None, False)
    # Register the object on the bus connection BEFORE owning the name:
    # the broker retries a client's pending call the instant the name is
    # acquired, so the object must already exist (cold-start race).
    connection = Gio.bus_get_sync(Gio.BusType.SYSTEM)
    node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
    connection.register_object(
        OBJECT_PATH, node.interfaces[0], handle_method_call, None, None
    )
    print(
        f"object {OBJECT_PATH} registered; requesting name {SERVICE_NAME}",
        file=sys.stderr,
    )
    # g_bus_own_name(bus_type, name, flags, bus_acquired, name_acquired,
    # name_lost): three (connection, name) callbacks, no method handler.
    Gio.bus_own_name(
        Gio.BusType.SYSTEM,
        SERVICE_NAME,
        Gio.BusNameOwnerFlags.NONE,
        on_bus_acquired,
        on_name_acquired,
        on_name_lost,
    )
    # Arm the timer now: calls the bus answers itself (introspection) never
    # reach a handler, and the helper must still exit when idle.
    _reset_idle_timer()
    _LOOP.run()
    print("main loop ended", file=sys.stderr)

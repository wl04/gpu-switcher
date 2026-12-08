"""Tests for the GTK row builder, the assembled window, and the window's own rule.

The GTK tests cover the selection draft, detected runtime and physical outputs,
recovery paths, and session-dependent actions.

Only the window-building tests require an explicitly enabled virtual display.
"""

import contextlib
import os
import unittest
from collections.abc import Callable
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # pyright: ignore[reportAttributeAccessIssue]

from gpu_switcher import decisions, i18n, main, selection
from gpu_switcher.core.connectors import DisplayState
from gpu_switcher.detect import Detection, Gpu, RuleState

CARD1 = "card1"
CARD2 = "card2"
CARD1_PCI = "0000:03:00.0"
CARD2_PCI = "0000:04:00.0"
# A PCI the managed rule pins while no detected GPU has it.
CARD3_PCI = "0000:05:00.0"


def _text(msgid: str) -> str:
    return i18n._(msgid)


def _gpu(
    card: str = CARD1,
    pci: str = CARD1_PCI,
    name: str = "Radeon RX 9070",
    in_use: bool = False,
    preferred: bool = False,
    display_state: DisplayState = DisplayState.UNKNOWN,
    connected_displays: list[str] | None = None,
) -> Gpu:
    return Gpu(
        card=card,
        node=f"/dev/dri/{card}",
        pci=pci,
        vendor="1002",
        device="7550",
        name=name,
        in_use=in_use,
        preferred=preferred,
        display_state=display_state,
        connected_displays=list(connected_displays or []),
    )


def _detection(
    gpus: list[Gpu] | None = None,
    running_card: str | None = CARD1,
    preferred_pci: str | None = None,
    conflicts: list[str] | None = None,
    gnome_wayland: bool = True,
    rule_state: RuleState = RuleState.ABSENT,
) -> Detection:
    return Detection(
        gpus=gpus if gpus is not None else [_gpu(), _gpu(CARD2, CARD2_PCI)],
        running_card=running_card,
        running_card_error=None,
        preferred_pci=preferred_pci,
        conflicts=conflicts or [],
        gnome_wayland=gnome_wayland,
        rule_state=rule_state,
        rule_mtime=None,
        session_start=None,
        tag_applied=None,
    )


def _rule_pinning_an_absent_gpu() -> Detection:
    """A valid managed rule whose GPU is not currently detected."""
    return _detection(preferred_pci=CARD3_PCI, rule_state=RuleState.VALID)


def _label_texts(root: Gtk.Widget) -> list[str]:
    """Every label text under a widget, in display order."""
    found: list[str] = []

    def walk(node: Gtk.Widget) -> None:
        if isinstance(node, Gtk.Label):
            found.append(node.get_text())
        child = node.get_first_child()
        while child is not None:
            walk(child)
            child = child.get_next_sibling()

    walk(root)
    return found


class RecheckOnReturn(unittest.TestCase):
    """Deciding whether returning to the window should read the world again.

    Detection is a snapshot: a monitor gets plugged in, another tool changes the
    rule, a helper call from elsewhere lands. Re-reading on every focus change
    would mean sysfs traffic while the user merely moves the mouse, and re-reading
    in the middle of an operation would rebuild the window under their hands.
    """

    def test_should_recheck_reads_again_after_a_stale_snapshot(self) -> None:
        self.assertTrue(main.should_recheck(60.0, False))

    def test_should_recheck_keeps_a_snapshot_that_is_still_fresh(self) -> None:
        self.assertFalse(main.should_recheck(2.0, False))

    def test_should_recheck_waits_while_an_operation_is_in_flight(self) -> None:
        # Re-detection rebuilds the content: it must not happen while a
        # confirmation is open or a helper call is waiting for its reply.
        self.assertFalse(main.should_recheck(60.0, True))

    def test_should_recheck_detects_when_nothing_has_been_read_yet(self) -> None:
        self.assertTrue(main.should_recheck(None, False))


class ActionConfirmations(unittest.TestCase):
    """Exercise the application callbacks without registering a window or contacting D-Bus."""

    def setUp(self) -> None:
        self.app = main.GpuSwitcherApp()
        self.app.detection = _detection(
            preferred_pci=CARD1_PCI,
            rule_state=RuleState.VALID,
        )
        self.app.saved_card = CARD1
        self.app.window = mock.Mock(spec=Gtk.ApplicationWindow)
        self.app.window.get_display.return_value = mock.Mock(
            spec=main.GdkWayland.WaylandDisplay
        )
        self.native_session = self.enterContext(
            mock.patch.object(main.detect, "gnome_wayland_session", return_value=True)
        )
        self.bus = self.enterContext(mock.patch.object(main, "bus", spec_set=main.bus))
        self.dialog = self.enterContext(
            mock.patch.object(Gtk, "AlertDialog", spec_set=True)
        ).return_value
        self.refresh = self.enterContext(mock.patch.object(self.app, "_refresh"))

    def answer(self, label: str) -> None:
        self.dialog.choose.assert_called_once()
        completed = self.dialog.choose.call_args.args[2]
        self.dialog.choose.reset_mock()
        buttons = self.dialog.set_buttons.call_args.args[0]
        self.dialog.choose_finish.return_value = buttons.index(_text(label))
        completed(self.dialog, None)

    def test_apply_restores_saved_selection_without_dispatch_when_cancelled(
        self,
    ) -> None:
        self.app.selected_card = CARD2
        self.app.radios_by_gpu[CARD1] = mock.Mock(spec=Gtk.CheckButton)
        self.app._on_apply(None)

        self.answer("Cancel")

        self.assertEqual(self.app.selected_card, CARD1)
        self.assertEqual(self.bus.mock_calls, [])

    def test_apply_reports_saved_rule_when_only_udev_refresh_fails(self) -> None:
        self.app.selected_card = CARD2
        self.app._on_apply(None)
        self.bus.set_primary.assert_not_called()

        self.answer("Apply")
        self.bus.set_primary.assert_called_once_with(CARD2_PCI, mock.ANY, mock.ANY)
        done = self.bus.set_primary.call_args.args[2]
        done(True, "Rule saved; udev refresh failed", False, False)

        self.assertIs(self.app.outcome, main.Outcome.success_refresh_failed)
        self.refresh.assert_called_once()
        text, kind = self.refresh.call_args.kwargs["banner"]
        self.assertIn("Rule saved; udev refresh failed", text)
        self.assertIs(kind, main.BannerKind.WARNING)

    def test_reset_rechecks_configuration_when_helper_reply_is_lost(self) -> None:
        self.app.selected_card = selection.SELECTION_AUTO
        self.app._on_apply(None)

        self.answer("Apply")
        self.bus.set_auto.assert_called_once_with(mock.ANY, mock.ANY)
        done = self.bus.set_auto.call_args.args[1]
        done(False, "Connection lost", False, True)

        self.assertIs(self.app.outcome, main.Outcome.unknown)
        self.refresh.assert_called_once()
        text, kind = self.refresh.call_args.kwargs["banner"]
        self.assertIn("Connection lost", text)
        self.assertIs(kind, main.BannerKind.WARNING)

    def test_reboot_does_not_dispatch_when_second_confirmation_is_cancelled(
        self,
    ) -> None:
        self.app._on_reboot(None)
        self.answer("Reboot")

        self.answer("Cancel")

        self.assertEqual(self.bus.mock_calls, [])

    def test_reboot_reports_denial_after_both_confirmations(self) -> None:
        self.app._on_reboot(None)
        self.answer("Reboot")
        self.bus.reboot.assert_not_called()

        self.answer("Reboot")
        self.bus.reboot.assert_called_once()
        done = self.bus.reboot.call_args.args[0]
        with mock.patch.object(self.app, "_banner_show") as show:
            done(False, "Authorization denied")

        show.assert_called_once_with("Authorization denied", main.BannerKind.ERROR)
        self.assertFalse(self.app._in_flight())

    def test_logout_refuses_dispatch_when_session_is_lost_during_confirmation(
        self,
    ) -> None:
        self.app._on_logout(None)
        self.native_session.return_value = False

        self.answer("Log out")

        self.assertEqual(self.bus.mock_calls, [])
        self.refresh.assert_called_once_with()


class WindowBuildTest(unittest.TestCase):
    """The window assembled from a snapshot, with the decisions wired in.

    What is checked is the wiring, not the appearance: the banner shows the warning
    decisions.startup_banner chose, a refusal to Apply is presented to the user
    instead of sent to the helper, a selection that no longer exists re-reads the
    world, and the privileged buttons follow the session type.
    """

    app: main.GpuSwitcherApp
    _stack: contextlib.ExitStack

    @classmethod
    def setUpClass(cls) -> None:
        if os.environ.get("GPU_SWITCHER_GUI_TESTS") != "1":
            # A window needs a display, and in a normal shell the only display
            # available is the developer's live session, which is not where a test
            # belongs. These run on a virtual one (CI: xvfb-run with the flag).
            raise unittest.SkipTest(
                "window tests need a virtual display: "
                "GPU_SWITCHER_GUI_TESTS=1 xvfb-run -a make test"
            )
        if not Gtk.init_check():
            raise RuntimeError("GTK could not open the requested test display")
        # One application for the whole class: a second instance would fail to
        # export org.gtk.Application while the first still owns it on the bus.
        # Its detection thread gets a fixture instead of the machine.
        patcher = mock.patch.object(main.detect, "detect", return_value=_detection())
        cls._stack = contextlib.ExitStack()
        cls._stack.enter_context(patcher)
        cls.app = main.GpuSwitcherApp()
        cls.app.register()
        if cls.app.get_is_remote():
            cls._stack.close()
            raise RuntimeError("The window tests need a private D-Bus session")
        cls.app.activate()
        if cls.app.window is None:
            cls._stack.close()
            raise RuntimeError("The application created no test window")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.app.window is not None:
            cls.app.window.destroy()
        cls._stack.close()

    def build(self, detection: Detection) -> None:
        """Assemble the window content from this snapshot.

        The detection thread can only hand its result over in a running main loop,
        so the snapshot is given directly: every assertion below is then about this
        snapshot and not about the machine running the test.
        """
        self.app._detect_generation += 1
        self.app.detection = detection
        self.app._build_content()

    def banner_text(self) -> str:
        return self.app.banner_label.get_label()

    def wait_for_layout(self, condition: Callable[[], bool]) -> None:
        loop = GLib.MainLoop()

        def poll() -> bool:
            if condition():
                loop.quit()
            return True

        poll_id = GLib.timeout_add(10, poll)

        def timeout() -> bool:
            loop.quit()
            return True

        timeout_id = GLib.timeout_add(2000, timeout)
        try:
            loop.run()
        finally:
            GLib.source_remove(poll_id)
            GLib.source_remove(timeout_id)
        self.assertTrue(condition(), "window layout did not settle")

    def test_expand_details_shows_only_its_gpu_without_changing_selection(self) -> None:
        self.build(_detection())
        details = self.app.radios_by_gpu[CARD2].get_next_sibling()
        self.assertIsInstance(details, Gtk.Expander)
        self.assertFalse(details.get_expanded())

        details.set_expanded(True)

        text = " ".join(_label_texts(details.get_child()))
        self.assertIn(CARD2_PCI, text)
        self.assertIn(f"/dev/dri/{CARD2}", text)
        self.assertNotIn(CARD1_PCI, text)
        self.assertTrue(self.app.auto_radio.get_active())
        self.assertFalse(self.app.apply_btn.get_sensitive())

    def test_expand_details_resizes_window_in_both_directions(self) -> None:
        self.build(_detection())
        window = self.app.window
        details = self.app.radios_by_gpu[CARD1].get_next_sibling()
        self.assertIsInstance(details, Gtk.Expander)
        scroll = details.get_ancestor(Gtk.ScrolledWindow)
        adjustment = scroll.get_vadjustment()
        self.wait_for_layout(
            lambda: (
                details.get_height() > 0
                and window.get_surface().get_height()
                == window.measure(Gtk.Orientation.VERTICAL, window.get_width()).natural
                and adjustment.get_upper() <= adjustment.get_page_size()
            )
        )
        collapsed = window.get_height()

        details.set_expanded(True)
        self.wait_for_layout(lambda: window.get_height() > collapsed)
        details.set_expanded(False)
        self.wait_for_layout(lambda: window.get_height() == collapsed)

    def test_show_banner_grows_window_to_fit_pending_switch_message(self) -> None:
        with mock.patch.object(self.app, "outcome", main.Outcome.success_refreshed):
            self.build(_detection(preferred_pci=CARD2_PCI, rule_state=RuleState.VALID))
            scroll = self.app.rows_box.get_ancestor(Gtk.ScrolledWindow)
            adjustment = scroll.get_vadjustment()
            self.wait_for_layout(
                lambda: (
                    scroll.get_height() > 0
                    and scroll.get_height()
                    == scroll.measure(
                        Gtk.Orientation.VERTICAL, scroll.get_width()
                    ).natural
                )
            )
            before = self.app.window.get_height()

            self.app._banner_show(
                "Rule written.\nudev rules reloaded.", main.BannerKind.SUCCESS
            )

            self.wait_for_layout(
                lambda: (
                    self.app.window.get_height() > before
                    and adjustment.get_upper() <= adjustment.get_page_size()
                )
            )
            self.assertTrue(self.app.logout_btn.get_visible())

    def test_window_keeps_actions_outside_scrollable_content(self) -> None:
        self.build(_detection())
        self.assertIsNotNone(self.app.rows_box.get_ancestor(Gtk.ScrolledWindow))
        self.assertIsNone(self.app.apply_btn.get_ancestor(Gtk.ScrolledWindow))

    def test_select_gpu_keeps_buttons_equal_height_when_saved_name_wraps(self) -> None:
        saved = _gpu(name="Radeon " + "Graphics " * 24)
        detection = _detection(
            gpus=[saved, _gpu(CARD2, CARD2_PCI)],
            preferred_pci=CARD1_PCI,
            rule_state=RuleState.VALID,
            running_card=CARD2,
        )
        detection.tag_applied = False
        self.build(detection)
        self.app.radios_by_gpu[CARD2].set_active(True)

        self.wait_for_layout(
            lambda: (
                self.app.draft_label.get_height() > 0
                and self.app.reboot_btn.get_height() > 0
            )
        )

        self.assertEqual(
            self.app.reboot_btn.get_height(), self.app.apply_btn.get_height()
        )

    def test_apply_names_target_in_banner_without_losing_helper_diagnostic(
        self,
    ) -> None:
        self.build(_detection(gpus=[_gpu(name="AMD Navi 48 [Radeon Graphics]")]))
        self.app.radios_by_gpu[CARD1].set_active(True)

        with (
            mock.patch.object(main.detect, "gnome_wayland_session", return_value=True),
            mock.patch.object(main.bus, "set_primary") as send,
        ):
            self.app._do_apply(True, CARD1_PCI)
            target, _, done = send.call_args.args
            self.assertEqual(target, CARD1_PCI)
            done(False, "Authorization denied", False, False)

        self.assertEqual(
            self.banner_text().splitlines(), ["Radeon Graphics", "Authorization denied"]
        )

    def test_select_gpu_changes_draft_without_moving_runtime_or_display(self) -> None:
        self.build(
            _detection(
                gpus=[
                    _gpu(in_use=True),
                    _gpu(CARD2, CARD2_PCI, connected_displays=["DP-1", "HDMI-A-1"]),
                ],
                preferred_pci=CARD1_PCI,
                rule_state=RuleState.VALID,
            )
        )
        self.assertFalse(self.app.apply_btn.get_sensitive())
        self.assertFalse(self.app.reboot_btn.get_visible())

        self.app.radios_by_gpu[CARD2].set_active(True)

        self.assertTrue(self.app.apply_btn.get_sensitive())
        self.assertIn(CARD1_PCI, self.app.draft_label.get_text())
        self.assertIn(_text("In use now"), _label_texts(self.app.radios_by_gpu[CARD1]))
        self.assertNotIn(
            _text("In use now"), _label_texts(self.app.radios_by_gpu[CARD2])
        )
        for connector in ("DP-1", "HDMI-A-1"):
            self.assertIn(connector, _label_texts(self.app.radios_by_gpu[CARD2]))

    def test_apply_enables_retry_without_a_draft_when_saved_choice_is_inactive(
        self,
    ) -> None:
        detection = _detection(preferred_pci=CARD1_PCI, rule_state=RuleState.VALID)
        detection.rule_inactive = True
        self.build(detection)

        self.assertTrue(self.app.apply_btn.get_sensitive())
        self.assertFalse(self.app.draft_label.get_visible())

    def test_select_auto_allows_recovery_when_saved_rule_is_unreadable(self) -> None:
        self.build(_detection(rule_state=RuleState.UNREADABLE))
        self.assertFalse(self.app.auto_radio.get_active())
        self.app.auto_radio.set_active(True)
        self.assertTrue(self.app.apply_btn.get_sensitive())

    def test_window_offers_matching_action_when_switch_is_pending(self) -> None:
        detection = _detection(preferred_pci=CARD2_PCI, rule_state=RuleState.VALID)
        for outcome, logout in (
            (main.Outcome.success_refreshed, True),
            (main.Outcome.success_refresh_failed, False),
        ):
            with (
                self.subTest(outcome=outcome),
                mock.patch.object(self.app, "outcome", outcome),
            ):
                self.build(detection)
                self.assertEqual(self.app.logout_btn.get_visible(), logout)
                self.assertEqual(self.app.reboot_btn.get_visible(), not logout)
                self.assertFalse(self.app.apply_btn.get_sensitive())

    def test_window_shows_unknown_when_no_connector_data_is_available(self) -> None:
        self.build(_detection())
        row = _label_texts(self.app.radios_by_gpu[CARD1])
        self.assertIn(_text("Display status unknown"), row)
        self.assertNotIn(_text("No display connected"), row)

    def test_window_shows_the_warning_about_a_rule_pinning_an_absent_gpu(self) -> None:
        detection = _rule_pinning_an_absent_gpu()
        self.build(detection)
        expected = decisions.startup_banner(detection)
        if expected is None:
            self.fail("a rule pinning an absent GPU has to be reported")
        text, _kind = expected
        self.assertTrue(self.app.banner.get_reveal_child())
        self.assertEqual(self.banner_text(), text)

    def test_window_shows_no_warning_when_the_snapshot_needs_no_resolving(self) -> None:
        self.build(_detection())
        self.assertFalse(self.app.banner.get_reveal_child())
        self.assertEqual(self.banner_text(), "")

    def test_window_names_both_conflicting_rules_of_the_same_snapshot(self) -> None:
        # The banner has room for one warning, but the GPU rows still mark the
        # card the rule pins, so nothing about the situation is lost.
        detection = _detection(
            gpus=[
                _gpu(CARD1, CARD1_PCI),
                _gpu(CARD2, CARD2_PCI, preferred=True),
            ],
            preferred_pci=CARD2_PCI,
            rule_state=RuleState.VALID,
            conflicts=["99-other.rules"],
        )
        self.build(detection)
        self.assertEqual(
            self.banner_text(),
            _text(
                "Another udev rule sets the preferred GPU: %s. "
                "Resolve it manually first."
            )
            % "99-other.rules",
        )
        self.assertTrue(self.app.radios_by_gpu[CARD2].get_active())
        self.assertNotIn(
            _text("Preferred (configured)"), _label_texts(self.app.rows_box)
        )

    def test_window_has_one_selectable_row_per_detected_gpu(self) -> None:
        detection = _detection()
        self.build(detection)
        self.assertEqual(
            sorted(gpu.card for gpu in detection.gpus), sorted(self.app.radios_by_gpu)
        )
        # The auto row always exists: Reset and the revert path never reach for a
        # missing widget.
        self.app._select_radio(selection.SELECTION_AUTO)
        self.assertTrue(self.app.auto_radio.get_active())

    def test_window_shows_a_disabled_row_for_a_configured_gpu_it_cannot_select(
        self,
    ) -> None:
        detection = _rule_pinning_an_absent_gpu()
        self.build(detection)
        unavailable = self.app.unavailable_radio
        if unavailable is None:
            self.fail("the rule's GPU is absent, so its row has to be shown")
        self.assertFalse(unavailable.get_sensitive())
        self.assertIn(CARD3_PCI, " ".join(_label_texts(self.app.rows_box)))

    def test_window_marks_the_detected_card_that_has_no_display_connected(self) -> None:
        detection = _detection(
            gpus=[
                _gpu(CARD1, CARD1_PCI),
                _gpu(CARD2, CARD2_PCI, display_state=DisplayState.NONE),
            ],
            preferred_pci=CARD2_PCI,
            rule_state=RuleState.VALID,
        )
        self.build(detection)
        self.assertIn(_text("No display connected"), _label_texts(self.app.rows_box))

    def test_apply_of_an_undetected_configured_gpu_is_explained_and_never_sent(
        self,
    ) -> None:
        # The user selected the rule's row. There is nothing to write, and falling
        # back to auto silently would remove a rule they did not ask about.
        detection = _rule_pinning_an_absent_gpu()
        self.build(detection)
        self.app.selected_card = selection.SELECTION_UNAVAILABLE
        expected = decisions.apply_decision(detection, selection.SELECTION_UNAVAILABLE)
        if expected.banner is None:
            self.fail("a refusal has to carry the text it shows")
        expected_text, _kind = expected.banner
        with (
            mock.patch.object(main.bus, "set_primary") as set_primary,
            mock.patch.object(main.bus, "set_auto") as set_auto,
        ):
            self.app._on_apply(None)
            set_primary.assert_not_called()
            set_auto.assert_not_called()
        self.assertEqual(self.banner_text(), expected_text)

    def test_apply_of_a_card_that_vanished_rechecks_instead_of_writing(self) -> None:
        detection = _detection(gpus=[_gpu(CARD1, CARD1_PCI)])
        self.build(detection)
        self.app.selected_card = CARD2  # selected while it was detected, now gone
        with (
            mock.patch.object(main.bus, "set_primary") as set_primary,
            mock.patch.object(self.app, "_refresh") as refresh,
        ):
            self.app._on_apply(None)
            set_primary.assert_not_called()
        refresh.assert_called_once_with()
        self.assertEqual(
            self.banner_text(),
            _text("The selected GPU is no longer detected; re-checking…"),
        )

    def test_confirmed_actions_send_nothing_when_session_is_read_only(self) -> None:
        self.build(_detection(gnome_wayland=False))
        with mock.patch.object(main, "bus") as bus:
            self.app._do_apply(True, CARD2_PCI)
            self.app._do_apply(True, selection.SELECTION_AUTO)
            self.app._do_logout(True)
            self.app._do_reboot_now(True)

        self.assertEqual(bus.mock_calls, [])

    def test_confirmed_apply_refreshes_to_read_only_when_native_display_is_lost(
        self,
    ) -> None:
        self.build(_detection())
        self.app.radios_by_gpu[CARD2].set_active(True)
        read_only = _detection(gnome_wayland=False, running_card=None)
        with (
            mock.patch.object(main.detect, "gnome_wayland_session", return_value=False),
            mock.patch.object(main.detect, "detect", return_value=read_only),
            mock.patch.object(main.bus, "set_primary") as send,
        ):
            self.app._do_apply(True, CARD2_PCI)
            self.wait_for_layout(lambda: self.app.detection is read_only)

        send.assert_not_called()
        self.assertFalse(self.app.apply_btn.get_sensitive())
        self.assertIn(
            _text("Read-only: switching requires a native GNOME Wayland session."),
            _label_texts(self.app.window.get_child()),
        )

    def test_confirmed_logout_refuses_x11_window_with_native_wayland_environment(
        self,
    ) -> None:
        self.build(_detection())
        with (
            mock.patch.object(
                self.app.window,
                "get_display",
                return_value=mock.Mock(spec=main.Gdk.Display),
            ),
            mock.patch.dict(
                os.environ,
                {
                    "XDG_SESSION_TYPE": "wayland",
                    "XDG_CURRENT_DESKTOP": "GNOME",
                    "WAYLAND_DISPLAY": "/run/user/test/native",
                },
                clear=True,
            ),
            mock.patch.object(main.detect, "_native_shell_peer", return_value=True),
            mock.patch.object(main.bus, "logout") as send,
            mock.patch.object(self.app, "_refresh"),
        ):
            self.app._do_logout(True)

        send.assert_not_called()

    def test_window_keeps_privileged_actions_off_outside_gnome_wayland(self) -> None:
        self.build(_detection(gnome_wayland=False))
        for button in (self.app.apply_btn, self.app.logout_btn, self.app.reboot_btn):
            self.assertFalse(button.get_sensitive())
        # Reading the world again asks nothing of polkit, so it stays available.
        self.assertTrue(self.app.refresh_btn.get_sensitive())

    def test_window_warns_in_the_confirmation_before_switching_to_a_free_card(
        self,
    ) -> None:
        detection = _detection(
            gpus=[
                _gpu(CARD1, CARD1_PCI),
                _gpu(CARD2, CARD2_PCI, display_state=DisplayState.NONE),
            ],
            preferred_pci=CARD1_PCI,
            rule_state=RuleState.VALID,
        )
        self.build(detection)
        self.app.selected_card = CARD2
        decision = decisions.apply_decision(detection, CARD2)
        if decision.confirm_text is None:
            self.fail("a selectable GPU has to produce a confirmation")
        asked: list[str] = []

        def fake_confirm(text: str, label: str, on_result) -> None:
            asked.append(text)
            on_result(False)  # cancelled: nothing is sent

        with (
            mock.patch.object(main.bus, "set_primary") as set_primary,
            mock.patch.object(self.app, "_confirm", side_effect=fake_confirm),
        ):
            self.app._on_apply(None)
            set_primary.assert_not_called()
        self.assertEqual(asked, [decision.confirm_text])
        warning = decisions.apply_warning(
            _gpu(CARD2, CARD2_PCI, display_state=DisplayState.NONE)
        )
        if warning is None:
            self.fail("a card with no display connected has to be warned about")
        self.assertTrue(asked[0].endswith(warning))


if __name__ == "__main__":
    unittest.main()

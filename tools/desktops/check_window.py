"""Check the installed CLI and mapped GTK window on the container's private Wayland bus."""

import os
import re
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("GdkWayland", "4.0")
from gi.repository import GdkWayland, GLib  # pyright: ignore[reportAttributeAccessIssue]

from gpu_switcher import main, selection


def has_toplevel_buffer(trace: str) -> bool:
    """A non-null buffer committed on an xdg_toplevel, not a cursor or popup."""
    for role, surface in re.findall(
        r"\.get_xdg_surface\(new id (xdg_surface[#@]\d+), (wl_surface[#@]\d+)\)", trace
    ):
        if f"{role}.get_toplevel(" not in trace:
            continue
        attached = re.search(rf"{surface}\.attach\(wl_buffer[#@]\d+,", trace)
        if attached and f"{surface}.commit()" in trace[attached.end() :]:
            return True
    return False


class PackagedDesktop(unittest.TestCase):
    def test_cli_reports_read_only_status_on_virtual_desktop(self) -> None:
        def run(command: str) -> str:
            return subprocess.check_output(
                ["/usr/bin/gpu-switcher", command], text=True, timeout=15
            )

        self.assertIn("No GPUs detected.", run("list"))
        status = run("status")
        self.assertIn(
            "Read-only: switching requires a native GNOME Wayland session.", status
        )
        self.assertNotIn("Running primary:", status)

    def test_launch_maps_a_toplevel_in_the_packaged_process(self) -> None:
        trace = Path.home() / "launcher.log"
        with (
            trace.open("w") as log,
            subprocess.Popen(
                ["/usr/bin/gpu-switcher"],
                stderr=log,
                env={**os.environ, "WAYLAND_DEBUG": "client"},
            ) as app,
        ):
            try:
                deadline = time.monotonic() + 15
                while not has_toplevel_buffer(trace.read_text(errors="replace")):
                    self.assertIsNone(app.poll(), "GUI exited before mapping")
                    if time.monotonic() >= deadline:
                        self.fail("The standalone GUI did not commit a toplevel buffer")
                    time.sleep(0.05)
                owner = subprocess.check_output(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.freedesktop.DBus",
                        "--object-path",
                        "/org/freedesktop/DBus",
                        "--method",
                        "org.freedesktop.DBus.GetConnectionUnixProcessID",
                        main.APP_ID,
                    ],
                    text=True,
                    timeout=3,
                )
                self.assertEqual(owner.strip(), f"(uint32 {app.pid},)")
                self.assertIsNone(app.poll())
            finally:
                app.kill()

    def test_window_maps_without_session_actions_on_virtual_desktop(self) -> None:
        app = main.GpuSwitcherApp()
        app.set_application_id(main.APP_ID + ".Probe")
        self.assertTrue(app.register())
        self.assertFalse(app.get_is_remote())
        app.activate()
        self.addCleanup(app.window.destroy)

        context = GLib.MainContext.default()
        deadline = time.monotonic() + 15
        while not (app.window.get_mapped() and app.apply_btn and app.detection):
            if time.monotonic() >= deadline:
                self.fail("No mapped window with completed GPU detection")
            if not context.iteration(False):
                time.sleep(0.01)

        self.assertIsInstance(app.window.get_display(), GdkWayland.WaylandDisplay)
        self.assertFalse(app.detection.gnome_wayland)
        self.assertIsNone(app.detection.running_card)
        self.assertTrue(app.refresh_btn.get_sensitive())
        for button in (app.apply_btn, app.logout_btn, app.reboot_btn):
            self.assertFalse(button.get_sensitive())

        with mock.patch.object(main, "bus") as bus:
            app._do_apply(True, "0000:01:00.0")
            app._do_apply(True, selection.SELECTION_AUTO)
            app._do_logout(True)
            app._do_reboot_now(True)
        self.assertEqual(bus.mock_calls, [])


if __name__ == "__main__":
    if not Path("/.dockerenv").exists() or Path("/dev/dri").exists():
        raise SystemExit("Use make test-desktops, not a host display.")
    unittest.main(verbosity=2)

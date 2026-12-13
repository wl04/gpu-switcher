"""Behavior of the NixOS durable rule and runtime publication."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gpu_switcher.core.gpu import rule_text
from gpu_switcher.core.publication import RulePublication
from gpu_switcher.core.udev import RuleScan
from gpu_switcher.helper.lifecycle import restore


class PublicationTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rule = RulePublication(root / "saved", root / "live", root / "owner")
        self.pci = "0000:00:12.0"
        self.text = rule_text(self.pci, "1234", "5678")
        self.rule.saved.write_text(self.text)
        self.enterContext(
            patch("gpu_switcher.helper.lifecycle.scan_rules", return_value=RuleScan())
        )

    def test_withdraw_refuses_unrelated_ownership_marker(self) -> None:
        self.rule.publish()
        self.rule.owner.unlink()
        self.rule.owner.write_text("not a link")

        self.assertFalse(self.rule.withdraw())
        self.assertEqual(self.rule.live.read_text(), self.text)

    def test_withdraw_preserves_foreign_link_even_when_target_matches(self) -> None:
        self.rule.publish()
        self.rule.live.unlink()
        self.rule.live.symlink_to(self.rule.saved)

        self.assertFalse(self.rule.withdraw())
        with self.assertRaises(FileExistsError):
            self.rule.publish()
        self.assertEqual(self.rule.live.read_text(), self.text)

    def test_restore_keeps_choice_dormant_when_gpu_times_out(self) -> None:
        self.rule.publish()
        with (
            patch("gpu_switcher.helper.lifecycle.resolve_gpu", return_value=None),
            patch("gpu_switcher.helper.lifecycle.monotonic", side_effect=[0, 0, 5]),
            patch("gpu_switcher.helper.lifecycle.sleep"),
        ):
            changed = restore(self.rule)

        self.assertTrue(changed)
        self.assertFalse(self.rule.live.exists())
        self.assertEqual(self.rule.saved.read_text(), self.text)

    def test_restore_skips_hardware_wait_when_choice_is_absent(self) -> None:
        self.rule.saved.unlink()
        with patch("gpu_switcher.helper.lifecycle.resolve_gpu") as resolve:
            changed = restore(self.rule)

        self.assertFalse(changed)
        resolve.assert_not_called()

    def test_restore_preserves_foreign_rule_when_late_gpu_has_conflict(self) -> None:
        self.rule.live.write_text("# administrator rule\n")
        with (
            patch(
                "gpu_switcher.helper.lifecycle.resolve_gpu",
                side_effect=[None, ("card0", "1234", "5678")],
            ),
            patch("gpu_switcher.helper.lifecycle.sleep"),
            patch(
                "gpu_switcher.helper.lifecycle.scan_rules",
                return_value=RuleScan(conflicts=[str(self.rule.live)]),
            ),
        ):
            changed = restore(self.rule)

        self.assertFalse(changed)
        self.assertEqual(self.rule.live.read_text(), "# administrator rule\n")
        self.assertEqual(self.rule.saved.read_text(), self.text)

    def test_restore_withdraws_malformed_rule_without_blocking_repair(self) -> None:
        self.rule.publish()
        self.rule.saved.write_bytes(b"\xff\n")

        self.assertTrue(restore(self.rule))
        self.assertFalse(self.rule.live.exists())
        self.assertEqual(self.rule.saved.read_bytes(), b"\xff\n")

    def test_restore_refuses_extra_rule_contents_when_pci_still_matches(self) -> None:
        self.rule.saved.write_text(self.text + 'SUBSYSTEM=="block", TAG+="other"\n')
        with patch(
            "gpu_switcher.helper.lifecycle.resolve_gpu",
            return_value=("card0", "1234", "5678"),
        ):
            self.assertFalse(restore(self.rule))

        self.assertFalse(self.rule.live.exists())

    def test_restore_publishes_canonical_choice_when_hardware_matches(self) -> None:
        with patch(
            "gpu_switcher.helper.lifecycle.resolve_gpu",
            return_value=("card0", "1234", "5678"),
        ):
            self.assertTrue(restore(self.rule))

        self.assertTrue(self.rule.owns_live())
        self.assertEqual(self.rule.live.read_text(), self.text)

    def test_restore_publishes_saved_choice_when_gpu_becomes_ready(self) -> None:
        with (
            patch(
                "gpu_switcher.helper.lifecycle.resolve_gpu",
                side_effect=[None, ("card0", "1234", "5678")],
            ) as resolve,
            patch("gpu_switcher.helper.lifecycle.sleep"),
        ):
            changed = restore(self.rule)

        self.assertTrue(changed)
        self.assertEqual(self.rule.live.read_text(), self.text)
        self.assertEqual({call.args for call in resolve.call_args_list}, {(self.pci,)})

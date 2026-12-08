"""Exercise CI job selection against disposable Git commits."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SELECT_JOBS = Path(__file__).resolve().parents[1] / "tools/ci_changed_jobs.py"


class SelectJobsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "CI test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "CI test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        self.git("init", "-q")
        self.commit("src/helper.py")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.env, text=True, timeout=5
        )

    def commit(self, *paths: str) -> None:
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("fixture\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")

    def select_jobs(self, base: str) -> dict[str, str]:
        result = subprocess.run(
            [sys.executable, str(SELECT_JOBS), base],
            cwd=self.repo,
            capture_output=True,
            env=self.env,
            text=True,
            check=True,
            timeout=5,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def test_select_jobs_skips_unaffected_jobs_for_known_changes(self) -> None:
        for paths, packages, vm in (
            (("README.md", "docs/screenshot.png"), "false", "false"),
            (("nix/module.nix", "flake.lock"), "false", "true"),
            (("debian/control", "tools/install-ci-dependencies.sh"), "true", "false"),
            (("nix/package.nix", "debian/postinst"), "true", "true"),
        ):
            with self.subTest(paths=paths):
                self.git("checkout", "-q", "--detach", self.base)
                self.commit(*paths)

                self.assertEqual(
                    self.select_jobs(self.base),
                    {"packages": packages, "nixos_switching": vm},
                )

    def test_select_jobs_runs_both_for_shared_or_unknown_changes(self) -> None:
        for path in (
            "src/gpu_switcher/helper/udev.py",
            "debian/gpu-switcher-helper.service",
            "debian/copyright",
            "debian/changelog",
            ".github/workflows/ci.yml",
            "new-directory/new-file",
        ):
            with self.subTest(path=path):
                self.git("checkout", "-q", "--detach", self.base)
                self.commit(path)

                self.assertEqual(
                    self.select_jobs(self.base),
                    {"packages": "true", "nixos_switching": "true"},
                )

    def test_select_jobs_runs_both_when_shared_file_moves_to_docs(self) -> None:
        (self.repo / "docs").mkdir()
        self.git("mv", "src/helper.py", "docs/helper.md")
        self.git("commit", "-qm", "move file")

        self.assertEqual(
            self.select_jobs(self.base), {"packages": "true", "nixos_switching": "true"}
        )

    def test_select_jobs_runs_both_when_base_is_unavailable(self) -> None:
        self.assertEqual(
            self.select_jobs("0" * 40), {"packages": "true", "nixos_switching": "true"}
        )

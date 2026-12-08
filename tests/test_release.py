"""Release contract tests: real Git refs, disposable remotes, no hosted writes."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "example/gpu-switcher"
WORKFLOW = "desktop-preflight.yml"
VERSION = "0.2.0-1"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ['HOME'])
args = sys.argv[1:]
with (root / 'calls').open('a') as log:
    print(json.dumps(args), file=log)
if args[:2] == ['repo', 'view']:
    print('example/gpu-switcher')
elif args[0] == 'api':
    if args[1].endswith('/jobs') and (root / 'advance-main').exists():
        import subprocess
        subprocess.run(['git', '--git-dir', str(root / 'origin.git'), 'update-ref',
                        'refs/heads/main', (root / 'advance-main').read_text()], check=True)
    response = json.loads((root / 'api.json').read_text())[args[1]]
    if isinstance(response, list):
        request_count = (root / 'calls').read_text().splitlines().count(json.dumps(args))
        response = response[min(request_count - 1, len(response) - 1)]
    print(json.dumps(response))
elif args[:2] == ['label', 'list']:
    print('release-candidate')
elif args[:2] == ['pr', 'list']:
    print((root / 'open-pr').read_text() if (root / 'open-pr').exists() else '')
elif args[:2] == ['pr', 'create']:
    (root / 'open-pr').write_text('42')
elif args[:2] == ['release', 'create']:
    import hashlib
    (root / 'uploaded-digest').write_text(hashlib.sha256(Path(args[3]).read_bytes()).hexdigest())
    (root / 'release-notes').write_text(Path(args[args.index('--notes-file') + 1]).read_text())
else:
    sys.exit(f'unexpected gh command: {args}')
"""


class ReleaseTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.repo = self.home / "repo"
        self.remote = self.home / "origin.git"
        self.repo.mkdir()
        commands = self.home / "bin"
        commands.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{commands}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.invalid",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.invalid",
            "LC_ALL": "C",
        }
        for name, script in {
            "gh": FAKE_GH,
            "make": '#!/bin/sh\nset -eu\nif [ "$1" = package ]; then\n'
            '  printf "tested package\\n" > "../gpu-switcher_$(dpkg-parsechangelog -S Version)_all.deb"\nfi\n',
            "lintian": '#!/bin/sh\nset -eu\ntest -s "$1"\n',
            "msgfmt": '#!/bin/sh\nset -eu\ntest -f "$4"\n',
        }.items():
            command = commands / name
            command.write_text(script)
            command.chmod(0o755)
        self.command("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.remote))
        tools = self.repo / "tools"
        tools.mkdir()
        shutil.copy(ROOT / "tools/release.sh", tools)
        shutil.copy(ROOT / "tools/verify_release_checks.py", tools)
        for name, content in {
            "debian/changelog": "gpu-switcher (0.1.0-1) unstable; urgency=low\n\n  * First.\n\n -- Tester <tester@example.invalid>  Mon, 01 Jun 2026 00:00:00 +0000\n",
            "debian/control": "Maintainer: Tester <tester@example.invalid>\n",
            "pyproject.toml": 'version = "0.1.0"\n',
            "src/gpu_switcher/__init__.py": '__version__ = "0.1.0"\n',
            "po/gpu-switcher-en.po": 'msgid ""\nmsgstr ""\n',
        }.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.git("push", "-q", "origin", "main")
        self.sha = self.git("rev-parse", "HEAD")
        self.bullets = self.home / "bullets"
        self.bullets.write_text("  * A release change.\n")

    def command(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            args,
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        if check:
            self.assertEqual(result.returncode, 0, f"{args}: {result.stderr}")
        return result

    def git(self, *args: str) -> str:
        return self.command("git", *args).stdout.strip()

    def remote_git(self, *args: str) -> str:
        return self.git("--git-dir", str(self.remote), *args)

    def release(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return self.command("bash", "tools/release.sh", *args, check=check)

    def calls(self) -> list[list[str]]:
        log = self.home / "calls"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def record_run(
        self,
        failure: str = "",
        *,
        event: str = "workflow_dispatch",
        ci_failure: str = "",
    ) -> None:
        sha = self.sha
        record = {
            "id": 78,
            "run_attempt": 2,
            "head_sha": "0" * 40 if failure == "stale commit" else sha,
            "head_branch": "topic" if failure == "other push branch" else "main",
            "head_repository": {"full_name": REPO},
            "path": f".github/workflows/{WORKFLOW}",
            "event": event,
            "status": "in_progress" if failure == "unfinished run" else "completed",
            "conclusion": "failure" if failure == "red run" else "success",
        }
        job = {
            "name": "desktops",
            "head_sha": sha,
            "status": "completed",
            "conclusion": "skipped" if failure == "skipped job" else "success",
            "steps": [
                {
                    "name": f"Test desktops at {'1' * 40 if failure == 'other checkout' else sha}",
                    "status": "completed",
                    "conclusion": "skipped" if failure == "skipped step" else "success",
                }
            ],
        }
        prefix = f"repos/{REPO}/actions"
        listing = f"{prefix}/workflows/{WORKFLOW}/runs?head_sha={sha}&per_page=1"
        jobs = f"{prefix}/runs/78/attempts/2/jobs"
        responses: dict[str, object] = {
            listing: {"workflow_runs": [] if failure == "missing run" else [record]},
            jobs: {"jobs": [job]},
        }
        ci_listing = f"{prefix}/workflows/ci.yml/runs?head_sha={sha}&event=push&branch=main&per_page=1"
        ci_record = {
            **record,
            "id": 79,
            "run_attempt": 3,
            "head_sha": "0" * 40 if ci_failure == "wrong run SHA" else sha,
            "head_branch": "topic" if ci_failure == "wrong branch" else "main",
            "head_repository": {
                "full_name": "fork/gpu-switcher" if ci_failure == "fork" else REPO
            },
            "path": ".github/workflows/ci.yml",
            "event": "pull_request" if ci_failure == "wrong event" else "push",
            "status": "in_progress" if ci_failure == "unfinished run" else "completed",
            "conclusion": "failure" if ci_failure == "failed run" else "success",
        }
        ci_jobs = [
            {
                "name": "packages",
                "head_sha": sha,
                "status": "completed",
                "conclusion": "skipped"
                if ci_failure == "skipped packages"
                else "success",
            },
            {
                "name": "nixos-switching",
                "head_sha": "0" * 40 if ci_failure == "wrong job SHA" else sha,
                "status": "completed",
                "conclusion": "skipped" if ci_failure == "skipped vm" else "success",
            },
        ]
        responses[ci_listing] = {
            "workflow_runs": [] if ci_failure == "missing run" else [ci_record]
        }
        responses[f"{prefix}/runs/79/attempts/3/jobs"] = {
            "jobs": ci_jobs[:1] if ci_failure == "missing vm" else ci_jobs,
        }
        if ci_failure == "API error":
            del responses[ci_listing]
        if ci_failure == "new attempt":
            responses[ci_listing] = [
                {"workflow_runs": [ci_record]},
                {
                    "workflow_runs": [
                        {**ci_record, "run_attempt": 4, "status": "in_progress"}
                    ]
                },
            ]
        (self.home / "api.json").write_text(json.dumps(responses))

    def test_prepare_refuses_existing_branch_without_a_candidate_pr(self) -> None:
        self.release("prepare", VERSION, str(self.bullets))
        (self.home / "open-pr").unlink()
        branch = f"release/{VERSION}"
        initial = self.remote_git("rev-parse", branch)

        result = self.release("prepare", VERSION, str(self.bullets), check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("candidate PR", result.stderr)
        self.assertEqual(self.remote_git("rev-parse", branch), initial)
        self.assertFalse((self.home / "open-pr").exists())

    def test_prepare_refuses_nonversion_edits_on_the_candidate(self) -> None:
        self.release("prepare", VERSION, str(self.bullets))
        branch = f"release/{VERSION}"
        self.git("fetch", "origin", branch)
        self.git("switch", "--detach", "FETCH_HEAD")
        with (self.repo / "pyproject.toml").open("a") as metadata:
            metadata.write("# An independently edited build configuration.\n")
        self.git("commit", "-qam", "independent change")
        candidate = self.git("rev-parse", "HEAD")
        self.git("push", "origin", f"HEAD:refs/heads/{branch}")
        self.git("switch", "main")
        self.bullets.write_text("  * Another release note.\n")

        result = self.release("prepare", VERSION, str(self.bullets), check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected changes", result.stderr)
        self.assertEqual(self.remote_git("rev-parse", branch), candidate)

    def test_prepare_opens_labeled_draft_with_final_version(self) -> None:
        self.release("prepare", VERSION, str(self.bullets))

        ref = f"refs/heads/release/{VERSION}"
        changelog = self.remote_git("show", f"{ref}:debian/changelog")
        self.assertTrue(changelog.startswith(f"gpu-switcher ({VERSION})"))
        self.assertIn("  * A release change.", changelog)
        for path in ("pyproject.toml", "src/gpu_switcher/__init__.py"):
            self.assertIn('"0.2.0"', self.remote_git("show", f"{ref}:{path}"))
        (create,) = [args for args in self.calls() if args[:2] == ["pr", "create"]]
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--label") + 1], "release-candidate")
        self.assertEqual(self.git("ls-remote", "origin", "main").split()[0], self.sha)
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_prepare_updates_one_changelog_entry_for_existing_candidate(self) -> None:
        self.release("prepare", VERSION, str(self.bullets))
        self.bullets.write_text("  * Revised notes.\n")

        self.release("prepare", VERSION, str(self.bullets))

        entry = self.remote_git("show", f"release/{VERSION}:debian/changelog")
        self.assertEqual(entry.count(f"gpu-switcher ({VERSION})"), 1)
        self.assertIn("  * Revised notes.", entry)
        self.assertNotIn("  * A release change.", entry)
        self.assertEqual(sum(call[:2] == ["pr", "create"] for call in self.calls()), 1)

    def test_prepare_preserves_candidate_sha_when_nothing_changed(self) -> None:
        self.release("prepare", VERSION, str(self.bullets))
        branch = f"release/{VERSION}"
        initial = self.remote_git("rev-parse", branch)

        self.release("prepare", VERSION, str(self.bullets))

        self.assertEqual(self.remote_git("rev-parse", branch), initial)

    def test_prepare_leaves_git_and_github_untouched_in_dry_run(self) -> None:
        refs = self.git("ls-remote", "origin")

        self.release("prepare", VERSION, str(self.bullets), "--dry-run")

        self.assertEqual(self.git("ls-remote", "origin"), refs)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.sha)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.calls(), [])

    def test_publish_rejects_unverified_revision_even_in_dry_run(self) -> None:
        for failure in (
            "missing run",
            "stale commit",
            "unfinished run",
            "red run",
            "skipped job",
            "skipped step",
            "other checkout",
            "pull request",
            "other push branch",
        ):
            with self.subTest(failure=failure):
                event = {
                    "pull request": "pull_request",
                    "other push branch": "push",
                }.get(failure, "workflow_dispatch")
                self.record_run(failure, event=event)

                result = self.release("publish", "0.1.0-1", "--dry-run", check=False)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("desktop", result.stderr.lower())
                self.assertEqual(self.git("tag"), "")
                self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
                self.assertFalse(
                    any(c[:2] == ["release", "create"] for c in self.calls())
                )

    def test_publish_refuses_to_tag_without_passing_ci_for_release_sha(self) -> None:
        for failure in (
            "missing run",
            "wrong run SHA",
            "wrong branch",
            "fork",
            "wrong event",
            "unfinished run",
            "failed run",
            "skipped packages",
            "skipped vm",
            "missing vm",
            "wrong job SHA",
            "API error",
            "new attempt",
        ):
            with self.subTest(failure=failure):
                (self.home / "calls").unlink(missing_ok=True)
                self.record_run(ci_failure=failure)

                result = self.release("publish", "0.1.0-1", check=False)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not verified", result.stderr)
                self.assertEqual(self.git("tag"), "")
                self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
                self.assertFalse(
                    any(c[:2] == ["release", "create"] for c in self.calls())
                )

    def test_publish_checks_hosted_result_without_tagging_in_dry_run(self) -> None:
        self.record_run(event="push")

        self.release("publish", "0.1.0-1", "--dry-run")

        self.assertTrue(any("/attempts/2/jobs" in a for c in self.calls() for a in c))
        self.assertTrue(any("/attempts/3/jobs" in a for c in self.calls() for a in c))
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(self.git("tag"), "")

    def test_publish_tags_verified_commit_with_asset_digest_on_success(self) -> None:
        self.record_run()

        self.release("publish", "0.1.0-1")

        tag = "v0.1.0-1"
        self.assertEqual(self.remote_git("rev-parse", f"{tag}^{{}}"), self.sha)
        annotation = self.remote_git("cat-file", "-p", tag)
        digest = (self.home / "uploaded-digest").read_text()
        self.assertEqual(digest, hashlib.sha256(b"tested package\n").hexdigest())
        self.assertIn(digest, annotation)
        self.assertIn(digest, (self.home / "release-notes").read_text())
        (create,) = [args for args in self.calls() if args[:2] == ["release", "create"]]
        self.assertIn("--verify-tag", create)
        self.assertIn(tag, create)

    def test_publish_refuses_an_extra_push_destination(self) -> None:
        other = self.home / "elsewhere.git"
        self.git("init", "--bare", str(other))
        self.git("config", "--add", "remote.origin.pushurl", str(self.remote))
        self.git("config", "--add", "remote.origin.pushurl", str(other))
        self.record_run()

        result = self.release("publish", "0.1.0-1", check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("push URL", result.stderr)
        self.assertEqual(self.git("tag"), "")
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(self.git("ls-remote", "--tags", str(other)), "")

    def test_publish_leaves_no_tag_when_main_advances_during_verification(self) -> None:
        next_main = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "next")
        self.git("push", "origin", f"{next_main}:refs/heads/next")
        (self.home / "advance-main").write_text(next_main)
        self.record_run()

        result = self.release("publish", "0.1.0-1", check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("origin/main", result.stderr)
        self.assertEqual(self.remote_git("rev-parse", "main"), next_main)
        self.assertEqual(self.git("tag"), "")
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")

    def test_publish_refuses_a_local_commit_not_on_origin_main(self) -> None:
        self.git("commit", "--allow-empty", "-qm", "not on origin")
        self.record_run()

        result = self.release("publish", "0.1.0-1", check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("origin/main", result.stderr)
        self.assertEqual(self.git("tag"), "")
